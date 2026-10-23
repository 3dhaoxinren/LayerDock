"""One bounded RTSP decoder process; frames never enter ordinary app snapshots."""
from __future__ import annotations

import base64
import io
import ipaddress
import multiprocessing
import queue
import re
import select
import socket
import threading
import time
from urllib.parse import urlsplit


MAX_FRAME_BYTES = 1024 * 1024
MAX_FRAME_SIDE = 640
MAX_FPS = 4
IO_TIMEOUT = 5.0


def validate_camera_url(printer_ip: str, url: str) -> str:
    """Accept only the known camera endpoint on the selected LAN printer."""
    try:
        address = ipaddress.IPv4Address(printer_ip)
        parsed = urlsplit(url)
        if (not address.is_private or address.is_loopback or address.is_link_local
                or address.is_unspecified or address.is_multicast
                or parsed.scheme != 'rtsp' or parsed.hostname != str(address)
                or parsed.port not in (None, 554) or parsed.username is not None
                or parsed.password is not None or parsed.path != '/video'
                or parsed.query or parsed.fragment or any(c.isspace() for c in url)):
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise ValueError('摄像头地址必须是当前打印机的 RTSP /video 地址') from None
    return f'rtsp://{address}:554/video'


class _RTSPFilter:
    """Frame TCP interleaved RTP/RTCP and reject redirects before native decoding."""
    def __init__(self, printer_ip: str, server: bool, local_authority: str):
        self.printer_ip = printer_ip
        self.server = server
        self.local_authority = local_authority.encode('ascii')
        self.remote_authority = f'{printer_ip}:554'.encode('ascii')
        self.buffer = bytearray()

    def _same_device(self, value: str) -> None:
        parsed = urlsplit(value)
        if parsed.scheme or parsed.netloc:
            if (parsed.scheme != 'rtsp' or parsed.hostname != self.printer_ip
                    or parsed.port not in (None, 554) or parsed.username is not None
                    or parsed.password is not None):
                raise ValueError('camera_redirect')

    def feed(self, data: bytes) -> list[bytes]:
        self.buffer.extend(data)
        output = []
        while self.buffer:
            if self.buffer[0] == 36:  # $ + channel + uint16 size + RTP/RTCP packet
                if len(self.buffer) < 4:
                    break
                length = 4 + int.from_bytes(self.buffer[2:4], 'big')
                if len(self.buffer) < length:
                    break
                output.append(bytes(self.buffer[:length]))
                del self.buffer[:length]
                continue
            end = self.buffer.find(b'\r\n\r\n')
            if end < 0:
                if len(self.buffer) > 65536:
                    raise ValueError('camera_headers')
                break
            if end > 65536:
                raise ValueError('camera_headers')
            header = bytes(self.buffer[:end])
            lines = header.decode('latin1').split('\r\n')
            headers = {}
            for line in lines[1:]:
                key, separator, value = line.partition(':')
                if separator:
                    key = key.lower().strip()
                    if key == 'content-length' and key in headers:
                        raise ValueError('camera_headers')
                    headers[key] = value.strip()
            size = int(headers.get('content-length', '0'))
            if not 0 <= size <= MAX_FRAME_BYTES:
                raise ValueError('camera_body')
            length = end + 4 + size
            if len(self.buffer) < length:
                break
            body = bytes(self.buffer[end + 4:length])
            if self.server:
                first = lines[0].split(' ', 2)
                if len(first) < 2 or first[0] != 'RTSP/1.0':
                    raise ValueError('camera_response')
                if 300 <= int(first[1]) < 400:
                    raise ValueError('camera_redirect')
                for key in ('location', 'content-base', 'content-location'):
                    if key in headers:
                        self._same_device(headers[key])
                if 'application/sdp' in headers.get('content-type', '').lower():
                    for line in body.decode('utf-8', errors='replace').splitlines():
                        if line.startswith('a=control:'):
                            self._same_device(line[len('a=control:'):].strip())
            else:
                # The camera sees its real authority even though PyAV uses loopback.
                header = header.replace(b'rtsp://' + self.local_authority,
                                        b'rtsp://' + self.remote_authority)
            output.append(header + b'\r\n\r\n' + body)
            del self.buffer[:length]
        return output


class _CameraRelay:
    """Single local consumer and fixed remote endpoint; never a LAN listener."""
    def __init__(self, printer_ip: str):
        self.printer_ip = printer_ip
        self.error = False
        self.stop = threading.Event()
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(1)
        self.listener.settimeout(0.2)
        self.authority = f'127.0.0.1:{self.listener.getsockname()[1]}'
        self.sockets = []
        self.udp = []
        self.session = None
        self.setup_cseq = None
        self.teardown_sent = False
        self.remote = None
        self.thread = threading.Thread(target=self._run, name='camera-relay', daemon=True)
        self.thread.start()

    def _udp_pair(self):
        """Bind an even RTP port and its RTCP neighbour on the printer interface."""
        for _ in range(32):
            first = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            second = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                first.bind((self.remote.getsockname()[0], 0))
                port = first.getsockname()[1]
                if port % 2 or port >= 65535:
                    continue
                second.bind((self.remote.getsockname()[0], port + 1))
                self.udp = [first, second]
                return port
            except OSError:
                pass
            finally:
                if not self.udp:
                    first.close(); second.close()
        raise OSError('camera_udp_ports')

    def _client_packet(self, packet):
        if packet[:1] == b'$':
            channel = packet[1]
            if channel < len(self.udp):
                self.udp[channel].send(packet[4:])
            return b''
        if packet.startswith(b'SETUP '):
            if self.udp:
                raise ValueError('camera_multiple_tracks')
            cseq = re.search(rb'(?im)^CSeq:\s*(\d+)\s*$', packet)
            if not cseq or not re.search(rb'(?im)^Transport:.*interleaved=0-1\s*$', packet):
                raise ValueError('camera_transport')
            self.setup_cseq = cseq.group(1)
            port = self._udp_pair()
            packet = re.sub(rb'(?im)^Transport:[^\r\n]+',
                f'Transport: RTP/AVP/UDP;unicast;client_port={port}-{port + 1}'.encode(), packet)
        elif packet.startswith(b'TEARDOWN '):
            self.teardown_sent = True
        return packet

    def _server_packet(self, packet):
        if packet[:1] == b'$':
            return packet
        header = packet.split(b'\r\n\r\n', 1)[0]
        session = re.search(rb'(?im)^Session:\s*([A-Za-z0-9._~-]{1,128})(?:;[^\r\n]*)?\r?$', header)
        if session:
            self.session = session.group(1)
        cseq = re.search(rb'(?im)^CSeq:\s*(\d+)\s*$', header)
        if cseq and cseq.group(1) == self.setup_cseq and packet.startswith(b'RTSP/1.0 200 '):
            transport = re.search(rb'(?im)^Transport:([^\r\n]+)', header)
            ports = re.search(rb'(?:^|;)\s*server_port=(\d+)-(\d+)(?:;|$)', transport.group(1)) if transport else None
            if not ports or not self.session or len(self.udp) != 2:
                raise ValueError('camera_udp_transport')
            for index, connection in enumerate(self.udp):
                port = int(ports.group(index + 1))
                if not 1024 <= port <= 65535:
                    raise ValueError('camera_udp_endpoint')
                # Connected UDP accepts packets only from this printer/port.
                # An outbound packet also establishes the normal firewall flow.
                connection.connect((self.printer_ip, port))
                connection.send(b'' if index == 0 else b'\x80\xc9\x00\x01\x00\x00\x00\x00')
            packet = re.sub(rb'(?im)^Transport:[^\r\n]+',
                            b'Transport: RTP/AVP/TCP;unicast;interleaved=0-1', packet)
            self.setup_cseq = None
        return packet

    def _run(self) -> None:
        try:
            started = time.monotonic()
            while not self.stop.is_set():
                try:
                    local, _ = self.listener.accept()
                    break
                except socket.timeout:
                    if time.monotonic() - started > IO_TIMEOUT:
                        return
            else:
                return
            self.sockets.append(local)
            remote = socket.create_connection((self.printer_ip, 554), timeout=IO_TIMEOUT)
            self.remote = remote
            self.sockets.append(remote)
            local.settimeout(IO_TIMEOUT)
            remote.settimeout(IO_TIMEOUT)
            filters = {local: _RTSPFilter(self.printer_ip, False, self.authority),
                       remote: _RTSPFilter(self.printer_ip, True, self.authority)}
            while not self.stop.is_set():
                media = self.udp if self.session and self.setup_cseq is None else []
                ready, _, _ = select.select(self.sockets + media, [], [], 0.2)
                for source in ready:
                    if source in media:
                        data = source.recv(65535)
                        if data:
                            channel = media.index(source)
                            local.sendall(b'$' + bytes([channel]) + len(data).to_bytes(2, 'big') + data)
                        continue
                    data = source.recv(65536)
                    if not data:
                        return
                    target = remote if source is local else local
                    for chunk in filters[source].feed(data):
                        packet = self._client_packet(chunk) if source is local else self._server_packet(chunk)
                        if packet:
                            target.sendall(packet)
        except (OSError, ValueError, IndexError):
            self.error = not self.stop.is_set()
        finally:
            # Some firmware retains a SETUP session after TCP disconnect. Release
            # our exact session even when decoding fails before PLAY/TEARDOWN.
            if self.session and not self.teardown_sent and self.remote:
                try:
                    self.remote.settimeout(0.3)
                    self.remote.sendall(b'TEARDOWN rtsp://' + self.printer_ip.encode() +
                        b':554/video RTSP/1.0\r\nCSeq: 9999\r\nSession: ' + self.session + b'\r\n\r\n')
                except OSError:
                    pass
            for connection in self.sockets + self.udp:
                try:
                    connection.close()
                except OSError:
                    pass

    def close(self) -> None:
        self.stop.set()
        self.listener.close()
        if self.sockets:
            try:
                self.sockets[0].shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.thread.join(0.6)


def _offer_latest(output, message) -> None:
    """At most one queued image; a slow WebView must never accumulate frames."""
    for _ in range(3):
        try:
            output.put_nowait(message)
            return
        except queue.Full:
            try:
                output.get_nowait()
            except queue.Empty:
                # multiprocessing.Queue's feeder may still be publishing the item.
                time.sleep(0.005)


def _camera_worker(printer_ip: str, url: str, output, stop, local_authority=None) -> None:
    relay = None
    try:
        if stop.is_set():
            return
        import av
        from PIL import Image
        av.logging.set_level(av.logging.PANIC)  # Native errors may contain URLs.
        validate_camera_url(printer_ip, url)
        if stop.is_set():
            return
        if local_authority is None:
            relay = _CameraRelay(printer_ip)
            local_authority = relay.authority
        options = {'rtsp_transport': 'tcp', 'allowed_media_types': 'video',
                   'protocol_whitelist': 'rtsp,tcp', 'analyzeduration': '1000000',
                   'probesize': '262144', 'rw_timeout': '5000000'}
        local_url = f'rtsp://{local_authority}/video'
        with av.open(local_url, mode='r', format='rtsp', options=options,
                     timeout=(IO_TIMEOUT, IO_TIMEOUT)) as container:
            if not container.streams.video:
                raise ValueError('no_video')
            video = container.streams.video[0]
            video.codec_context.thread_count = 2
            video.codec_context.thread_type = 'SLICE'
            if video.width > 4096 or video.height > 4096:
                raise ValueError('camera_resolution')
            next_frame = 0.0
            for frame in container.decode(video):
                if stop.is_set():
                    return
                now = time.monotonic()
                if now < next_frame:
                    continue
                next_frame = now + 1.0 / MAX_FPS
                if frame.width > 4096 or frame.height > 4096:
                    raise ValueError('camera_resolution')
                picture = frame.to_image()
                picture.thumbnail((MAX_FRAME_SIDE, MAX_FRAME_SIDE), Image.Resampling.BILINEAR)
                encoded = io.BytesIO()
                picture.save(encoded, format='JPEG', quality=75)
                jpeg = encoded.getvalue()
                if len(jpeg) > MAX_FRAME_BYTES:
                    raise ValueError('camera_frame')
                _offer_latest(output, dict(state='streaming', frame=jpeg,
                                          width=picture.width, height=picture.height))
        if not stop.is_set():
            _offer_latest(output, dict(state='error', error='摄像头视频流已结束，请重新打开'))
    except ImportError:
        _offer_latest(output, dict(state='error', error='摄像头解码组件不可用'))
    except Exception:
        if not stop.is_set():
            _offer_latest(output, dict(state='error', error='无法读取摄像头视频，请检查设备连接后重试'))
    finally:
        if relay:
            relay.close()
        # A full pipe must not keep the decoder alive after the app stops polling.
        output.cancel_join_thread()


class CameraStream:
    """Bounded native decoder; the parent owns RTSP teardown even after a crash."""
    def __init__(self, printer_ip: str, url: str):
        self.printer_ip = printer_ip
        self.url = validate_camera_url(printer_ip, url)
        self._lock = threading.RLock()
        self._context = multiprocessing.get_context('spawn')
        self._queue = None
        self._stop = None
        self._process = None
        self._relay = None
        self._closed = False
        self._state = 'stopped'
        self._error = ''
        self._frame = None
        self._width = self._height = self._revision = 0

    def start(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError('摄像头预览已关闭')
            if self._process is not None:
                return
            self._queue = self._context.Queue(maxsize=1)
            self._stop = self._context.Event()
            self._relay = _CameraRelay(self.printer_ip)
            self._process = self._context.Process(target=_camera_worker,
                args=(self.printer_ip, self.url, self._queue, self._stop, self._relay.authority),
                name='MarsDeskCamera', daemon=True)
            self._state = 'connecting'
            self._revision += 1
            try:
                self._process.start()
            except Exception:
                self._relay.close()
                self._relay = None
                self._queue.close()
                self._queue = self._process = None
                self._state, self._error = 'error', '无法启动摄像头解码进程'
                self._revision += 1

    def snapshot(self, after_revision=None) -> dict:
        with self._lock:
            if not self._closed and self._queue is not None:
                # Bound work even if a test/custom producer ignores queue capacity.
                for _ in range(4):
                    try:
                        message = self._queue.get_nowait()
                    except (queue.Empty, OSError, ValueError, EOFError):
                        break
                    state = message.get('state')
                    if state == 'streaming':
                        frame = message.get('frame')
                        width, height = message.get('width', 0), message.get('height', 0)
                        if (not isinstance(frame, bytes) or len(frame) > MAX_FRAME_BYTES
                                or not 0 < width <= MAX_FRAME_SIDE
                                or not 0 < height <= MAX_FRAME_SIDE):
                            continue
                        self._frame = 'data:image/jpeg;base64,' + base64.b64encode(frame).decode('ascii')
                        self._width, self._height = width, height
                        self._state, self._error = 'streaming', ''
                    elif state == 'error':
                        self._state = 'error'
                        # Worker messages use only fixed user-facing strings.
                        self._error = message.get('error', '摄像头视频已中断')
                        self._frame = None
                    else:
                        continue
                    self._revision += 1
                if (self._process is not None and not self._process.is_alive()
                        and self._state in ('connecting', 'streaming')):
                    self._state, self._error, self._frame = 'error', '摄像头视频已中断，请重新打开', None
                    self._revision += 1
            result = dict(state=self._state, error=self._error, width=self._width,
                          height=self._height, revision=self._revision)
            if after_revision != self._revision and self._frame is not None:
                result['frame'] = self._frame
            return result

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._state, self._error, self._frame = 'stopped', '', None
            self._width = self._height = 0
            self._revision += 1
            process, output, relay = self._process, self._queue, self._relay
            self._process = self._queue = None
            self._relay = None
            if self._stop is not None:
                self._stop.set()
        if relay:
            relay.close()
        if process is not None:
            process.join(0.65)
            if process.is_alive():
                process.terminate()
                process.join(0.5)
            if process.is_alive():
                process.kill()
                process.join(0.5)
            if not process.is_alive():
                process.close()
        if output is not None:
            output.cancel_join_thread()
            output.close()
