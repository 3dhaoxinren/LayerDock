"""SDCP V3 WebSocket control and sequential HTTP multipart upload.

Wire contracts: research/sdcp-official-v3.md and the installed ChituManager
evidence in diagnostics/chitumanager-research/js-findings.md. No command or
upload is replayed after a transport failure.
"""
from __future__ import annotations

import copy
import hashlib
import http.client
import ipaddress
import json
import logging
import math
import os
import re
import socket
import threading
import time
import urllib.parse
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import websocket
from websocket._abnf import frame_buffer

from .sdcp import PrinterInfo, SDCPError, SDCPUnsupportedError, discover_printer, supported_file_extensions

logger = logging.getLogger(__name__)
V3_PORT = 3030
CHUNK_SIZE = 1024 * 1024
MAX_MESSAGE = 1024 * 1024
MAX_FILES = 10000
MAX_DIRECTORIES = 128
MAX_DEPTH = 12
GOO_PREVIEW_BYTES = 195310


@contextmanager
def _socket_deadline(raw: socket.socket, deadline: float):
    """Bound wall time too: a peer sending one byte at a time must not stall us."""
    def expire() -> None:
        try:
            raw.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    timer = threading.Timer(max(0.001, deadline - time.monotonic()), expire)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


class _BoundedFrames(frame_buffer):
    """Reject excessive frames before websocket-client allocates their body."""
    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.message_size = 0
        self.fragments = 0

    def recv_length(self) -> None:
        super().recv_length()
        assert self.header is not None and self.length is not None
        fin, _, _, _, opcode, _, _ = self.header
        if self.length > MAX_MESSAGE or (opcode >= 8 and (not fin or self.length > 125)):
            raise websocket.WebSocketProtocolException('SDCP frame exceeds protocol limit')
        if opcode in (0, 1, 2):
            self.message_size += self.length
            self.fragments += 1
            if self.message_size > MAX_MESSAGE or self.fragments > 4096:
                raise websocket.WebSocketProtocolException("SDCP message exceeds limit")
            if fin:
                self.message_size = self.fragments = 0


class _BoundedSocket(websocket.WebSocket):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.frame_buffer = _BoundedFrames(self._recv, False)


def _timeout(value: float) -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0
            or (isinstance(value, float) and not math.isfinite(value))):
        raise SDCPError("超时参数必须是正数")
    return min(float(value), 86400.0)


def _path(value: str, *, directory: bool = False) -> str:
    if not isinstance(value, str) or not value:
        raise SDCPError("打印机文件路径无效")
    try:
        if len(value.encode("utf-8")) > 1024:
            raise SDCPError("打印机文件路径过长")
    except UnicodeError as exc:
        raise SDCPError("打印机文件路径编码无效") from exc
    decoded = urllib.parse.unquote(value)
    for candidate in (value, decoded):
        if any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in candidate) or "\\" in candidate:
            raise SDCPError("打印机文件路径包含非法字符")
        if ":" in candidate or any(part in (".", "..") for part in candidate.split("/")) or candidate.startswith("//"):
            raise SDCPError("打印机文件路径不安全")
    if not directory and (value.endswith("/") or value == "/"):
        raise SDCPError("请选择文件而非目录")
    return value  # Preserve the exact device path, including Unicode and slash spelling.


class SDCPV3PrinterClient:
    def __init__(self, printer_ip: str, local_ip: str, *,
                 on_status: Callable[[dict[str, Any]], None] | None = None,
                 on_transfer: Callable[[float, str], None] | None = None,
                 on_transfer_metrics: Callable[[dict[str, Any]], None] | None = None,
                 on_connection: Callable[[bool], None] | None = None,
                 info: PrinterInfo | None = None) -> None:
        try:
            ipaddress.IPv4Address(printer_ip)
            ipaddress.IPv4Address(local_ip)
        except ValueError as exc:
            raise SDCPError("打印机和电脑地址必须是有效的 IPv4 地址") from exc
        self.printer_ip, self.local_ip = printer_ip, local_ip
        self.info = info
        self.on_status, self.on_transfer = on_status, on_transfer
        self.on_transfer_metrics, self.on_connection = on_transfer_metrics, on_connection
        self._ws: websocket.WebSocket | None = None
        self._state = threading.RLock()
        self._changed = threading.Condition(self._state)
        self._pending: dict[str, tuple[int, threading.Event, dict[str, Any]]] = {}
        self._latest_status: dict[str, Any] = {}
        self._status_revision = self._attributes_revision = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._upload_lock = threading.Lock()
        self._cancel = threading.Event()
        self._upload_error: str | None = None
        self._http: http.client.HTTPConnection | None = None
        self._camera_lock = threading.Lock()
        self._camera_ws: websocket.WebSocket | None = None
        self._camera_url = ""

    @staticmethod
    def _notify(callback: Callable | None, *args: Any) -> None:
        if callback:
            try:
                callback(*args)
            except Exception:
                logger.exception("SDCP callback failed")

    @property
    def connected(self) -> bool:
        with self._state:
            return bool(self._ws and self._ws.connected and not self._stop.is_set())

    @property
    def latest_status(self) -> dict[str, Any]:
        with self._state:
            return copy.deepcopy(self._latest_status)

    def _open(self, timeout: float) -> websocket.WebSocket:
        # An already-connected socket bypasses environment proxy settings entirely.
        deadline = time.monotonic() + timeout
        raw = socket.create_connection((self.printer_ip, V3_PORT), timeout=timeout,
                                       source_address=(self.local_ip, 0))
        try:
            with _socket_deadline(raw, deadline):
                ws = websocket.create_connection(f"ws://{self.printer_ip}:{V3_PORT}/websocket",
                                                 timeout=timeout, class_=_BoundedSocket,
                                                 socket=raw, redirect_limit=0,
                                                 http_no_proxy=["*"], enable_multithread=True)
            if ws.getstatus() != 101:
                ws.shutdown()
                raise websocket.WebSocketProtocolException("WebSocket upgrade rejected; redirects disabled")
            ws.settimeout(1.0)
            return ws
        except Exception:
            raw.close()
            raise

    def connect(self, timeout: float = 12.0) -> PrinterInfo:
        timeout = _timeout(timeout)
        if self.connected:
            assert self.info
            return self.info
        if self._thread and self._thread.is_alive():
            raise SDCPError("正在等待打印机自动重连")
        self.info = self.info or discover_printer(self.printer_ip, self.local_ip, min(timeout, 3.0))
        if (self.info.printer_ip != self.printer_ip
                or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", self.info.mainboard_id)
                or not re.fullmatch(r"V?3\.\d+\.\d+", self.info.protocol_version, re.I)):
            raise SDCPError("设备身份或 SDCP V3 协议版本无效")
        self._stop.clear()
        try:
            ws = self._open(timeout)
        except (OSError, websocket.WebSocketException) as exc:
            raise SDCPError(f"无法连接打印机 WebSocket：{exc}") from exc
        with self._state:
            self._latest_status = copy.deepcopy(self.info.initial_status)
            self._ws = ws
        self._notify(self.on_connection, True)
        self._thread = threading.Thread(target=self._receive, name="sdcp-v3", daemon=True)
        self._thread.start()
        return self.info

    def _drop(self, ws: websocket.WebSocket | None) -> None:
        with self._changed:
            if ws is not self._ws:
                return
            self._ws = None
            self._camera_ws = None
            self._camera_url = ""
            for _, event, result in self._pending.values():
                result["error"] = "打印机连接已断开；命令不会自动重试"
                event.set()
            if self._upload_lock.locked():
                self._upload_error = "传输过程中打印机连接已断开"
            self._changed.notify_all()
        if ws:
            ws.shutdown()
        self._notify(self.on_connection, False)

    def disconnect(self) -> None:
        # Cmd386 belongs to the socket which opened the camera. Never replay it
        # through a newly reconnected socket or stop another viewer's session.
        try:
            self.stop_camera(timeout=2.0)
        except SDCPError:
            logger.debug("Camera release failed during disconnect", exc_info=True)
        self._stop.set()
        self._cancel.set()
        self._drop(self._ws)
        connection = self._http
        if connection and connection.sock:
            try:
                connection.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(2.0)

    def _receive(self) -> None:
        heartbeat = time.monotonic() + 5
        while not self._stop.is_set():
            ws = self._ws
            if ws is None:
                if self._stop.wait(2.0):
                    return
                try:
                    ws = self._open(3.0)
                except (OSError, websocket.WebSocketException):
                    continue
                with self._state:
                    if self._stop.is_set():
                        ws.shutdown()
                        return
                    self._ws = ws
                heartbeat = time.monotonic() + 5
                self._notify(self.on_connection, True)
            try:
                if time.monotonic() >= heartbeat:
                    ws.send("")  # ChituManager's application-level heartbeat.
                    heartbeat = time.monotonic() + 5
                payload = ws.recv()
                if payload == "" or payload == b"":
                    if not ws.connected:
                        self._drop(ws)
                    continue
                self._on_message(payload)
            except websocket.WebSocketTimeoutException:
                continue
            except (OSError, websocket.WebSocketException, UnicodeError, RecursionError):
                self._drop(ws)

    def _on_message(self, payload: str | bytes) -> None:
        if len(payload) > MAX_MESSAGE:
            raise websocket.WebSocketProtocolException("SDCP message exceeds limit")
        try:
            message = json.loads(payload)
        except (ValueError, UnicodeError, RecursionError):
            return
        if not isinstance(message, dict) or not self.info:
            return
        board = self.info.mainboard_id
        topic = message.get("Topic")
        if topic in (f"sdcp/status/{board}", f"sdcp/attributes/{board}"):
            if message.get("MainboardID") != board:
                return
            key = "Status" if topic == f"sdcp/status/{board}" else "Attributes"
            data = message.get(key)
            if not isinstance(data, dict):
                return
            try:
                # Validate copyability before publishing state to callers or the UI.
                data = copy.deepcopy(data)
            except RecursionError as exc:
                raise websocket.WebSocketProtocolException('SDCP status nesting exceeds limit') from exc
            with self._changed:
                if key == "Status":
                    self._latest_status = data
                    self._status_revision += 1
                else:
                    self.info = replace(self.info, attributes={**self.info.attributes, **data})
                    self._attributes_revision += 1
                self._changed.notify_all()
            if key == "Status":
                self._notify(self.on_status, copy.deepcopy(data))
            return
        envelope = message.get("Data")
        if not isinstance(envelope, dict) or envelope.get("MainboardID") != board:
            return
        body = envelope.get("Data")
        if not isinstance(body, dict):
            return
        if topic == f"sdcp/error/{board}" and body.get("ErrorCode") in (1, 2, "1", "2"):
            with self._state:
                if self._upload_lock.locked():
                    self._upload_error = f"打印机报告文件校验或格式错误：{body['ErrorCode']}"
            return
        if topic != f"sdcp/response/{board}":
            return
        request_id = envelope.get("RequestID")
        if not isinstance(request_id, str) or len(request_id) > 128:
            return
        with self._state:
            pending = self._pending.get(request_id)
            if pending and not pending[1].is_set() and type(envelope.get("Cmd")) is int and envelope["Cmd"] == pending[0]:
                pending[2]["message"] = message
                pending[1].set()

    @staticmethod
    def _body(response: dict[str, Any]) -> dict[str, Any]:
        envelope = response.get("Data")
        body = envelope.get("Data") if isinstance(envelope, dict) else None
        if not isinstance(body, dict) or type(body.get("Ack")) not in (int, str) or str(body["Ack"]) != "0":
            raise SDCPError("打印机拒绝命令或未明确确认成功；请查看设备状态，程序不会自动重试")
        return body

    def send_command(self, command: int, data: dict[str, Any] | None = None,
                     timeout: float = 6.0, *,
                     _expected_ws: websocket.WebSocket | None = None) -> dict[str, Any]:
        timeout = _timeout(timeout)
        if type(command) is not int or not 0 <= command <= 65535 or (data is not None and not isinstance(data, dict)):
            raise SDCPError("命令参数无效")
        request_id, event, result = uuid.uuid4().hex, threading.Event(), {}
        with self._state:
            if not self.connected or not self.info:
                raise SDCPError("打印机尚未连接")
            if _expected_ws is not None and self._ws is not _expected_ws:
                raise SDCPError("打印机连接已改变；命令未发送")
            if len(self._pending) >= 64:
                raise SDCPError("等待响应的命令过多")
            ws = self._ws
            envelope = {"Id": self.info.printer_id, "Data": {
                "Cmd": command, "Data": data or {}, "RequestID": request_id,
                "MainboardID": self.info.mainboard_id, "TimeStamp": int(time.time() * 1000), "From": 1},
                "Topic": f"sdcp/request/{self.info.mainboard_id}"}
            payload = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
            if len(payload.encode("utf-8")) > MAX_MESSAGE:
                raise SDCPError("命令内容过大")
            self._pending[request_id] = (command, event, result)
        try:
            assert ws
            try:
                ws.send(payload)
            except (OSError, websocket.WebSocketException) as exc:
                self._drop(ws)
                raise SDCPError("发送命令时连接中断；命令不会自动重试") from exc
            if not event.wait(timeout):
                raise SDCPError(f"等待打印机响应超时（命令 {command}）；命令不会自动重试")
            if "error" in result:
                raise SDCPError(result["error"])
            response = result["message"]
            self._body(response)
            return response
        finally:
            with self._state:
                self._pending.pop(request_id, None)

    def _request_event(self, command: int, revision: str) -> dict[str, Any]:
        with self._state:
            previous = getattr(self, revision)
        self.send_command(command, timeout=5.0)
        deadline = time.monotonic() + 4.0
        with self._changed:
            while getattr(self, revision) <= previous:
                if not self.connected:
                    raise SDCPError("等待设备状态时连接已断开")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SDCPError("打印机确认了刷新请求，但没有返回新数据")
                self._changed.wait(remaining)
            return copy.deepcopy(self._latest_status if command == 0 else self.info.attributes)

    def request_status(self) -> dict[str, Any]:
        return self._request_event(0, "_status_revision")

    def request_attributes(self) -> dict[str, Any]:
        return self._request_event(1, "_attributes_revision")

    def supports_preview(self, filename: str) -> bool:
        return self.supports_file_size(filename) and filename.lower().endswith('.goo')

    def supports_file_size(self, filename: str) -> bool:
        """The virtual /local mapping is verified on these two ELEGOO families."""
        if not self.info or not isinstance(filename, str):
            return False
        model = re.sub(r"[^a-z0-9]", "", str(self.info.attributes.get("MachineName", "")).lower())
        supported_model = model.removeprefix("elegoo") in ("mars5ultra", "saturn4ultra16k")
        return supported_model and bool(re.fullmatch(r'/local/[^/\\]+\.(?:goo|ctb)', filename, re.I))

    def read_file_size(self, filename: str, timeout: float = 2.0) -> int:
        """Read HEAD metadata only; never fetch the slice or follow redirects."""
        timeout = min(_timeout(timeout), 5.0)
        name = _path(filename)
        if not self.supports_file_size(name):
            raise SDCPUnsupportedError("此机型或文件路径暂不支持读取大小")
        with self._state:
            if not self.connected:
                raise SDCPError("打印机尚未连接")
            ws = self._ws
        route = '/media/mmcblk0p3/' + urllib.parse.quote(name[len('/local/'):], safe='')
        connection = http.client.HTTPConnection(self.printer_ip, V3_PORT, timeout=timeout,
                                               source_address=(self.local_ip, 0))
        deadline = time.monotonic() + timeout
        try:
            connection.connect()
            assert connection.sock
            with _socket_deadline(connection.sock, deadline):
                connection.request('HEAD', route, headers={'Connection': 'close'})
                response = connection.getresponse()
                lengths = response.headers.get_all('Content-Length', [])
                if (response.status != 200 or len(lengths) != 1
                        or response.getheader('Transfer-Encoding') is not None
                        or not re.fullmatch(r'[0-9]{1,16}', lengths[0].strip())):
                    raise SDCPError("打印机未返回有效的文件大小")
                size = int(lengths[0])
                if size > 2**53 - 1:
                    raise SDCPError("打印机返回的文件大小超出范围")
            with self._state:
                if self._ws is not ws or not self.connected:
                    raise SDCPError("读取文件大小期间连接已改变")
            return size
        except (OSError, http.client.HTTPException) as exc:
            raise SDCPError(f"读取文件大小失败：{exc}") from exc
        finally:
            connection.close()

    def read_preview_header(self, filename: str, timeout: float = 5.0) -> tuple[bytes, int]:
        """Read only the GOO thumbnail area, using the verified HTTP Range route.

        Cmd258 names /local as a virtual directory. Live Mars5/Saturn4-16K
        evidence maps it to /media/mmcblk0p3, with HTTP206 and Content-Range.
        This is not a generic filesystem download API or a full-file readback.
        """
        timeout = min(_timeout(timeout), 10.0)
        name = _path(filename)
        if not self.supports_preview(name):
            raise SDCPUnsupportedError("此机型或文件格式暂未提供已验证的缩略图读取方式")
        with self._state:
            if not self.connected:
                raise SDCPError("打印机尚未连接")
            ws = self._ws
        path = "/media/mmcblk0p3/" + name[len("/local/"):]
        # Escape literal %, ?, # and Unicode once; never let a returned file
        # name introduce a query, a different host or a redirect destination.
        route = urllib.parse.quote(path, safe="/")
        deadline = time.monotonic() + timeout
        connection = http.client.HTTPConnection(self.printer_ip, V3_PORT, timeout=timeout,
                                               source_address=(self.local_ip, 0))
        try:
            connection.connect()
            assert connection.sock
            with _socket_deadline(connection.sock, deadline):
                connection.request("GET", route, headers={
                    "Range": f"bytes=0-{GOO_PREVIEW_BYTES - 1}", "Connection": "close"})
                response = connection.getresponse()
                if response.status != 206:
                    raise SDCPUnsupportedError("打印机未返回缩略图所需的分段读取响应")
                match = re.fullmatch(r"bytes 0-([0-9]{1,10})/([0-9]{1,20})",
                                     response.getheader("Content-Range", ""))
                if (not match or int(match[1]) != GOO_PREVIEW_BYTES - 1
                        or int(match[2]) < GOO_PREVIEW_BYTES):
                    raise SDCPError("打印机缩略图分段响应无效")
                length = response.getheader("Content-Length")
                if (length is not None and (not re.fullmatch(r"[0-9]{1,10}", length.strip())
                        or int(length) != GOO_PREVIEW_BYTES)):
                    raise SDCPError("打印机缩略图长度无效")
                data = response.read(GOO_PREVIEW_BYTES)
                if len(data) != GOO_PREVIEW_BYTES or data[4:12] != b"\x07\x00\x00\x00DLP\x00":
                    raise SDCPError("文件预览区缺失或不是支持的 GOO 格式")
            with self._state:
                if self._ws is not ws or not self.connected:
                    raise SDCPError("读取缩略图期间打印机连接已改变")
            return data, int(match[2])
        except (OSError, http.client.HTTPException) as exc:
            raise SDCPError(f"读取打印机缩略图失败：{exc}") from exc
        finally:
            connection.close()

    def start_camera(self, timeout: float = 6.0) -> str:
        """Reserve this socket's camera stream and return a validated RTSP URL."""
        timeout = min(_timeout(timeout), 10.0)
        with self._camera_lock:
            with self._state:
                if not self.connected or not self.info:
                    raise SDCPError("打印机尚未连接")
                ws = self._ws
                if self._camera_ws is ws and self._camera_url:
                    return self._camera_url
                attrs = self.info.attributes
                capabilities = attrs.get("Capabilities")
                if not isinstance(capabilities, list) or "VIDEO_STREAM" not in capabilities:
                    raise SDCPUnsupportedError("打印机没有报告摄像头功能")
                if attrs.get("CameraStatus") != 1:
                    raise SDCPError("打印机摄像头未连接")
                maximum = attrs.get("MaximumVideoStreamAllowed")
                current = attrs.get("NumberOfVideoStreamConnected")
                if (type(maximum) is int and type(current) is int and current >= maximum):
                    raise SDCPError("打印机摄像头观看连接已满，请关闭其他观看窗口")
            body = self._body(self.send_command(386, {"Enable": 1}, timeout=timeout, _expected_ws=ws))
            # Remember ownership before validating so a malformed URL can still
            # release its reservation on the original connection.
            with self._state:
                if self._ws is not ws or not self.connected:
                    raise SDCPError("开启摄像头期间打印机连接已改变")
                self._camera_ws = ws
            try:
                url = body.get("VideoUrl")
                if (not isinstance(url, str) or not url or len(url) > 2048
                        or any(ord(c) < 33 or ord(c) > 126 for c in url)):
                    raise ValueError("invalid URL")
                parsed = urllib.parse.urlsplit(url)
                if (parsed.scheme != "rtsp" or parsed.hostname != self.printer_ip
                        or parsed.port not in (None, 554) or parsed.username is not None
                        or parsed.password is not None or parsed.fragment
                        or not parsed.path.startswith("/") or parsed.path.startswith("//")):
                    raise ValueError("unexpected RTSP endpoint")
            except ValueError as exc:
                self._release_camera(timeout)
                raise SDCPError("打印机返回的摄像头地址不属于当前设备") from exc
            with self._state:
                self._camera_url = url
            return url

    def _release_camera(self, timeout: float) -> None:
        with self._state:
            ws = self._camera_ws
            self._camera_ws = None
            self._camera_url = ""
            if ws is None or self._ws is not ws or not self.connected:
                return
        self.send_command(386, {"Enable": 0}, timeout=timeout, _expected_ws=ws)

    def stop_camera(self, timeout: float = 3.0) -> None:
        """Release only the camera opened by this client; safe to call twice."""
        with self._camera_lock:
            self._release_camera(min(_timeout(timeout), 10.0))

    def list_files(self) -> list[dict[str, Any]]:
        queue, seen, files = deque([("/", 0)]), set(), {}
        deadline = time.monotonic() + 30
        entries = 0
        while queue:
            path, depth = queue.popleft()
            if path in seen:
                continue
            if len(seen) >= MAX_DIRECTORIES or depth > MAX_DEPTH or time.monotonic() >= deadline:
                raise SDCPError("打印机目录过深或过多，文件列表读取已停止")
            seen.add(path)
            body = self._body(self.send_command(258, {"Url": path}, timeout=min(10, deadline - time.monotonic())))
            if "FileList" not in body:
                raise SDCPUnsupportedError("此固件未提供网络文件列表")
            listing = body["FileList"]
            if not isinstance(listing, list):
                raise SDCPError("打印机文件列表格式无效")
            entries += len(listing)
            if entries > MAX_FILES:
                raise SDCPError("打印机文件条目过多")
            for item in listing:
                if not isinstance(item, dict) or type(item.get("type")) is not int or item["type"] not in (0, 1):
                    raise SDCPError("打印机文件条目格式无效")
                name = _path(item.get("name"), directory=item["type"] == 0)
                if not name.startswith("/"):
                    raise SDCPError("打印机未返回完整文件路径")
                if item["type"] == 0:
                    if name not in seen:
                        queue.append((name, depth + 1))
                else:
                    # usedSize/totalSize describe storage capacity, not proven file sizes.
                    size = item.get("size", item.get("Size"))
                    if type(size) is not int or size < 0:
                        size = None
                    files[name] = {"Filename": name.rsplit("/", 1)[-1], "ProtocolPath": name,
                                   "Size": size, "Source": "打印机", "ProtocolFile": True,
                                   "ReadOnly": False, "CanManage": False}
        return list(files.values())

    def start_print(self, filename: str) -> None:
        self._body(self.send_command(128, {"Filename": _path(filename), "StartLayer": 0}, timeout=10))

    def delete_file(self, filename: str) -> None:
        body = self._body(self.send_command(259, {"FileList": [_path(filename)], "FolderList": []}, timeout=10))
        if body.get("ErrData") not in (None, []):
            raise SDCPError("打印机报告文件删除失败，请刷新文件列表后检查")

    def pause_print(self) -> None:
        self.send_command(129, timeout=10)

    def stop_print(self) -> None:
        self.send_command(130, timeout=10)

    def continue_print(self) -> None:
        self.send_command(131, timeout=10)

    def cancel_upload(self) -> None:
        """Stop after the in-flight POST, matching ChituManager's Cmd255 order."""
        self._cancel.set()

    def _check_upload(self, deadline: float) -> None:
        if self._upload_error:
            raise SDCPError(self._upload_error)
        if not self.connected:
            raise SDCPError("传输过程中打印机连接已断开")
        if time.monotonic() >= deadline:
            raise SDCPError("文件上传超时；程序不会自动重试")

    def _post_chunk(self, chunk: bytes, filename: str, upload_id: str, offset: int,
                    size: int, digest: str, deadline: float) -> None:
        boundary = "----MarsDesk" + uuid.uuid4().hex
        fields = (("TotalSize", str(size)), ("Uuid", upload_id), ("Offset", str(offset)),
                  ("Check", "0"), ("S-File-MD5", digest))
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
                 for key, value in fields]
        parts.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="File"; filename="{filename}"\r\n'
                      'Content-Type: application/octet-stream\r\n\r\n'.encode("utf-8"),
                      chunk, f"\r\n--{boundary}--\r\n".encode()])
        connection = http.client.HTTPConnection(self.printer_ip, V3_PORT,
                    timeout=max(0.01, min(15.0, deadline - time.monotonic())),
                    source_address=(self.local_ip, 0))
        self._http = connection
        try:
            connection.connect()
            assert connection.sock
            with _socket_deadline(connection.sock, deadline):
                connection.request("POST", "/uploadFile/upload", body=b"".join(parts), headers={
                    "Content-Type": f"multipart/form-data; boundary={boundary}", "Connection": "close"})
                response = connection.getresponse()
                content = response.read(MAX_MESSAGE + 1)
            if response.status != 200 or len(content) > MAX_MESSAGE:
                raise SDCPError(f"打印机上传 HTTP 响应无效（{response.status}）")
            try:
                result = json.loads(content)
            except (ValueError, UnicodeError, RecursionError) as exc:
                raise SDCPError("打印机上传响应不是有效 JSON") from exc
            if not isinstance(result, dict) or result.get("code") != "000000":
                raise SDCPError("打印机拒绝上传分块；程序不会自动重试")
        except (OSError, http.client.HTTPException) as exc:
            raise SDCPError(f"上传连接失败：{exc}；程序不会自动重试") from exc
        finally:
            connection.close()
            self._http = None

    def upload_file(self, path: Path, timeout: float = 1800.0) -> None:
        deadline = time.monotonic() + _timeout(timeout)
        if not self.info or not self.connected:
            raise SDCPError("打印机尚未连接")
        path = path.expanduser().resolve(strict=True)
        if not path.is_file() or path.suffix.lower() not in supported_file_extensions(self.info):
            raise SDCPError("文件类型不在打印机支持的切片类型中")
        _path(path.name)
        if '"' in path.name or len(path.name.encode("utf-8")) > 255:
            raise SDCPError("上传文件名无效或过长")
        if not self._upload_lock.acquire(blocking=False):
            raise SDCPError("已有文件正在传输")
        self._cancel.clear()
        self._upload_error = None
        upload_id, sent, started = uuid.uuid4().hex, 0, time.monotonic()
        try:
            with path.open("rb") as source:
                before = os.fstat(source.fileno())
                size = before.st_size
                if size <= 0:
                    raise SDCPError("切片文件为空")
                digest = hashlib.md5(usedforsecurity=False)
                self._notify(self.on_transfer, 0.0, "正在计算协议所需的文件摘要")
                while chunk := source.read(CHUNK_SIZE):
                    self._check_upload(deadline)
                    if self._cancel.is_set():
                        raise SDCPError("上传已取消")
                    digest.update(chunk)
                source.seek(0)
                started = time.monotonic()
                while sent < size:
                    self._check_upload(deadline)
                    if self._cancel.is_set():
                        if sent:
                            self.send_command(255, {"FileName": path.name, "Uuid": upload_id}, timeout=6)
                        raise SDCPError("上传已取消")
                    current = os.fstat(source.fileno())
                    if (current.st_size, current.st_mtime_ns) != (size, before.st_mtime_ns):
                        raise SDCPError("文件在上传期间发生变化，请等待切片软件完成后重试")
                    chunk = source.read(min(CHUNK_SIZE, size - sent))
                    if not chunk:
                        raise SDCPError("上传文件提前结束")
                    self._post_chunk(chunk, path.name, upload_id, sent, size, digest.hexdigest(), deadline)
                    sent += len(chunk)
                    self._notify(self.on_transfer_metrics, {"bytes_sent": sent, "total_bytes": size,
                                 "speed_bps": round(sent / max(0.001, time.monotonic() - started)), "started": True})
                    self._notify(self.on_transfer, min(sent / size, 0.999), "正在传输切片")
                self._check_upload(deadline)
                if self._cancel.is_set():
                    self.send_command(255, {"FileName": path.name, "Uuid": upload_id}, timeout=6)
                    raise SDCPError("上传已取消")
                after = os.fstat(source.fileno())
                if (after.st_size, after.st_mtime_ns) != (size, before.st_mtime_ns):
                    raise SDCPError("文件在上传期间发生变化，请重新检查切片")
                self._notify(self.on_transfer, 1.0, "传输完成")
        finally:
            self._notify(self.on_transfer_metrics, {"bytes_sent": sent, "total_bytes": locals().get("size", 0),
                         "speed_bps": 0, "started": sent > 0})
            self._upload_lock.release()
