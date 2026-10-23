"""V3 previews use bounded HTTP reads; camera ownership follows one socket."""
import http.server
import socket
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from marsdesk.sdcp import PrinterInfo, SDCPError, SDCPUnsupportedError
from marsdesk.sdcp_v3 import GOO_PREVIEW_BYTES, SDCPV3PrinterClient


class MediaHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append((self.path, dict(self.headers)))
        self.send_response(self.server.status)
        for key, value in self.server.headers.items():
            self.send_header(key, value)
        self.end_headers()
        try:
            if self.server.slow:
                for _ in range(20):
                    self.wfile.write(b'x')
                    self.wfile.flush()
                    time.sleep(0.03)
            else:
                self.wfile.write(self.server.body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class MediaServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(('127.0.0.1', 0), MediaHandler)
        self.requests = []
        self.status = 206
        self.headers = {'Content-Range': f'bytes 0-{GOO_PREVIEW_BYTES - 1}/900000',
                        'Content-Length': str(GOO_PREVIEW_BYTES)}
        data = bytearray(GOO_PREVIEW_BYTES)
        data[4:12] = b'\x07\x00\x00\x00DLP\x00'
        data[27106:27108] = b'\r\n'
        data[-2:] = b'\r\n'
        self.body = bytes(data)
        self.slow = False
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.shutdown()
        self.server_close()
        self.thread.join(2)


def client(model='Mars 5 Ultra'):
    info = PrinterInfo('127.0.0.1', 'printer', 'board', 'V3.0.0', {
        'MachineName': model, 'BrandName': 'ELEGOO', 'CameraStatus': 1,
        'Capabilities': ['VIDEO_STREAM'], 'MaximumVideoStreamAllowed': 2,
        'NumberOfVideoStreamConnected': 0}, {})
    result = SDCPV3PrinterClient('127.0.0.1', '127.0.0.1', info=info)
    result._ws = SimpleNamespace(connected=True)
    return result


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.device = MediaServer()
        self.patch = patch('marsdesk.sdcp_v3.V3_PORT', self.device.server_port)
        self.patch.start()
        self.client = client()

    def tearDown(self):
        self.patch.stop()
        self.device.close()

    def test_reads_only_thumbnail_range_and_encodes_the_exact_name(self):
        data, size = self.client.read_preview_header('/local/中文%?#.goo')
        self.assertEqual(len(data), GOO_PREVIEW_BYTES)
        self.assertEqual(size, 900000)
        self.assertEqual(self.device.requests[0][0], '/media/mmcblk0p3/%E4%B8%AD%E6%96%87%25%3F%23.goo')
        self.assertEqual(self.device.requests[0][1]['Range'], 'bytes=0-195309')

    def test_proxy_environment_does_not_route_device_traffic(self):
        with patch.dict('os.environ', {'http_proxy': 'http://127.0.0.1:1', 'HTTP_PROXY': 'http://127.0.0.1:1'}):
            self.assertEqual(len(self.client.read_preview_header('/local/a.goo')[0]), GOO_PREVIEW_BYTES)

    def test_only_verified_models_and_local_goo_files_are_supported(self):
        self.assertTrue(client('Saturn 4 Ultra 16K').supports_preview('/local/a.goo'))
        self.assertFalse(client('Centauri Carbon').supports_preview('/local/a.goo'))
        for name in ('/local/a.ctb', '/usb/a.goo', 'a.goo'):
            with self.assertRaises(SDCPUnsupportedError):
                self.client.read_preview_header(name)
        self.assertEqual(self.device.requests, [])

    def test_rejects_traversal_and_external_urls_before_connecting(self):
        for name in ('/local/../x.goo', '/local/%2e%2e/x.goo', '//evil/a.goo',
                     'http://evil/local/a.goo', '/local/abc\r\nx.goo'):
            with self.assertRaises(SDCPError):
                self.client.read_preview_header(name)
        self.assertEqual(self.device.requests, [])

    def test_redirect_is_not_followed(self):
        self.device.status = 302
        self.device.headers = {'Location': 'http://127.0.0.1:1/private', 'Content-Length': '0'}
        self.device.body = b''
        with self.assertRaises(SDCPUnsupportedError):
            self.client.read_preview_header('/local/a.goo')
        self.assertEqual(len(self.device.requests), 1)

    def test_range_ignored_is_rejected_without_reading_the_whole_file(self):
        self.device.status = 200
        with self.assertRaises(SDCPUnsupportedError):
            self.client.read_preview_header('/local/a.goo')

    def test_rejects_inconsistent_range_length_and_wrong_magic(self):
        for headers, body in (
            ({'Content-Range': 'bytes 1-195310/900000'}, self.device.body),
            ({'Content-Length': str(GOO_PREVIEW_BYTES + 1)}, self.device.body),
            ({}, b'x' * GOO_PREVIEW_BYTES),
        ):
            self.device.headers = {'Content-Range': 'bytes 0-195309/900000',
                                   'Content-Length': str(GOO_PREVIEW_BYTES), **headers}
            self.device.body = body
            with self.assertRaises(SDCPError):
                self.client.read_preview_header('/local/a.goo')

    def test_slow_drip_response_has_total_wall_time_limit(self):
        self.device.slow = True
        started = time.monotonic()
        with self.assertRaises(SDCPError):
            self.client.read_preview_header('/local/a.goo', timeout=0.12)
        self.assertLess(time.monotonic() - started, 1.5)

    def test_response_after_socket_replacement_is_rejected(self):
        original_read = http.client.HTTPResponse.read
        def read_and_reconnect(response, *args):
            result = original_read(response, *args)
            self.client._ws = SimpleNamespace(connected=True)
            return result
        with patch('http.client.HTTPResponse.read', read_and_reconnect):
            with self.assertRaisesRegex(SDCPError, '连接已改变'):
                self.client.read_preview_header('/local/a.goo')


class CameraTests(unittest.TestCase):
    def setUp(self):
        self.client = client()
        self.calls = []
        self.url = 'rtsp://127.0.0.1:554/video'
        def send(command, data=None, timeout=6, *, _expected_ws=None):
            self.assertIs(_expected_ws, self.client._ws)
            self.calls.append((command, data))
            return {'Data': {'Data': {'Ack': 0, 'VideoUrl': self.url}}}
        self.client.send_command = send

    def test_reservation_and_release_are_idempotent(self):
        self.assertEqual(self.client.start_camera(), self.url)
        self.assertEqual(self.client.start_camera(), self.url)
        self.client.stop_camera()
        self.client.stop_camera()
        self.assertEqual(self.calls, [(386, {'Enable': 1}), (386, {'Enable': 0})])

    def test_invalid_destination_is_released_without_exposing_url(self):
        for url in ('rtsp://192.168.0.1:554/video', 'http://127.0.0.1/video',
                    'rtsp://127.0.0.1:555/video', 'rtsp://user:pass@127.0.0.1/video',
                    'rtsp://127.0.0.1:554/video\n', 'rtsp://127.0.0.1:554/video#part'):
            self.calls.clear()
            self.url = url
            with self.assertRaisesRegex(SDCPError, '不属于当前设备'):
                self.client.start_camera()
            self.assertEqual(self.calls, [(386, {'Enable': 1}), (386, {'Enable': 0})])

    def test_reconnect_does_not_stop_a_different_socket_session(self):
        self.client.start_camera()
        self.client._ws = SimpleNamespace(connected=True)
        self.client.stop_camera()
        self.assertEqual(self.calls, [(386, {'Enable': 1})])

    def test_command_transport_rejects_changed_socket_before_sending(self):
        previous = self.client._ws
        self.client._ws = SimpleNamespace(connected=True)
        with self.assertRaisesRegex(SDCPError, '命令未发送'):
            SDCPV3PrinterClient.send_command(self.client, 386, {'Enable': 0}, _expected_ws=previous)

    def test_camera_missing_or_capacity_full_never_sends_a_command(self):
        for changes in ({'CameraStatus': 0}, {'NumberOfVideoStreamConnected': 2},
                        {'Capabilities': []}):
            self.client.info.attributes.update(changes)
            with self.assertRaises(SDCPError):
                self.client.start_camera()
            self.client.info.attributes.update(CameraStatus=1, NumberOfVideoStreamConnected=0,
                                               Capabilities=['VIDEO_STREAM'])
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
