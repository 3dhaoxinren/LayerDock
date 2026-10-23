"""Shared SDCP discovery and the V1 MQTT / HTTP pull transport."""

from __future__ import annotations

import hashlib
import http.server
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
import urllib.parse
import uuid
import ctypes
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from .mqtt import MqttBroker
from .config import EPAX_MODELS

logger = logging.getLogger(__name__)
UDP_PORT = 3000
MQTT_PORT = 1883
TRANSFER_HTTP_PORT = 1884


class SDCPError(RuntimeError):
    pass


class SDCPUnsupportedError(SDCPError):
    pass


@dataclass(frozen=True)
class PrinterInfo:
    printer_ip: str
    printer_id: str
    mainboard_id: str
    protocol_version: str
    attributes: dict[str, Any]
    initial_status: dict[str, Any]


def protocol_family(info: PrinterInfo) -> str:
    if info.protocol_version == 'CHITU-UDP':
        return 'chitu-udp'
    if info.protocol_version == 'EPAX-SMB':
        return 'epax-smb'
    version = str(info.protocol_version).upper().removeprefix('V')
    if re.fullmatch(r'1\.\d+\.\d+', version):
        return 'sdcp-v1'
    if re.fullmatch(r'3\.\d+\.\d+', version):
        return 'sdcp-v3'
    return 'unsupported'


def supported_file_extensions(info: PrinterInfo | None) -> tuple[str, ...]:
    """Use declared slice formats, without accepting firmware/executable types."""
    known = {'.goo', '.ctb', '.cbddlp', '.photon', '.photons', '.pws', '.pwmo',
             '.pwma', '.pwmb', '.pwms', '.pwmx', '.pwmsq', '.pwx', '.pw0',
             '.prz', '.cxdlp', '.cws', '.zcodex', '.lgs', '.lgs30', '.lgs120',
             '.svgx', '.fdg', '.phz'}
    declared = info.attributes.get('SupportFileType') if info else None
    if isinstance(declared, list):
        return tuple(sorted({'.' + value.lower().lstrip('.') for value in declared
                             if isinstance(value, str) and '.' + value.lower().lstrip('.') in known}))
    family = protocol_family(info) if info else 'sdcp-v1'
    if family == 'chitu-udp':
        return ('.cbddlp', '.ctb')
    return ('.ctb',) if family in ('sdcp-v3', 'epax-smb') else ('.goo',)


def validate_slice_filename(filename: str) -> None:
    if (not isinstance(filename, str) or not filename or len(filename.encode('utf-8')) > 255
            or filename in ('.', '..') or any(c in '/\\:"<>|?*' or ord(c) < 32 or ord(c) == 127 for c in filename)
            or filename[-1] in ' .'):
        raise SDCPError('切片文件名无效，请使用不含路径和特殊控制字符的文件名')


def create_printer_client(printer_ip: str, local_ip: str, *, model_hint: str = '', **callbacks):
    if model_hint and model_hint not in EPAX_MODELS:
        raise SDCPError('不支持的手动机型配置')
    info = discover_printer(printer_ip, local_ip)
    family = protocol_family(info)
    if model_hint:
        if family != 'chitu-udp' or not info.attributes.get('SAMBA_NAME'):
            raise SDCPError('设备未报告 EPAX 所需的 SMB 共享凭据，请使用自动识别')
        from .epax_smb import EpaxSmbPrinterClient
        info = replace(info, protocol_version='EPAX-SMB',
                       attributes=dict(info.attributes, MachineName=model_hint))
        return EpaxSmbPrinterClient(printer_ip, local_ip, info=info, **callbacks)
    if family == 'chitu-udp':
        from .legacy_chitu import LegacyChituPrinterClient
        return LegacyChituPrinterClient(printer_ip, local_ip, info=info, **callbacks)
    if family == 'sdcp-v1':
        return SDCPPrinterClient(printer_ip, local_ip, info=info, **callbacks)
    if family == 'sdcp-v3':
        from .sdcp_v3 import SDCPV3PrinterClient
        return SDCPV3PrinterClient(printer_ip, local_ip, info=info, **callbacks)
    raise SDCPUnsupportedError(f'设备报告的协议 {info.protocol_version or "未知"} 尚未完成适配')


def local_ip_for(remote_ip: str) -> str:
    """Ask the OS which local IPv4 address routes to the printer."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((remote_ip, UDP_PORT))
        return probe.getsockname()[0]
    finally:
        probe.close()


def _ipv4_interfaces() -> list[tuple[str, int]]:
    """Return configured IPv4 addresses and prefix lengths on Windows."""
    if os.name != "nt":
        result = []
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = item[4][0]
            if not ipaddress.IPv4Address(ip).is_loopback:
                result.append((ip, 24))
        return list(dict.fromkeys(result))

    class SocketAddress(ctypes.Structure):
        _fields_ = [("lpSockaddr", ctypes.c_void_p), ("iSockaddrLength", ctypes.c_int)]

    class UnicastAddress(ctypes.Structure):
        pass

    UnicastAddress._fields_ = [
        ("Length", ctypes.c_ulong),
        ("Flags", ctypes.c_ulong),
        ("Next", ctypes.POINTER(UnicastAddress)),
        ("Address", SocketAddress),
        ("PrefixOrigin", ctypes.c_int),
        ("SuffixOrigin", ctypes.c_int),
        ("DadState", ctypes.c_int),
        ("ValidLifetime", ctypes.c_ulong),
        ("PreferredLifetime", ctypes.c_ulong),
        ("LeaseLifetime", ctypes.c_ulong),
        ("OnLinkPrefixLength", ctypes.c_ubyte),
    ]

    class AdapterAddresses(ctypes.Structure):
        pass

    AdapterAddresses._fields_ = [
        ("Length", ctypes.c_ulong),
        ("IfIndex", ctypes.c_ulong),
        ("Next", ctypes.POINTER(AdapterAddresses)),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.POINTER(UnicastAddress)),
    ]

    get_adapters = ctypes.WinDLL("iphlpapi.dll").GetAdaptersAddresses
    get_adapters.argtypes = [
        ctypes.c_ulong,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.POINTER(AdapterAddresses),
        ctypes.POINTER(ctypes.c_ulong),
    ]
    get_adapters.restype = ctypes.c_ulong
    buffer_size = ctypes.c_ulong(15_000)
    buffer = ctypes.create_string_buffer(buffer_size.value)
    result_code = get_adapters(2, 0x0000000E, None, ctypes.cast(buffer, ctypes.POINTER(AdapterAddresses)), ctypes.byref(buffer_size))
    if result_code == 111:
        buffer = ctypes.create_string_buffer(buffer_size.value)
        result_code = get_adapters(2, 0x0000000E, None, ctypes.cast(buffer, ctypes.POINTER(AdapterAddresses)), ctypes.byref(buffer_size))
    if result_code != 0:
        raise SDCPError(f"读取本机网络接口失败（Windows 错误 {result_code}）")

    interfaces: list[tuple[str, int]] = []
    adapter = ctypes.cast(buffer, ctypes.POINTER(AdapterAddresses))
    while adapter:
        unicast = adapter.contents.FirstUnicastAddress
        while unicast:
            sockaddr = unicast.contents.Address.lpSockaddr
            if sockaddr and ctypes.cast(sockaddr, ctypes.POINTER(ctypes.c_ushort)).contents.value == socket.AF_INET:
                ip = socket.inet_ntoa(ctypes.string_at(sockaddr + 4, 4))
                address = ipaddress.IPv4Address(ip)
                prefix = int(unicast.contents.OnLinkPrefixLength)
                if not address.is_loopback and not address.is_unspecified and prefix <= 32:
                    interfaces.append((ip, prefix))
            unicast = unicast.contents.Next
        adapter = adapter.contents.Next
    return list(dict.fromkeys(interfaces))


def _broadcast_addresses(interfaces: list[tuple[str, int]]) -> list[str]:
    targets = {"255.255.255.255"}
    for address, prefix in interfaces:
        if prefix >= 31:
            continue
        try:
            targets.add(str(ipaddress.ip_network(f"{address}/{prefix}", strict=False).broadcast_address))
        except ValueError:
            continue
    return sorted(targets)


def discover_printers(timeout: float = 4.0) -> list[PrinterInfo]:
    """Broadcast the common discovery query on local IPv4 networks."""
    try:
        targets = _broadcast_addresses(_ipv4_interfaces())
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.25)
        sock.bind(("0.0.0.0", 0))
    except OSError as exc:
        raise SDCPError(f"无法启动局域网搜索：{exc}") from exc

    found: dict[str, PrinterInfo] = {}
    try:
        for target in targets:
            try:
                sock.sendto(b"M99999", (target, UDP_PORT))
            except OSError:
                logger.debug("SDCP discovery broadcast failed on %s", target, exc_info=True)
        deadline = time.monotonic() + max(0.5, timeout)
        while time.monotonic() < deadline:
            try:
                packet, peer = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError as exc:
                raise SDCPError(f"读取局域网搜索结果失败：{exc}") from exc
            try:
                found[peer[0]] = parse_discovery_packet(peer[0], packet)
            except SDCPError:
                logger.debug("Ignoring non-printer SDCP discovery response from %s", peer[0])
    finally:
        sock.close()
    return sorted(found.values(), key=lambda printer: printer.printer_ip)


def _extract_json(packet: bytes) -> dict[str, Any] | None:
    text = packet.decode("utf-8", errors="ignore")
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except (json.JSONDecodeError, RecursionError):
            continue
        if isinstance(value, dict):
            return value
    return None


def parse_discovery_packet(printer_ip: str, packet: bytes) -> PrinterInfo:
    message = _extract_json(packet)
    if message is not None:
        return parse_discovery(printer_ip, message)
    from .legacy_chitu import parse_legacy_discovery
    info = parse_legacy_discovery(printer_ip, packet)
    if info is None:
        raise SDCPError('不是已识别的打印机发现响应')
    return info


def parse_discovery(printer_ip: str, message: dict[str, Any]) -> PrinterInfo:
    if not isinstance(message, dict):
        raise SDCPError("设备响应格式无效")
    data = message.get("Data") or {}
    if not isinstance(data, dict):
        data = {}
    attributes = data.get("Attributes") or message.get("Attributes") or {}
    if not isinstance(attributes, dict):
        attributes = {}
    # V3 puts discovery attributes directly in Data. Peer IP remains authoritative.
    if not attributes and data.get('ProtocolVersion'):
        attributes = {key: value for key, value in data.items() if key not in ('Status', 'Attributes')}
    status = data.get("Status") or message.get("Status") or {}
    if not isinstance(status, dict):
        status = {}
    mainboard_id = (
        data.get("MainboardID")
        or attributes.get("MainboardID")
        or attributes.get("MainboardId")
        or message.get("MainboardID")
        or ""
    )
    printer_id = str(message.get("Id") or data.get("Id") or mainboard_id)
    if not mainboard_id:
        raise SDCPError("设备响应中没有 MainboardID，无法建立 SDCP 连接")
    mainboard_id = str(mainboard_id)
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", mainboard_id):
        raise SDCPError("设备响应中的 MainboardID 格式无效")
    return PrinterInfo(
        printer_ip=printer_ip,
        printer_id=printer_id,
        mainboard_id=mainboard_id,
        protocol_version=str(attributes.get("ProtocolVersion") or ""),
        attributes=attributes,
        initial_status=status,
    )


def discover_printer(printer_ip: str, local_ip: str, timeout: float = 3.0) -> PrinterInfo:
    try:
        ipaddress.IPv4Address(printer_ip)
        ipaddress.IPv4Address(local_ip)
    except ipaddress.AddressValueError as exc:
        raise SDCPError("打印机和电脑地址必须是有效的 IPv4 地址") from exc

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(0.25)
    try:
        sock.bind((local_ip, 0))
        sock.sendto(b"M99999", (printer_ip, UDP_PORT))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                packet, peer = sock.recvfrom(65535)
            except socket.timeout:
                continue
            if peer[0] != printer_ip:
                continue
            try:
                return parse_discovery_packet(printer_ip, packet)
            except SDCPError:
                continue
    except OSError as exc:
        raise SDCPError(f"UDP 发现失败：{exc}") from exc
    finally:
        sock.close()
    raise SDCPError("没有收到打印机响应。请检查 IP、Wi-Fi 和 Windows 防火墙。")


class _DownloadHandler(http.server.BaseHTTPRequestHandler):
    server: "_FileServer"

    def _authorized(self) -> bool:
        expected = self.server.expected_path
        request_path = urllib.parse.urlsplit(self.path).path
        if self.client_address[0].split("%", 1)[0].removeprefix("::ffff:") != self.server.allowed_ip:
            self.send_error(403)
            return False
        if request_path != expected:
            self.send_error(404)
            return False
        return True

    def _headers(self, start: int = 0, end: int | None = None, *, partial: bool = False) -> None:
        end = self.server.file_size - 1 if end is None else end
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header('Content-Range', f'bytes {start}-{end}/{self.server.file_size}')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_HEAD(self) -> None:
        if self._authorized():
            self._headers()
            logger.info("Printer queried slice size: %d bytes", self.server.file_size)

    def do_GET(self) -> None:
        if not self._authorized():
            return
        start, end = 0, self.server.file_size - 1
        value = self.headers.get('Range')
        if value:
            match = re.fullmatch(r'bytes=(\d{0,20})-(\d{0,20})', value)
            if not match or not any(match.groups()):
                self.send_error(400, 'Only one byte range is supported')
                return
            first, last = match.groups()
            if first:
                start = int(first)
                end = min(int(last), end) if last else end
            else:
                start = max(0, self.server.file_size - int(last))
            if start > end or start >= self.server.file_size:
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{self.server.file_size}')
                self.send_header('Content-Length', '0')
                self.send_header('Connection', 'close')
                self.end_headers()
                return
        try:
            with self.server.source.open("rb") as source:
                self.connection.settimeout(15)
                self.server.begin_download()
                self._headers(start, end, partial=bool(value))
                source.seek(start)
                cursor = start
                while cursor <= end and (chunk := source.read(min(128 * 1024, end - cursor + 1))):
                    self.wfile.write(chunk)
                    self.server.record_bytes(len(chunk), offset=cursor)
                    cursor += len(chunk)
                logger.info("Slice HTTP stream sent: bytes %d-%d", start, cursor - 1)
        except (BrokenPipeError, ConnectionResetError, OSError):
            logger.info("Printer download connection ended before completion")

    def log_message(self, _format: str, *_args: Any) -> None:
        return


class _FileServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, local_ip: str, printer_ip: str, source: Path, token: str, size: int, *, port: int = 0) -> None:
        self.allowed_ip = printer_ip
        self.source = source
        self.expected_path = f"/{token}.ctb"
        self.file_size = size
        self._progress_lock = threading.Lock()
        self.download_started = threading.Event()
        self._bytes_sent = 0
        self._wire_sent = 0
        self._ranges: list[tuple[int, int]] = []
        self._started_at = 0.0
        self._last_activity = 0.0
        self._speed_samples: deque[tuple[float, int]] = deque()
        super().__init__((local_ip, port), _DownloadHandler)

    def begin_download(self) -> None:
        with self._progress_lock:
            if not self._started_at:
                self._started_at = self._last_activity = time.monotonic()
                self._speed_samples.append((self._started_at, 0))
            self.download_started.set()
        logger.info("Printer connected to slice HTTP port %d", self.server_port)

    def record_bytes(self, count: int, *, offset: int | None = None) -> None:
        with self._progress_lock:
            self._wire_sent += count
            if offset is None:
                self._bytes_sent = min(self.file_size, self._bytes_sent + count)
            else:
                merged = []
                for start, end in sorted(self._ranges + [(offset, min(offset + count, self.file_size))]):
                    if merged and start <= merged[-1][1]:
                        merged[-1] = (merged[-1][0], max(merged[-1][1], end))
                    else:
                        merged.append((start, end))
                # Only completed byte ranges count; retries must not double progress.
                self._ranges = merged[:1024]
                self._bytes_sent = sum(end - start for start, end in self._ranges)
            self._last_activity = time.monotonic()

    def transfer_snapshot(self) -> dict[str, Any]:
        with self._progress_lock:
            now = time.monotonic()
            speed = 0.0
            if self._started_at:
                self._speed_samples.append((now, self._wire_sent))
                while len(self._speed_samples) > 2 and self._speed_samples[1][0] <= now - 2:
                    self._speed_samples.popleft()
                first_time, first_bytes = self._speed_samples[0]
                if now > first_time:
                    speed = max(0.0, (self._wire_sent - first_bytes) / (now - first_time))
            return dict(bytes_sent=self._bytes_sent, total_bytes=self.file_size,
                        speed_bps=round(speed), started=bool(self._started_at),
                        last_activity=self._last_activity)


class SDCPPrinterClient:
    """Own one broker connection and the request/status lifecycle for one printer."""

    def __init__(
        self,
        printer_ip: str,
        local_ip: str,
        *,
        on_status: Callable[[dict[str, Any]], None] | None = None,
        on_transfer: Callable[[float, str], None] | None = None,
        on_transfer_metrics: Callable[[dict[str, Any]], None] | None = None,
        on_connection: Callable[[bool], None] | None = None,
        info: PrinterInfo | None = None,
    ) -> None:
        self.printer_ip = printer_ip
        self.local_ip = local_ip
        self.on_status = on_status
        self.on_transfer = on_transfer
        self.on_transfer_metrics = on_transfer_metrics
        self.on_connection = on_connection
        self.info: PrinterInfo | None = info
        self.broker: MqttBroker | None = None
        self._pending: dict[str, tuple[int, threading.Event, dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._status_changed = threading.Condition(self._status_lock)
        self._status_revision = 0
        self._connection_revision = 0
        self._latest_status: dict[str, Any] = {}
        self._upload_lock = threading.Lock()
        self._upload_done: threading.Event | None = None
        self._upload_started = False
        self._upload_result: bool | None = None
        self._upload_filename = ""
        self._upload_sent = 0
        self._upload_size = 0
        self._upload_server: _FileServer | None = None

    @property
    def connected(self) -> bool:
        return bool(self.info and self.broker and self.broker.is_connected(self.info.mainboard_id))

    @property
    def latest_status(self) -> dict[str, Any]:
        with self._status_lock:
            return dict(self._latest_status)

    def connect(self, timeout: float = 12.0) -> PrinterInfo:
        if self.connected:
            assert self.info is not None
            return self.info
        self.info = self.info or discover_printer(self.printer_ip, self.local_ip)
        if protocol_family(self.info) != 'sdcp-v1':
            raise SDCPUnsupportedError(f"MQTT 传输需要 SDCP V1；设备报告 {self.info.protocol_version}")
        with self._status_lock:
            self._latest_status = self.info.initial_status

        broker = MqttBroker(
            self.local_ip,
            MQTT_PORT,
            {self.printer_ip},
            on_publish=self._on_publish,
            on_connect=self._on_mqtt_connect,
            on_disconnect=self._on_mqtt_disconnect,
        )
        try:
            broker.start()
        except OSError as exc:
            raise SDCPError(f"无法监听 TCP {MQTT_PORT}：{exc}") from exc
        self.broker = broker
        try:
            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                udp.bind((self.local_ip, 0))
                udp.sendto(f"M66666 {MQTT_PORT}".encode("ascii"), (self.printer_ip, UDP_PORT))
            finally:
                udp.close()
            if not broker.wait_connected(self.info.mainboard_id, timeout):
                raise SDCPError(
                    f"已向打印机发送回连请求，但它未能在 {timeout:g} 秒内完成 MQTT 握手。"
                    f"请检查 Windows 防火墙或网络策略是否允许打印机 {self.printer_ip} "
                    f"访问本机 {self.local_ip}:{MQTT_PORT}/TCP。临时 HTTP 端口只在上传切片时使用。"
                )
        except Exception:
            broker.stop()
            self.broker = None
            raise
        if self.on_connection:
            self.on_connection(True)
        return self.info

    def disconnect(self) -> None:
        broker, self.broker = self.broker, None
        self._fail_pending()
        if broker:
            broker.stop()
        if self.on_connection:
            self.on_connection(False)

    def _on_mqtt_connect(self, client_id: str) -> None:
        logger.info("Printer MQTT connected as %s", client_id)

    def _on_mqtt_disconnect(self, client_id: str) -> None:
        logger.info('Printer MQTT disconnected: %s; listener retained for reconnect', client_id)
        if self.info and client_id == self.info.mainboard_id:
            self._fail_pending()
            if self.on_connection:
                self.on_connection(False)

    def _fail_pending(self) -> None:
        with self._pending_lock:
            for _, event, result in self._pending.values():
                if not event.is_set():
                    result['error'] = '打印机连接已断开；命令不会自动重试'
                    event.set()
        with self._status_changed:
            self._connection_revision += 1
            self._status_changed.notify_all()
        if self._upload_done is not None and not self._upload_done.is_set():
            self._upload_result = False
            self._upload_done.set()

    def _on_publish(self, topic: str, payload: bytes, _client_id: str) -> None:
        try:
            message = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            logger.warning("Ignoring non-JSON SDCP message on %s", topic)
            return
        if not isinstance(message, dict) or not self.info or _client_id != self.info.mainboard_id:
            return

        data = message.get("Data") or {}
        if not isinstance(data, dict):
            return
        if 'MainboardID' in data and data['MainboardID'] != self.info.mainboard_id:
            return
        if topic == f"/sdcp/response/{self.info.mainboard_id}":
            request_id = data.get("RequestID")
            if not isinstance(request_id, str) or len(request_id) > 128:
                return
            with self._pending_lock:
                pending = self._pending.get(request_id)
                if (pending and not pending[1].is_set()
                        and type(data.get('Cmd')) is int and data['Cmd'] == pending[0]):
                    pending[2]["message"] = message
                    pending[1].set()
        elif topic == f"/sdcp/status/{self.info.mainboard_id}":
            status = data.get("Status") or {}
            if not isinstance(status, dict):
                return
            with self._status_changed:
                self._latest_status = dict(status)
                self._status_revision += 1
                self._status_changed.notify_all()
            if self.on_status:
                self.on_status(status)
            self._track_transfer(status)

    def _track_transfer(self, status: dict[str, Any]) -> None:
        done = self._upload_done
        if not done or done.is_set():
            return
        transfer = status.get("FileTransferInfo") or {}
        if not isinstance(transfer, dict) or not self._upload_filename or transfer.get('Filename') != self._upload_filename:
            return
        try:
            transfer_status = int(transfer.get("Status", -1))
            offset = int(transfer.get("DownloadOffset", 0))
            total = int(transfer.get("FileTotalSize", 0))
        except (TypeError, ValueError):
            return
        if self._upload_size <= 0 or total != self._upload_size or not 0 <= offset <= total:
            return
        current = status.get("CurrentStatus", 0)
        if isinstance(current, list):
            current = current[0] if current else 0
        try:
            current = int(current)
        except (TypeError, ValueError):
            current = -1

        http_started = bool(self._upload_server and self._upload_server.download_started.is_set())
        if current == 2 or http_started:
            self._upload_started = True
        # Idle status retains the previous transfer's offset/result. It cannot
        # start or finish a new upload before this task has actually begun.
        if not self._upload_started:
            return
        delivered = max(offset, self._upload_sent)
        expected = self._upload_size
        progress = min(1.0, delivered / expected) if expected > 0 else 0.0
        if self.on_transfer:
            label = ("文件已发送，等待打印机确认" if expected > 0 and delivered >= expected
                     else "正在传输切片" if delivered > 0 else "等待打印机连接传输端口")
            self.on_transfer(progress, label)
        if transfer_status == 3 or (current == 0 and transfer_status == 2 and delivered >= expected):
            self._upload_result = transfer_status == 2
            done.set()
            if self.on_transfer:
                self.on_transfer(1.0 if transfer_status == 2 else progress,
                                 "传输完成" if transfer_status == 2 else "打印机报告传输失败")

    def send_command(self, command: int, data: dict[str, Any] | None = None, timeout: float = 6.0) -> dict[str, Any]:
        broker = self.broker
        if not self.info or not broker or not self.connected:
            raise SDCPError("打印机尚未连接")
        request_id = uuid.uuid4().hex
        event = threading.Event()
        result: dict[str, Any] = {}
        with self._pending_lock:
            if broker is not self.broker or not self.connected:
                raise SDCPError('打印机连接已断开；命令不会自动重试')
            self._pending[request_id] = (command, event, result)
        envelope = {
            "Id": self.info.printer_id,
            "Data": {
                "Cmd": command,
                "Data": data or {},
                "RequestID": request_id,
                "MainboardID": self.info.mainboard_id,
                "Timestamp": int(time.time()),
                "From": 0,
            },
        }
        try:
            broker.publish(
                f"/sdcp/request/{self.info.mainboard_id}",
                json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            )
            if not event.wait(timeout):
                raise SDCPError(f"等待打印机响应超时（命令 {command}）")
            if 'error' in result:
                raise SDCPError(result['error'])
            response = result.get("message") or {}
            response_data = response['Data'].get('Data')
            if response_data is None and command in (0, 1, 258):
                response_data = {}
            if not isinstance(response_data, dict):
                raise SDCPError('打印机响应内容无效；命令不会自动重试')
            ack = response_data.get('Ack')
            # Older V1 Cmd258 replies with Data={} when listing is unsupported.
            # Read-only status/attribute calls also have their own freshness checks.
            if not ('Ack' not in response_data and command in (0, 1, 258)):
                if type(ack) not in (int, str) or str(ack) != '0':
                    raise SDCPError(f'打印机未明确确认命令 {command} 成功；命令不会自动重试')
            return response
        finally:
            with self._pending_lock:
                self._pending.pop(request_id, None)

    def request_status(self) -> dict[str, Any]:
        with self._status_lock:
            previous_revision = self._status_revision
            connection_revision = self._connection_revision
        self.send_command(0, timeout=5.0)
        deadline = time.monotonic() + 4.0
        with self._status_changed:
            while self._status_revision <= previous_revision:
                if connection_revision != self._connection_revision or not self.connected:
                    raise SDCPError('等待状态时打印机连接已断开')
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SDCPError("打印机确认了状态请求，但没有返回新状态")
                self._status_changed.wait(remaining)
            if connection_revision != self._connection_revision:
                raise SDCPError('等待状态时打印机连接已断开')
        return self.latest_status

    def request_attributes(self) -> dict[str, Any]:
        response = self.send_command(1, timeout=5.0)
        data = (response.get("Data") or {}).get("Data") or {}
        return data.get("Attributes") or data

    def list_files(self) -> Any:
        response = self.send_command(258, {"Url": "/"}, timeout=10.0)
        envelope = response.get("Data")
        if not isinstance(envelope, dict):
            raise SDCPError("打印机返回的文件列表响应格式无效")
        data = envelope.get("Data")
        if data is None or (isinstance(data, dict) and "FileList" not in data):
            raise SDCPUnsupportedError("此固件未提供网络文件列表，可配置维护终端进行只读浏览")
        if not isinstance(data, dict) or not isinstance(data["FileList"], (list, dict)):
            raise SDCPError("打印机返回的文件列表格式无效")
        return data["FileList"]

    def delete_file(self, filename: str) -> None:
        self.send_command(259, {"FileList": [filename], "FolderList": []}, timeout=10.0)

    def start_print(self, filename: str) -> None:
        response = self.send_command(128, {"Filename": filename, "Startlayer": 0}, timeout=10.0)
        envelope = response.get('Data')
        data = envelope.get('Data') if isinstance(envelope, dict) else None
        if not isinstance(data, dict) or str(data.get('Ack')) != '0':
            raise SDCPError('开始打印结果未确认，请查看打印机状态后再操作；程序不会自动重试')

    def pause_print(self) -> None:
        self.send_command(129, timeout=10.0)

    def stop_print(self) -> None:
        self.send_command(130, timeout=10.0)

    def continue_print(self) -> None:
        self.send_command(131, timeout=10.0)

    def _wait_for_upload(self, server: _FileServer, timeout: float, *, connect_timeout: float = 25.0,
                         stall_timeout: float = 45.0) -> None:
        began = time.monotonic()
        assert self._upload_done is not None
        while True:
            finished = self._upload_done.wait(0.5)
            metrics = server.transfer_snapshot()
            self._upload_sent = metrics['bytes_sent']
            public_metrics = {k: v for k, v in metrics.items() if k != 'last_activity'}
            if finished:
                public_metrics['speed_bps'] = 0
            if self.on_transfer_metrics:
                self.on_transfer_metrics(public_metrics)
            if finished:
                if not self._upload_result:
                    raise SDCPError('打印机报告传输失败')
                if self.on_transfer:
                    self.on_transfer(1.0, '传输完成')
                return
            now = time.monotonic()
            if not self.connected:
                raise SDCPError('传输过程中打印机连接已断开')
            if not metrics['started'] and now - began >= connect_timeout:
                raise SDCPError(f'打印机未连接传输端口 {self.local_ip}:{server.server_port}（已等待 {connect_timeout:g} 秒）。'
                                f'请检查防火墙是否允许打印机 {self.printer_ip} 访问此 TCP 端口。')
            if (metrics['started'] and metrics['bytes_sent'] < metrics['total_bytes']
                    and now - metrics['last_activity'] >= stall_timeout):
                raise SDCPError(f'传输已连续 {stall_timeout:g} 秒没有数据，请检查打印机网络后重试')
            if now - began >= timeout:
                raise SDCPError('文件传输确认超时，请检查打印机状态后重试')
            if self.on_transfer and metrics['started']:
                progress = min(1.0, metrics['bytes_sent'] / metrics['total_bytes'])
                self.on_transfer(progress, '文件已发送，等待打印机确认' if progress >= 1 else '正在传输切片')

    def upload_file(self, path: Path, timeout: float = 1800.0) -> None:
        path = path.expanduser().resolve(strict=True)
        if path.suffix.lower() not in supported_file_extensions(self.info) or not path.is_file():
            raise SDCPError("文件格式不在这台打印机支持的切片格式中")
        validate_slice_filename(path.name)
        if not self.info or not self.connected:
            raise SDCPError("打印机尚未连接")
        if not self._upload_lock.acquire(blocking=False):
            raise SDCPError("已有文件正在传输")

        server: _FileServer | None = None
        thread: threading.Thread | None = None
        self._upload_done = threading.Event()
        self._upload_started = False
        self._upload_result = None
        self._upload_filename = path.name
        self._upload_sent = 0
        self._upload_size = 0
        try:
            before = path.stat()
            md5 = hashlib.md5(usedforsecurity=False)
            with path.open("rb") as source:
                while chunk := source.read(1024 * 1024):
                    md5.update(chunk)
            after = path.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise SDCPError("文件在读取期间仍有变化，请等待切片软件完成后重试")
            if after.st_size <= 0:
                raise SDCPError("切片文件为空")
            self._upload_size = after.st_size

            token = secrets.token_hex(16)
            try:
                server = _FileServer(self.local_ip, self.printer_ip, path, token, after.st_size, port=TRANSFER_HTTP_PORT)
            except OSError as exc:
                raise SDCPError(f'无法监听切片传输端口 TCP {TRANSFER_HTTP_PORT}，请检查是否被其他程序占用') from exc
            self._upload_server = server
            thread = threading.Thread(target=server.serve_forever, name="sdcp-file-http", daemon=True)
            thread.start()
            logger.info("Slice upload prepared: %d bytes; HTTP %s:%d", after.st_size, self.local_ip, server.server_port)
            url = f"http://${{ipaddr}}:{server.server_port}/{token}.ctb"
            self.send_command(256, {
                "Check": 0,
                "CleanCache": 1,
                "Compress": 0,
                "FileSize": after.st_size,
                "Filename": path.name,
                "MD5": md5.hexdigest(),
                "URL": url,
            }, timeout=20.0)

            if self.on_transfer:
                self.on_transfer(0.0, "已发送任务，等待打印机拉取文件")
            self._wait_for_upload(server, timeout)
        finally:
            if server:
                server.shutdown()
                server.server_close()
            if thread:
                thread.join(1.0)
            self._upload_done = None
            self._upload_server = None
            self._upload_lock.release()


def printer_activity(status: dict[str, Any], info: PrinterInfo | None = None) -> dict[str, Any]:
    """Interpret retained print results without altering the raw device report.

    SDCP V1 completion is 16; V3 completion is 9. Some V1 firmware keeps
    CurrentStatus=1 until the result screen is dismissed. Layer/elapsed-time
    progress alone is never evidence that motion or printing has finished.
    """
    unknown = dict(idle=False, completed=False, print_active=False, label='状态未知')
    if not isinstance(status, dict):
        return unknown
    current = status.get('CurrentStatus')
    values = current if isinstance(current, list) else [current]
    if not values or any(not re.fullmatch(r'[0-9]{1,3}', str(value)) for value in values):
        return unknown
    tasks = {int(value) for value in values}
    job = status.get('PrintInfo')
    job = job if isinstance(job, dict) else {}
    family = protocol_family(info) if info else 'unsupported'
    completion_code = {'sdcp-v1': 16, 'sdcp-v3': 9}.get(family)
    finished = completion_code is not None and str(job.get('Status')) == str(completion_code)
    # Another task (transfer, exposure test, self-check or unknown code) wins
    # over a retained completed print, including V3 simultaneous task arrays.
    completed = finished and tasks <= {0, 1}
    idle = tasks == {0} or completed
    print_active = 1 in tasks and not finished
    label = ('打印完成' if completed else '空闲' if idle else
             '打印中' if print_active else '传输中' if 2 in tasks else '忙碌')
    return dict(idle=idle, completed=completed, print_active=print_active, label=label)


def is_printer_idle(status: dict[str, Any], info: PrinterInfo | None = None) -> bool:
    return printer_activity(status, info)['idle']
