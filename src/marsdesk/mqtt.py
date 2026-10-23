"""A deliberately small MQTT 3.x broker for a single SDCP printer on a LAN."""

from __future__ import annotations

import logging
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

logger = logging.getLogger(__name__)
MAX_PACKET_SIZE = 4 * 1024 * 1024


class MQTTError(ValueError):
    pass


def encode_remaining_length(length: int) -> bytes:
    if length < 0 or length > 268_435_455:
        raise MQTTError("invalid MQTT remaining length")
    result = bytearray()
    while True:
        digit = length % 128
        length //= 128
        if length:
            digit |= 0x80
        result.append(digit)
        if not length:
            return bytes(result)


def encode_utf8(value: str) -> bytes:
    encoded = value.encode("utf-8")
    if len(encoded) > 65535:
        raise MQTTError("MQTT string is too long")
    return len(encoded).to_bytes(2, "big") + encoded


def encode_publish(topic: str, payload: bytes, qos: int = 0) -> bytes:
    if qos not in (0, 1):
        raise MQTTError("only QoS 0 and 1 are supported")
    body = bytearray(encode_utf8(topic))
    if qos:
        body.extend((1).to_bytes(2, "big"))
    body.extend(payload)
    header = 0x30 | (qos << 1)
    return bytes([header]) + encode_remaining_length(len(body)) + body


def extract_packets(buffer: bytes) -> tuple[list[tuple[int, int, bytes]], bytes]:
    """Return complete MQTT packets and retain any incomplete tail."""
    packets: list[tuple[int, int, bytes]] = []
    offset = 0
    while offset < len(buffer):
        if len(buffer) - offset < 2:
            break
        first = buffer[offset]
        multiplier = 1
        remaining = 0
        pos = offset + 1
        for _ in range(4):
            if pos >= len(buffer):
                return packets, buffer[offset:]
            digit = buffer[pos]
            pos += 1
            remaining += (digit & 0x7F) * multiplier
            if not digit & 0x80:
                break
            multiplier *= 128
        else:
            raise MQTTError("malformed MQTT remaining length")
        if remaining > MAX_PACKET_SIZE:
            raise MQTTError("MQTT packet exceeds the size limit")
        end = pos + remaining
        if end > len(buffer):
            break
        packets.append((first >> 4, first & 0x0F, buffer[pos:end]))
        offset = end
    return packets, buffer[offset:]


def _read_utf8(packet: bytes, offset: int) -> tuple[str, int]:
    if offset + 2 > len(packet):
        raise MQTTError("truncated MQTT string")
    size = int.from_bytes(packet[offset:offset + 2], "big")
    offset += 2
    if offset + size > len(packet):
        raise MQTTError("truncated MQTT string body")
    try:
        return packet[offset:offset + size].decode("utf-8"), offset + size
    except UnicodeDecodeError as exc:
        raise MQTTError("invalid UTF-8 in MQTT string") from exc


@dataclass(eq=False)
class _Client:
    sock: socket.socket
    peer_ip: str
    peer_port: int
    client_id: str = ""
    subscriptions: set[str] = field(default_factory=set)
    send_lock: threading.Lock = field(default_factory=threading.Lock)

    def send(self, packet: bytes) -> None:
        with self.send_lock:
            self.sock.sendall(packet)


class MqttBroker:
    """Accept only the configured printer address and publish to its subscriptions."""

    def __init__(
        self,
        host: str,
        port: int,
        allowed_peers: set[str],
        *,
        on_publish: Callable[[str, bytes, str], None],
        on_connect: Callable[[str], None] | None = None,
        on_disconnect: Callable[[str], None] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.allowed_peers = {_normalize_ip(ip) for ip in allowed_peers}
        self.on_publish = on_publish
        self.on_connect = on_connect
        self.on_disconnect = on_disconnect
        self._server: socket.socket | None = None
        self._stop = threading.Event()
        self._clients: dict[str, _Client] = {}
        self._clients_lock = threading.RLock()
        self._connected = threading.Condition(self._clients_lock)
        self._accept_thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int] | None:
        if self._server is None:
            return None
        host, port = self._server.getsockname()[:2]
        return str(host), int(port)

    def start(self) -> None:
        if self._server is not None:
            return
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((self.host, self.port))
        server.listen(4)
        server.settimeout(0.5)
        self._server = server
        self._stop.clear()
        self._accept_thread = threading.Thread(target=self._accept_loop, name="sdcp-mqtt", daemon=True)
        self._accept_thread.start()

    def stop(self) -> None:
        self._stop.set()
        server, self._server = self._server, None
        if server:
            try:
                server.close()
            except OSError:
                pass
        with self._clients_lock:
            clients = list(self._clients.values())
            self._clients.clear()
            self._connected.notify_all()
        for client in clients:
            try:
                client.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                client.sock.close()
            except OSError:
                pass
        if self._accept_thread:
            self._accept_thread.join(1.0)
            self._accept_thread = None

    def wait_connected(self, client_id: str, timeout: float) -> bool:
        end = time.monotonic() + timeout
        with self._connected:
            while not self._stop.is_set():
                if client_id in self._clients:
                    return True
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return False
                self._connected.wait(remaining)
        return False

    def is_connected(self, client_id: str) -> bool:
        with self._clients_lock:
            return client_id in self._clients

    def publish(self, topic: str, payload: bytes) -> None:
        packet = encode_publish(topic, payload)
        with self._clients_lock:
            recipients = [
                client for client in self._clients.values()
                if any(_topic_matches(filt, topic) for filt in client.subscriptions)
            ]
        stale: list[_Client] = []
        for client in recipients:
            try:
                client.send(packet)
            except OSError:
                stale.append(client)
        for client in stale:
            self._remove_client(client)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            server = self._server
            if server is None:
                return
            try:
                sock, address = server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            peer_ip = _normalize_ip(address[0])
            if self.allowed_peers and peer_ip not in self.allowed_peers:
                sock.close()
                continue
            client = _Client(sock=sock, peer_ip=peer_ip, peer_port=address[1])
            client_thread = threading.Thread(
                target=self._client_loop,
                args=(client,),
                name="sdcp-mqtt-client",
                daemon=True,
            )
            client_thread.start()

    def _client_loop(self, client: _Client) -> None:
        buf = b""
        client.sock.settimeout(1.0)
        try:
            while not self._stop.is_set():
                try:
                    chunk = client.sock.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk
                packets, buf = extract_packets(buf)
                for packet_type, flags, packet in packets:
                    self._handle_packet(client, packet_type, flags, packet)
        except (OSError, MQTTError):
            logger.debug("Closing MQTT client %s after protocol/socket error", client.peer_ip, exc_info=True)
        finally:
            self._remove_client(client)

    def _handle_packet(self, client: _Client, packet_type: int, flags: int, packet: bytes) -> None:
        if packet_type == 1:
            if len(packet) < 10:
                raise MQTTError("truncated CONNECT packet")
            protocol, offset = _read_utf8(packet, 0)
            if protocol not in ("MQTT", "MQIsdp") or offset + 4 > len(packet):
                raise MQTTError("unsupported MQTT protocol")
            level = packet[offset]
            flags_byte = packet[offset + 1]
            if level not in (3, 4):
                client.send(bytes([0x20, 0x02, 0x00, 0x01]))
                raise MQTTError("unsupported MQTT protocol version")
            offset += 4
            client_id, offset = _read_utf8(packet, offset)
            if flags_byte & 0x04:
                _, offset = _read_utf8(packet, offset)
                _, offset = _read_utf8(packet, offset)
            if flags_byte & 0x80:
                _, offset = _read_utf8(packet, offset)
            if flags_byte & 0x40:
                _, offset = _read_utf8(packet, offset)
            client.client_id = client_id
            with self._connected:
                old = self._clients.get(client_id)
                if old and old is not client:
                    try:
                        old.sock.close()
                    except OSError:
                        pass
                self._clients[client_id] = client
                self._connected.notify_all()
            client.subscriptions.add(f"/sdcp/request/{client_id}")
            client.send(bytes([0x20, 0x02, 0x00, 0x00]))
            if self.on_connect:
                self.on_connect(client_id)
        elif packet_type == 3:
            if not client.client_id:
                raise MQTTError("PUBLISH before CONNECT")
            qos = (flags >> 1) & 0x03
            if qos == 3 or qos == 2:
                raise MQTTError("QoS 2 is unsupported")
            topic, offset = _read_utf8(packet, 0)
            if qos:
                if offset + 2 > len(packet):
                    raise MQTTError("truncated PUBLISH packet id")
                packet_id = packet[offset:offset + 2]
                offset += 2
            else:
                packet_id = b""
            self.on_publish(topic, packet[offset:], client.client_id)
            if qos == 1:
                client.send(b"\x40\x02" + packet_id)
        elif packet_type == 8:
            if len(packet) < 3:
                raise MQTTError("truncated SUBSCRIBE")
            packet_id = packet[:2]
            offset = 2
            grants = bytearray()
            while offset < len(packet):
                topic_filter, offset = _read_utf8(packet, offset)
                if offset >= len(packet):
                    raise MQTTError("missing requested QoS")
                requested_qos = packet[offset] & 0x03
                offset += 1
                client.subscriptions.add(topic_filter)
                grants.append(min(requested_qos, 1))
            response = packet_id + grants
            client.send(b"\x90" + encode_remaining_length(len(response)) + response)
        elif packet_type == 10:
            if len(packet) < 2:
                raise MQTTError("truncated UNSUBSCRIBE")
            packet_id = packet[:2]
            offset = 2
            while offset < len(packet):
                topic_filter, offset = _read_utf8(packet, offset)
                client.subscriptions.discard(topic_filter)
            client.send(b"\xB0\x02" + packet_id)
        elif packet_type == 12:
            client.send(b"\xD0\x00")
        elif packet_type == 14:
            raise OSError("client disconnected")
        elif packet_type == 4:
            return
        else:
            raise MQTTError(f"unsupported MQTT packet type {packet_type}")

    def _remove_client(self, client: _Client) -> None:
        removed = False
        with self._connected:
            if client.client_id and self._clients.get(client.client_id) is client:
                del self._clients[client.client_id]
                removed = True
                self._connected.notify_all()
        try:
            client.sock.close()
        except OSError:
            pass
        if removed and self.on_disconnect:
            self.on_disconnect(client.client_id)


def _normalize_ip(value: str) -> str:
    return value.split("%", 1)[0].removeprefix("::ffff:")


def _topic_matches(topic_filter: str, topic: str) -> bool:
    f_parts, t_parts = topic_filter.split("/"), topic.split("/")
    for index, part in enumerate(f_parts):
        if part == "#":
            return index == len(f_parts) - 1
        if index >= len(t_parts) or (part != "+" and part != t_parts[index]):
            return False
    return len(f_parts) == len(t_parts)
