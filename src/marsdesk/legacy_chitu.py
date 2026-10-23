"""Upload-only CHITU legacy UDP transport recovered from ChituManager.

There is no proven idle/status, file-list or print-control contract here. The
wire sequence is M4001, M28 basename, acknowledged binary packets, then M29.
See diagnostics/chitumanager-research/native-legacy-send-decompile.json.
"""
from __future__ import annotations

import codecs
import copy
import ipaddress
import math
import os
import re
import socket
import struct
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from .sdcp import PrinterInfo, SDCPError, SDCPUnsupportedError, discover_printer, supported_file_extensions, validate_slice_filename

LEGACY_PORT = 3000
DEFAULT_PAYLOAD = 1280
MAX_PAYLOAD = 65501  # IPv4 UDP payload limit, minus the six-byte trailer.
MAX_REPLY = 8192
ACK_TIMEOUT = 5.0
MAX_RESENDS = 32
MAX_RESENDS_PER_OFFSET = 4
_FIELD = re.compile(r"(?:^| +)([A-Z][A-Z0-9_]{0,31}):")


def _timeout(value: float) -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0
            or (isinstance(value, float) and not math.isfinite(value))):
        raise SDCPError("超时参数必须是正数")
    return float(min(value, 86400))


def _text(packet: bytes, encoding: str = "utf-8") -> str:
    if not packet or len(packet) > MAX_REPLY:
        raise SDCPError("旧协议响应为空或过长")
    try:
        text = packet.decode(encoding).rstrip("\r\n")
    except (UnicodeError, LookupError) as exc:
        raise SDCPError("旧协议响应编码无效") from exc
    if not text or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in text):
        raise SDCPError("旧协议响应包含控制字符")
    return text


def _is_ok(text: str) -> bool:
    # Require an entire token, rather than accepting 'okay' or 'okError'.
    return text == "ok" or text.startswith("ok ")


def parse_legacy_discovery(printer_ip: str, packet: bytes) -> PrinterInfo | None:
    """Conservative reconstruction of the installed frontend's key/value parser.

    Test fixtures are synthetic; no actual old-device discovery was captured.
    The datagram sender is authoritative; an advertised IP never redirects I/O.
    Raw discovery fields may include credentials, so callers must not log them.
    """
    try:
        ipaddress.IPv4Address(printer_ip)
        text = _text(packet)
    except (SDCPError, ValueError):
        return None
    if not text.startswith("ok "):
        return None
    body = text[3:]
    matches = list(_FIELD.finditer(body))
    if not matches or matches[0].start() != 0 or len(matches) > 64:
        return None
    fields: dict[str, str] = {}
    for index, match in enumerate(matches):
        key = match[1]
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        value = body[match.end():end].strip(" ")
        if key in fields or len(value) > 1024:
            return None
        fields[key] = value
    identity = fields.get("ID", "")
    buffer_size = fields.get("BUFSIZE", "")
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", identity) or not re.fullmatch(r"\d{1,5}", buffer_size):
        return None
    if int(buffer_size) > MAX_PAYLOAD:
        return None
    attributes: dict[str, Any] = {**fields, "Capabilities": ["FILE_TRANSFER"],
                                  "MachineName": "CHITU 旧协议设备"}
    if fields.get("NAME"):
        attributes["Name"] = fields["NAME"]
    return PrinterInfo(printer_ip, identity, identity, "CHITU-UDP", attributes, {})


class LegacyChituPrinterClient:
    supports_status = False
    supports_file_list = False
    upload_only = True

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
        self._socket: socket.socket | None = None
        self._connected = False
        self._state = threading.RLock()
        self._operation = threading.Lock()
        self._cancel = threading.Event()
        self._encoding = "utf-8"

    @staticmethod
    def _notify(callback: Callable | None, *args: Any) -> None:
        if callback:
            try:
                callback(*args)
            except Exception:
                # Do not log callback arguments: discovery can contain credentials.
                pass

    @property
    def connected(self) -> bool:
        with self._state:
            return self._connected and self._socket is not None

    @property
    def latest_status(self) -> dict[str, Any]:
        return {}

    def disconnect(self) -> None:
        self._cancel.set()
        with self._state:
            connection, self._socket = self._socket, None
            was_connected, self._connected = self._connected, False
        if connection:
            connection.close()
        if was_connected:
            self._notify(self.on_connection, False)

    def _check(self, deadline: float) -> None:
        if self._cancel.is_set():
            raise SDCPError("旧协议上传已取消或连接已断开")
        if time.monotonic() >= deadline:
            raise SDCPError("旧协议响应或上传超时；程序不会自动重试")

    def _exchange(self, payload: bytes, deadline: float) -> str:
        self._check(deadline)
        connection = self._socket
        if connection is None:
            raise SDCPError("打印机尚未连接")
        try:
            # Discard already queued replies from earlier exchanges. Legacy ACKs
            # have no request identifiers; closing on ambiguity avoids replay.
            connection.setblocking(False)
            for _ in range(32):
                try:
                    connection.recv(MAX_REPLY + 1)
                except BlockingIOError:
                    break
            else:
                raise SDCPError("旧协议收到过多过期响应")
            connection.settimeout(min(0.25, max(0.001, deadline - time.monotonic())))
            if connection.send(payload) != len(payload):
                raise SDCPError("旧协议数据包未完整发送；程序不会自动重试")
            reply_deadline = min(deadline, time.monotonic() + ACK_TIMEOUT)
            while True:
                self._check(reply_deadline)
                connection.settimeout(min(0.25, max(0.001, reply_deadline - time.monotonic())))
                try:
                    packet, peer = connection.recvfrom(MAX_REPLY + 1)
                except socket.timeout:
                    continue
                if peer != (self.printer_ip, LEGACY_PORT):
                    continue
                return _text(packet, self._encoding)
        except OSError as exc:
            raise SDCPError("旧协议 UDP 连接失败；程序不会自动重试") from exc

    def _handshake(self, deadline: float) -> None:
        reply = self._exchange(b"M4001", deadline)
        if not _is_ok(reply):
            raise SDCPError("设备未明确确认旧协议 M4001 握手")
        match = re.search(r"(?:^| )U:(\"[^\"]*\"|'[^']*'|[^ ]+)(?= |$)", reply)
        encoding = "utf-8"
        if match:
            raw_encoding = match[1]
            if raw_encoding[:1] in ("\"", "'") and raw_encoding[-1:] != raw_encoding[:1]:
                raise SDCPError("旧协议编码声明格式无效")
            requested = raw_encoding.strip("\"'")
            try:
                encoding = codecs.lookup(requested).name
            except LookupError as exc:
                raise SDCPUnsupportedError("设备请求了不支持的旧协议文件名编码") from exc
            # Native evidence proves a UTF-8 codec. Its U: parser discards the
            # parsed value; negotiation of other codecs has not been established.
            if encoding != "utf-8":
                raise SDCPUnsupportedError("此旧协议仅已验证 UTF-8 文件名编码")
        elif re.search(r"(?:^| )U:", reply):
            raise SDCPError("旧协议编码声明格式无效")
        self._encoding = encoding

    def connect(self, timeout: float = 12.0) -> PrinterInfo:
        deadline = time.monotonic() + _timeout(timeout)
        if self.connected:
            assert self.info
            return self.info
        if not self._operation.acquire(blocking=False):
            raise SDCPError("旧协议设备正在执行其他操作")
        try:
            self.info = self.info or discover_printer(self.printer_ip, self.local_ip, min(3.0, timeout))
            if self.info.printer_ip != self.printer_ip or self.info.protocol_version != "CHITU-UDP":
                raise SDCPUnsupportedError("设备身份不是已确认的 CHITU 旧 UDP 协议")
            self._cancel.clear()
            self._encoding = "utf-8"
            connection = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            with self._state:
                self._socket = connection
            try:
                # No SO_REUSEADDR: sharing this unsequenced transport is unsafe.
                connection.bind((self.local_ip, LEGACY_PORT))
                connection.connect((self.printer_ip, LEGACY_PORT))
            except OSError as exc:
                raise SDCPError("无法绑定或连接旧协议 UDP 3000，请检查端口是否被其他程序占用") from exc
            self._handshake(deadline)
            with self._state:
                self._connected = True
            self._notify(self.on_connection, True)
            return self.info
        except Exception:
            self.disconnect()
            raise
        finally:
            self._operation.release()

    def request_status(self) -> dict[str, Any]:
        raise SDCPUnsupportedError("此旧协议暂不提供实时状态")

    def request_attributes(self) -> dict[str, Any]:
        return copy.deepcopy(self.info.attributes) if self.info else {}

    def list_files(self) -> list[dict[str, Any]]:
        raise SDCPUnsupportedError("此旧协议暂不提供文件列表")

    def start_print(self, filename: str) -> None:
        raise SDCPUnsupportedError("此旧协议仅支持手动上传，请在打印机上开始打印")

    def delete_file(self, filename: str) -> None:
        raise SDCPUnsupportedError("此旧协议暂不提供远程删除")

    def pause_print(self) -> None:
        raise SDCPUnsupportedError("此旧协议暂不提供远程打印控制")

    def stop_print(self) -> None:
        raise SDCPUnsupportedError("此旧协议暂不提供远程打印控制")

    def continue_print(self) -> None:
        raise SDCPUnsupportedError("此旧协议暂不提供远程打印控制")

    def cancel_upload(self) -> None:
        # No proven cancel command; stop locally without finalizing partial data.
        self._cancel.set()

    @staticmethod
    def _unchanged(source, before: os.stat_result) -> None:
        current = os.fstat(source.fileno())
        if (current.st_size, current.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            raise SDCPError("切片文件在上传期间发生变化")

    def upload_file(self, path: Path, timeout: float = 1800.0) -> None:
        deadline = time.monotonic() + _timeout(timeout)
        if not self.connected or not self.info:
            raise SDCPError("打印机尚未连接")
        path = path.expanduser().resolve(strict=True)
        validate_slice_filename(path.name)
        if not path.is_file() or path.suffix.lower() not in supported_file_extensions(self.info):
            raise SDCPError("文件类型不在打印机支持的切片类型中")
        raw_size = self.info.attributes.get("BUFSIZE", 0)
        if isinstance(raw_size, bool) or not re.fullmatch(r"\d{1,5}", str(raw_size)) or int(raw_size) > MAX_PAYLOAD:
            raise SDCPError("旧协议设备声明的 BUFSIZE 无效")
        payload_size = int(raw_size) or DEFAULT_PAYLOAD
        if not self._operation.acquire(blocking=False):
            raise SDCPError("已有文件正在传输")
        self._cancel.clear()
        accepted = wire_bytes = size = 0
        started = time.monotonic()
        try:
            with path.open("rb") as source:
                before = os.fstat(source.fileno())
                size = before.st_size
                if not 0 < size <= 0xFFFFFFFF:
                    raise SDCPError("旧协议仅支持非空且小于 4 GiB 的切片文件")
                self._handshake(deadline)
                try:
                    filename = path.name.encode(self._encoding)
                except UnicodeError as exc:
                    raise SDCPError("文件名无法使用打印机要求的编码，请重命名后再试") from exc
                if any(c in filename for c in (0, 10, 13)) or len(filename) > 255:
                    raise SDCPError("旧协议上传文件名过长或包含控制字符")
                if not _is_ok(self._exchange(b"M28 " + filename, deadline)):
                    raise SDCPError("打印机未确认创建上传文件")
                resends: Counter[int] = Counter()
                resend_total = 0
                while accepted < size:
                    self._check(deadline)
                    self._unchanged(source, before)
                    source.seek(accepted)
                    chunk = source.read(min(payload_size, size - accepted))
                    if not chunk:
                        raise SDCPError("上传文件提前结束")
                    frame = chunk + struct.pack("<I", accepted)
                    checksum = 0
                    for byte in frame:
                        checksum ^= byte
                    reply = self._exchange(frame + bytes((checksum, 0x83)), deadline)
                    wire_bytes += len(chunk)
                    match = re.fullmatch(r"resend ([0-9]{1,10})", reply)
                    if match:
                        offset = int(match[1])
                        if offset > accepted or offset >= size:
                            raise SDCPError("打印机请求的重传偏移超出已发送范围")
                        resends[offset] += 1
                        resend_total += 1
                        if resends[offset] > MAX_RESENDS_PER_OFFSET or resend_total > MAX_RESENDS:
                            raise SDCPError("打印机显式请求重传次数过多")
                        accepted = offset
                    elif _is_ok(reply):
                        accepted += len(chunk)
                    else:
                        raise SDCPError("打印机拒绝数据包或未明确确认成功")
                    self._notify(self.on_transfer_metrics, {"bytes_sent": accepted, "total_bytes": size,
                                 "speed_bps": round(wire_bytes / max(0.001, time.monotonic() - started)), "started": True})
                    self._notify(self.on_transfer, min(accepted / size, 0.999), "正在传输切片")
                self._unchanged(source, before)
                if not _is_ok(self._exchange(b"M29", deadline)):
                    raise SDCPError("打印机未确认旧协议文件传输完成")
                self._unchanged(source, before)
                self._notify(self.on_transfer, 1.0, "传输完成")
        except Exception:
            self.disconnect()
            raise
        finally:
            self._notify(self.on_transfer_metrics, {"bytes_sent": accepted, "total_bytes": size,
                         "speed_bps": 0, "started": wire_bytes > 0})
            self._operation.release()
