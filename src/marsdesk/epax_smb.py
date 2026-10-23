"""Explicit EPAX SMB upload mode, with temporary credentials and bounded workers.

Evidence: ChituManager's emmc share, 1 MiB ordinary file copy, and independent
print bridge. This adapter never invokes the print bridge or overwrites files.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import ipaddress
import multiprocessing
import os
from pathlib import Path
import time
from typing import Any, Callable

from .legacy_chitu import LegacyChituPrinterClient, _timeout
from .sdcp import PrinterInfo, SDCPError, SDCPUnsupportedError, supported_file_extensions, validate_slice_filename

COPY_CHUNK = 1024 * 1024
CONNECT_TEMPORARY = 0x00000004
ERROR_NOT_CONNECTED = 2250


def _share(ip: str) -> str:
    return "\\\\" + str(ipaddress.IPv4Address(ip)) + "\\emmc"


class _NetworkResource(ctypes.Structure):
    _fields_ = [("dwScope", wintypes.DWORD), ("dwType", wintypes.DWORD),
                ("dwDisplayType", wintypes.DWORD), ("dwUsage", wintypes.DWORD),
                ("lpLocalName", wintypes.LPWSTR), ("lpRemoteName", wintypes.LPWSTR),
                ("lpComment", wintypes.LPWSTR), ("lpProvider", wintypes.LPWSTR)]


class _WindowsNetwork:
    def __init__(self) -> None:
        if os.name != "nt":
            raise SDCPUnsupportedError("EPAX SMB 上传仅支持 Windows")
        self.mpr = ctypes.WinDLL("mpr.dll", use_last_error=True)
        self.mpr.WNetGetUserW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        self.mpr.WNetGetUserW.restype = wintypes.DWORD
        self.mpr.WNetAddConnection2W.argtypes = [ctypes.POINTER(_NetworkResource), wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
        self.mpr.WNetAddConnection2W.restype = wintypes.DWORD
        self.mpr.WNetCancelConnection2W.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL]
        self.mpr.WNetCancelConnection2W.restype = wintypes.DWORD

    def existing_user(self, share: str) -> tuple[int, str]:
        size = wintypes.DWORD(1024)
        buffer = ctypes.create_unicode_buffer(size.value)
        code = self.mpr.WNetGetUserW(share, buffer, ctypes.byref(size))
        return int(code), buffer.value if code == 0 else ""

    def add(self, share: str, username: str, password: str) -> int:
        resource = _NetworkResource()
        resource.dwType = 1  # RESOURCETYPE_DISK; no redirected local drive.
        resource.lpRemoteName = share
        return int(self.mpr.WNetAddConnection2W(ctypes.byref(resource), password, username, CONNECT_TEMPORARY))

    def cancel(self, share: str) -> int:
        # Do not update profiles or force-close another process's open files.
        return int(self.mpr.WNetCancelConnection2W(share, 0, False))


class _SmbSession:
    def __init__(self, share: str, username: str, password: str, emit: Callable) -> None:
        self.share, self.username, self.password = share, username, password
        self.emit = emit
        self.api = _WindowsNetwork()
        self.owned = False

    def __enter__(self):
        code, current_user = self.api.existing_user(self.share)
        if code == 0:
            # Never replace or cancel an existing Windows session. Explicit
            # credentials must refer to the same user if a session is reused.
            if current_user.casefold() != self.username.casefold():
                raise SDCPError("此打印机已有其他身份的 SMB 连接，请先处理已有连接")
        elif code != ERROR_NOT_CONNECTED:
            raise SDCPError(f"无法确定 SMB 会话归属（Windows 错误 {code}）")
        result = self.api.add(self.share, self.username, self.password)
        self.password = ""
        if result != 0:
            # ERROR_ALREADY_ASSIGNED and credential conflict are failures; they
            # do not prove ownership or authorize canceling a pre-existing link.
            raise SDCPError(f"SMB 认证失败（Windows 错误 {result}）")
        self.owned = code == ERROR_NOT_CONNECTED
        try:
            self.emit({"event": "session", "owned": self.owned})
        except Exception:
            if self.owned:
                self.api.cancel(self.share)
            raise
        return self

    def __exit__(self, _kind, _value, _traceback):
        if self.owned:
            result = self.api.cancel(self.share)
            if result in (0, ERROR_NOT_CONNECTED):
                self.owned = False
                self.emit({"event": "session", "owned": False})
            else:
                raise SDCPError(f"SMB 临时连接未能释放（Windows 错误 {result}）；请检查目标文件")


def _validate_request(request: dict[str, Any]) -> str:
    if not isinstance(request, dict) or request.get("action") not in ("probe", "upload", "cleanup"):
        raise SDCPError("SMB 操作参数无效")
    try:
        share = _share(request.get("ip", ""))
    except (ValueError, TypeError) as exc:
        raise SDCPError("SMB 打印机地址无效") from exc
    if request["action"] != "cleanup":
        for key in ("username", "password"):
            value = request.get(key)
            if not isinstance(value, str) or len(value) > 1024 or "\x00" in value:
                raise SDCPError("SMB 凭据格式无效")
        if not request["username"]:
            raise SDCPError("设备未提供 SMB 用户名")
    return share


def _perform(request: dict[str, Any], emit: Callable) -> None:
    """Worker-side operations; exception strings must never contain credentials."""
    share = _validate_request(request)
    if request["action"] == "cleanup":
        result = _WindowsNetwork().cancel(share)
        if result not in (0, ERROR_NOT_CONNECTED):
            raise SDCPError(f"SMB 临时连接未能释放（Windows 错误 {result}）")
        return
    source_path = None
    if request["action"] == "upload":
        source_path = Path(request["source"])
        validate_slice_filename(source_path.name)
        if source_path.suffix.lower() != ".ctb" or not source_path.is_absolute():
            raise SDCPError("EPAX SMB 仅接收绝对路径的 CTB 切片文件")
    with _SmbSession(share, request["username"], request["password"], emit):
        request["password"] = ""
        if not Path(share).is_dir():
            raise SDCPError("打印机未提供可访问的 emmc 共享目录")
        if source_path is None:
            return
        destination = Path(share) / source_path.name
        with source_path.open("rb", buffering=0) as source:
            before = os.fstat(source.fileno())
            if (before.st_size, before.st_mtime_ns) != (request.get("size"), request.get("mtime_ns")) or before.st_size <= 0:
                raise SDCPError("切片文件在上传准备期间发生变化")
            # Exclusive creation is intentional: native ChituManager deletes a
            # pre-existing destination, but this client never overwrites it.
            with destination.open("xb", buffering=0) as target:
                copied = 0
                while copied < before.st_size:
                    chunk = source.read(min(COPY_CHUNK, before.st_size - copied))
                    if not chunk or target.write(chunk) != len(chunk):
                        raise SDCPError("SMB 文件写入不完整；可能留下未完成文件，请检查打印机")
                    copied += len(chunk)
                    emit({"event": "progress", "bytes_sent": copied, "total_bytes": before.st_size})
                after = os.fstat(source.fileno())
                if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                    raise SDCPError("切片文件在上传期间发生变化；请检查目标文件")
                target.flush()
                os.fsync(target.fileno())
                if os.fstat(target.fileno()).st_size != before.st_size:
                    raise SDCPError("SMB 目标文件长度不符；请检查目标文件")


def _smb_worker(channel) -> None:
    """Top-level spawn target: requests/credentials travel only over a Pipe."""
    try:
        request = channel.recv()
        _perform(request, channel.send)
        channel.send({"event": "result"})
    except FileExistsError:
        channel.send({"event": "error", "message": "打印机存在同名文件，未覆盖；请改名或在设备上处理"})
    except SDCPError as exc:
        channel.send({"event": "error", "message": str(exc)})
    except Exception as exc:
        # Do not echo OS exception paths, IPC payloads, usernames, or passwords.
        code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
        channel.send({"event": "error", "message": f"SMB 操作未完成确认（错误 {code or '未知'}）；请检查目标文件"})
    finally:
        channel.close()


class EpaxSmbPrinterClient(LegacyChituPrinterClient):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._worker_process = None

    @property
    def connected(self) -> bool:
        return self._connected

    @staticmethod
    def _stop_process(process) -> None:
        if process.is_alive():
            process.terminate()
        process.join(2)
        if process.is_alive():
            process.kill()
            process.join(2)
        if process.is_alive():
            raise SDCPError("无法停止 SMB 工作进程")

    def disconnect(self) -> None:
        self._cancel.set()
        with self._state:
            was_connected, self._connected = self._connected, False
            if self._worker_process is not None:
                self._stop_process(self._worker_process)
        if was_connected:
            self._notify(self.on_connection, False)

    def _cleanup_owned(self) -> None:
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe()
        process = context.Process(target=_smb_worker, args=(child,), daemon=True)
        try:
            process.start()
            child.close()
            parent.send({"action": "cleanup", "ip": self.printer_ip})
            process.join(3)
        finally:
            if process.pid is not None:
                self._stop_process(process)
                process.close()
            parent.close()
            child.close()

    def _run_worker(self, request: dict[str, Any], deadline: float) -> None:
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe()
        process = context.Process(target=_smb_worker, args=(child,), daemon=True)
        owned = False
        started = time.monotonic()
        try:
            with self._state:
                if self._cancel.is_set():
                    raise SDCPError("SMB 操作已取消")
                process.start()
                self._worker_process = process
            child.close()
            parent.send(request)
            while True:
                if self._cancel.is_set():
                    raise SDCPError("SMB 上传已取消；可能留下未完成文件，请检查打印机")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SDCPError("SMB 操作超时；已停止复制，请检查目标文件")
                if not parent.poll(min(0.1, remaining)):
                    if not process.is_alive():
                        raise SDCPError("SMB 工作进程已退出，操作结果未确认")
                    continue
                message = parent.recv()
                event = message.get("event")
                if event == "session":
                    owned = message.get("owned") is True
                elif event == "progress":
                    sent, size = message["bytes_sent"], message["total_bytes"]
                    metrics = {"bytes_sent": sent, "total_bytes": size,
                               "speed_bps": round(sent / max(0.001, time.monotonic() - started)), "started": True}
                    self._notify(self.on_transfer_metrics, metrics)
                    self._notify(self.on_transfer, min(sent / size, 0.999), "正在传输切片")
                elif event == "error":
                    raise SDCPError(message["message"])
                elif event == "result":
                    return
                else:
                    raise SDCPError("SMB 工作进程响应无效")
        except (EOFError, OSError) as exc:
            raise SDCPError("SMB 工作进程通信中断；操作结果未确认") from exc
        finally:
            with self._state:
                if process.pid is not None:
                    self._stop_process(process)
                    process.close()
                self._worker_process = None
            parent.close()
            child.close()
            if owned:
                self._cleanup_owned()

    def _request(self, action: str) -> dict[str, Any]:
        if not self.info or self.info.protocol_version != "EPAX-SMB" or self.info.printer_ip != self.printer_ip:
            raise SDCPUnsupportedError("请先明确选择已适配的 EPAX SMB 型号")
        request = {"action": action, "ip": self.printer_ip,
                   "username": self.info.attributes.get("SAMBA_NAME"),
                   "password": self.info.attributes.get("SAMBA_PASSWORD", "")}
        _validate_request(request)
        return request

    def connect(self, timeout: float = 12.0) -> PrinterInfo:
        deadline = time.monotonic() + _timeout(timeout)
        if self.connected:
            assert self.info
            return self.info
        if not self._operation.acquire(blocking=False):
            raise SDCPError("SMB 设备正在执行其他操作")
        try:
            self._cancel.clear()
            self._run_worker(self._request("probe"), deadline)
            with self._state:
                if self._cancel.is_set():
                    raise SDCPError("SMB 连接已取消")
                self._connected = True
            self._notify(self.on_connection, True)
            return self.info
        finally:
            self._operation.release()

    def upload_file(self, path: Path, timeout: float = 1800.0) -> None:
        deadline = time.monotonic() + _timeout(timeout)
        if not self.connected:
            raise SDCPError("打印机尚未连接")
        path = path.expanduser().resolve(strict=True)
        validate_slice_filename(path.name)
        if not path.is_file() or path.suffix.lower() != ".ctb" or path.suffix.lower() not in supported_file_extensions(self.info):
            raise SDCPError("EPAX SMB 仅支持 CTB 切片文件")
        request = self._request("upload")
        before = path.stat()
        if before.st_size <= 0:
            raise SDCPError("切片文件为空")
        request.update(source=str(path), size=before.st_size, mtime_ns=before.st_mtime_ns)
        if not self._operation.acquire(blocking=False):
            raise SDCPError("已有文件正在传输")
        self._cancel.clear()
        success = False
        try:
            self._run_worker(request, deadline)
            success = True
            self._notify(self.on_transfer, 1.0, "传输完成")
        except Exception:
            self.disconnect()
            raise
        finally:
            self._notify(self.on_transfer_metrics, {"bytes_sent": before.st_size if success else 0,
                         "total_bytes": before.st_size, "speed_bps": 0, "started": success})
            self._operation.release()
