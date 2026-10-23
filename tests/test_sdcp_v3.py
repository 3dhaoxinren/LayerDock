"""A loopback HTTP/WebSocket device exercises the actual transport on one port."""
import base64
import hashlib
import http.server
import io
import json
import socket
import struct
import tempfile
import threading
import time
import unittest
import websocket
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

from marsdesk.sdcp import PrinterInfo, SDCPError
from marsdesk.sdcp_v3 import CHUNK_SIZE, MAX_MESSAGE, SDCPV3PrinterClient, _BoundedFrames


def wait_until(predicate, timeout=4):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class Device(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.commands = []
        self.uploads = []
        self.connections = []
        self.on_command = None
        self.on_upload = None
        self.connected_count = 0
        self.redirect_websocket = False
        self.get_requests = 0
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        for connection in self.connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.shutdown()
        self.server_close()
        self.thread.join(2)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def frame(self, message, *, opcode=1):
        data = json.dumps(message, ensure_ascii=False).encode() if isinstance(message, dict) else message
        length = len(data)
        head = bytes([0x80 | opcode])
        head += bytes([length]) if length < 126 else b"\x7e" + struct.pack("!H", length) if length < 65536 else b"\x7f" + struct.pack("!Q", length)
        self.connection.sendall(head + data)

    def ack(self, request, **body):
        data = request["Data"]
        self.frame({"Topic": "sdcp/response/board", "Data": {
            "RequestID": data["RequestID"], "MainboardID": "board", "Cmd": data["Cmd"],
            "Data": {"Ack": 0, **body}}})

    def event(self, key, value):
        self.frame({"Topic": "sdcp/" + key.lower() + "/board", "MainboardID": "board", key: value})

    def do_GET(self):
        self.close_connection = True
        self.server.get_requests += 1
        if self.server.redirect_websocket:
            self.send_response(302)
            self.send_header("Location", f"ws://127.0.0.1:{self.server.server_port}/redirected")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path != "/websocket":
            self.send_error(404)
            return
        key = self.headers["Sec-WebSocket-Key"]
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.server.connections.append(self.connection)
        self.server.connected_count += 1
        try:
            while True:
                header = self.rfile.read(2)
                if len(header) != 2:
                    return
                opcode, length = header[0] & 15, header[1] & 127
                if length == 126:
                    length = struct.unpack("!H", self.rfile.read(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", self.rfile.read(8))[0]
                if length > MAX_MESSAGE:
                    return
                mask = self.rfile.read(4) if header[1] & 128 else b""
                payload = self.rfile.read(length)
                if mask:
                    payload = bytes(v ^ mask[i % 4] for i, v in enumerate(payload))
                if opcode == 8:
                    return
                if opcode != 1 or not payload:
                    continue
                request = json.loads(payload)
                self.server.commands.append(request)
                if self.server.on_command:
                    self.server.on_command(self, request)
                else:
                    self.ack(request)
        except (OSError, ValueError, struct.error):
            return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        content = self.rfile.read(length)
        mime = BytesParser(policy=policy.default).parsebytes(
            ("Content-Type: " + self.headers["Content-Type"] + "\r\nMIME-Version: 1.0\r\n\r\n").encode() + content)
        parts = list(mime.iter_parts())
        fields = [(part.get_param("name", header="Content-Disposition"),
                   part.get_payload(decode=True), part.get_filename()) for part in parts]
        self.server.uploads.append({"path": self.path, "fields": fields})
        status, response = (200, {"code": "000000", "success": True})
        if self.server.on_upload:
            status, response = self.server.on_upload(self, fields)
        body = json.dumps(response).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass


class V3NetworkTests(unittest.TestCase):
    def setUp(self):
        self.device = Device()
        self.port = patch("marsdesk.sdcp_v3.V3_PORT", self.device.server_port)
        self.port.start()
        self.temp = tempfile.TemporaryDirectory()
        self.events, self.metrics = [], []
        info = PrinterInfo("127.0.0.1", "printer", "board", "V3.0.0", {"SupportFileType": ["CTB", "GOO"]}, {})
        self.client = SDCPV3PrinterClient("127.0.0.1", "127.0.0.1", info=info,
                        on_connection=self.events.append, on_transfer_metrics=self.metrics.append)
        self.client.connect()

    def tearDown(self):
        self.client.disconnect()
        self.device.close()
        self.port.stop()
        self.temp.cleanup()

    def file(self, size=CHUNK_SIZE + 17, name="模型.ctb"):
        path = Path(self.temp.name) / name
        content = (bytes(range(256)) * (size // 256 + 1))[:size]
        path.write_bytes(content)
        return path, content

    def test_chunked_upload_fields_digest_offsets_and_no_print(self):
        path, content = self.file(CHUNK_SIZE * 2 + 17)
        self.client.upload_file(path)
        self.assertEqual(len(self.device.uploads), 3)
        ids, received = set(), bytearray()
        for index, upload in enumerate(self.device.uploads):
            self.assertEqual(upload["path"], "/uploadFile/upload")
            fields = upload["fields"]
            self.assertEqual([f[0] for f in fields], ["TotalSize", "Uuid", "Offset", "Check", "S-File-MD5", "File"])
            data = {key: value for key, value, _ in fields}
            self.assertEqual(data["TotalSize"], str(len(content)).encode())
            self.assertEqual(data["Offset"], str(index * CHUNK_SIZE).encode())
            self.assertEqual(data["Check"], b"0")
            self.assertEqual(data["S-File-MD5"].decode(), hashlib.md5(content).hexdigest())
            self.assertEqual(fields[-1][2], "模型.ctb")
            ids.add(data["Uuid"])
            received.extend(data["File"])
        self.assertEqual(len(ids), 1)
        self.assertEqual(received, content)
        self.assertEqual(self.device.commands, [])
        self.assertEqual(self.metrics[-1]["bytes_sent"], len(content))
        self.assertEqual(self.metrics[-1]["speed_bps"], 0)

    def test_http_200_business_failure_stops_without_retry(self):
        self.device.on_upload = lambda *_: (200, {"code": "111111", "success": True})
        path, _ = self.file()
        with self.assertRaises(SDCPError):
            self.client.upload_file(path)
        self.assertEqual(len(self.device.uploads), 1)
        self.assertFalse(self.device.commands)

    def test_numeric_success_code_is_rejected_and_redirect_not_followed(self):
        path, _ = self.file(20)
        for status, body in ((200, {"code": 0}), (302, {"code": "000000"})):
            self.device.on_upload = lambda *_, s=status, b=body: (s, b)
            with self.subTest(status=status), self.assertRaises(SDCPError):
                self.client.upload_file(path)
        self.assertEqual(len(self.device.uploads), 2)

    def test_cancel_waits_current_chunk_then_sends_exact_termination(self):
        def cancel(_handler, _fields):
            self.client.cancel_upload()
            return 200, {"code": "000000"}
        self.device.on_upload = cancel
        path, _ = self.file()
        with self.assertRaisesRegex(SDCPError, "取消"):
            self.client.upload_file(path)
        self.assertEqual(len(self.device.uploads), 1)
        request = self.device.commands[0]["Data"]
        self.assertEqual(request["Cmd"], 255)
        fields = {k: v for k, v, _ in self.device.uploads[0]["fields"]}
        self.assertEqual(request["Data"], {"FileName": path.name, "Uuid": fields["Uuid"].decode()})

    def test_status_and_attributes_are_top_level_and_fresh(self):
        def response(handler, request):
            command = request["Data"]["Cmd"]
            handler.event("Status" if command == 0 else "Attributes",
                          {"CurrentStatus": [0], "PrintInfo": {"Filename": "fresh.ctb"}} if command == 0
                          else {"SupportFileType": ["GOO"], "Name": "Fresh"})
            handler.ack(request)
        self.device.on_command = response
        self.assertEqual(self.client.request_status()["PrintInfo"]["Filename"], "fresh.ctb")
        self.assertEqual(self.client.request_attributes()["Name"], "Fresh")
        snapshot = self.client.latest_status
        snapshot["PrintInfo"]["Filename"] = "changed"
        self.assertEqual(self.client.latest_status["PrintInfo"]["Filename"], "fresh.ctb")
        path, _ = self.file(10)
        with self.assertRaises(SDCPError):
            self.client.upload_file(path)

    def test_ack_requires_all_correlation_fields_and_explicit_success(self):
        def response(handler, request):
            for field, value in (("MainboardID", "wrong"), ("Cmd", 130), ("RequestID", "wrong")):
                data = dict(request["Data"])
                data["Data"] = {"Ack": 0}
                data[field] = value
                handler.frame({"Topic": "sdcp/response/board", "Data": data})
        self.device.on_command = response
        with self.assertRaisesRegex(SDCPError, "超时"):
            self.client.send_command(129, timeout=0.15)
        self.assertEqual(len(self.device.commands), 1)
        self.assertEqual(self.client._pending, {})

    def test_missing_negative_and_boolean_ack_fail(self):
        for body in ({}, {"Ack": None}, {"Ack": 1}, {"Ack": False}):
            def response(handler, request):
                data = dict(request["Data"])
                data["Data"] = body
                handler.frame({"Topic": "sdcp/response/board", "Data": data})
            self.device.on_command = response
            with self.subTest(body=body), self.assertRaises(SDCPError):
                self.client.send_command(128, timeout=0.5)

    def test_root_recursive_listing_preserves_paths_and_unknown_size(self):
        listing = {"/": [{"name": "/usb/", "type": 0}],
                   "/usb/": [{"name": "/usb/目录", "type": 0}, {"name": "/usb/模型.ctb", "type": 1, "usedSize": 999}],
                   "/usb/目录": [{"name": "/usb/目录/模型.ctb", "type": 1, "size": 21}, {"name": "/", "type": 0}]}
        self.device.on_command = lambda h, r: h.ack(r, FileList=listing[r["Data"]["Data"]["Url"]])
        files = self.client.list_files()
        self.assertEqual([f["ProtocolPath"] for f in files], ["/usb/模型.ctb", "/usb/目录/模型.ctb"])
        self.assertIsNone(files[0]["Size"])
        self.assertEqual(files[1]["Size"], 21)
        self.assertTrue(all(f["Filename"] == "模型.ctb" and f["ProtocolFile"] and not f["CanManage"] for f in files))
        self.assertEqual(len(self.device.commands), 3)

    def test_file_operations_send_full_paths_and_reject_delete_partial_failure(self):
        path = "/usb/目录/模型.ctb"
        self.client.start_print(path)
        self.assertEqual(self.device.commands[-1]["Data"]["Data"], {"Filename": path, "StartLayer": 0})
        self.device.on_command = lambda h, r: h.ack(r, ErrData=[path])
        with self.assertRaisesRegex(SDCPError, "删除失败"):
            self.client.delete_file(path)
        self.assertEqual(self.device.commands[-1]["Data"]["Data"], {"FileList": [path], "FolderList": []})

    def test_unsafe_paths_rejected_before_command_or_recursive_followup(self):
        for path in ("/usb/../secret.ctb", "/usb/%2e%2e/secret.ctb", "x\r\n.ctb", "\\usb\\x.ctb", "http://evil/x"):
            with self.subTest(path=path), self.assertRaises(SDCPError):
                self.client.start_print(path)
        self.assertFalse(self.device.commands)
        self.device.on_command = lambda h, r: h.ack(r, FileList=[{"name": "/../", "type": 0}])
        with self.assertRaises(SDCPError):
            self.client.list_files()
        self.assertEqual(len(self.device.commands), 1)

    def test_disconnect_fails_pending_and_reconnect_does_not_replay(self):
        self.device.on_command = lambda h, r: h.connection.shutdown(socket.SHUT_RDWR)
        before = time.monotonic()
        with self.assertRaisesRegex(SDCPError, "断开"):
            self.client.send_command(128, timeout=5)
        self.assertLess(time.monotonic() - before, 2)
        self.assertTrue(wait_until(lambda: self.device.connected_count >= 2))
        self.assertEqual(len(self.device.commands), 1)
        self.assertIn(False, self.events)
        self.assertTrue(self.client.connected)

    def test_oversized_frame_header_disconnects_without_waiting_for_body(self):
        def oversized(handler, request):
            handler.connection.sendall(b"\x81\x7f" + struct.pack("!Q", MAX_MESSAGE + 1))
        self.device.on_command = oversized
        before = time.monotonic()
        with self.assertRaisesRegex(SDCPError, "断开"):
            self.client.send_command(0, timeout=4)
        self.assertLess(time.monotonic() - before, 2)

    def test_control_frame_size_and_fragmentation_rejected_before_body(self):
        for opcode in (8, 9, 10):
            for length in (126, MAX_MESSAGE + 1):
                header = bytes([0x80 | opcode, 0x7f]) + struct.pack('!Q', length)
                source = io.BytesIO(header + b'x' * length)
                with self.subTest(opcode=opcode, length=length):
                    with self.assertRaises(websocket.WebSocketProtocolException):
                        _BoundedFrames(source.read, False).recv_frame()
                    self.assertEqual(source.tell(), len(header))
            source = io.BytesIO(bytes([opcode, 1]) + b'x')
            with self.subTest(opcode=opcode, fragmented=True):
                with self.assertRaises(websocket.WebSocketProtocolException):
                    _BoundedFrames(source.read, False).recv_frame()
                self.assertEqual(source.tell(), 2)
        source = io.BytesIO(b'\x89\x7d' + b'x' * 125)
        self.assertEqual(len(_BoundedFrames(source.read, False).recv_frame().data), 125)

    def test_fragmented_message_total_is_bounded(self):
        def fragmented(handler, request):
            half = b"a" * (MAX_MESSAGE // 2)
            handler.connection.sendall(b"\x01\x7f" + struct.pack("!Q", len(half)) + half)
            handler.connection.sendall(b"\x00\x7f" + struct.pack("!Q", len(half)) + half)
            handler.connection.sendall(b"\x80\x01")  # no body needed to detect total overflow
        self.device.on_command = fragmented
        with self.assertRaisesRegex(SDCPError, "断开"):
            self.client.send_command(0, timeout=4)

    def test_bad_json_and_wrong_board_status_cannot_corrupt_state(self):
        def response(handler, request):
            handler.frame(b"not JSON")
            handler.frame({"Topic": "sdcp/status/board", "MainboardID": "other", "Status": {"CurrentStatus": [1]}})
            handler.frame({"Topic": "sdcp/status/board", "MainboardID": "board", "Status": []})
            handler.ack(request)
        self.device.on_command = response
        self.client.send_command(0)
        self.assertEqual(self.client.latest_status, {})

    def test_deep_status_cannot_kill_receiver_or_poison_cached_state(self):
        nested = {}
        for _ in range(650):
            nested = {'nested': nested}
        self.device.on_command = lambda handler, request: handler.event('Status', nested)
        with self.assertRaisesRegex(SDCPError, '断开'):
            self.client.send_command(0, timeout=0.3)
        self.assertTrue(self.client._thread.is_alive())
        self.assertEqual(self.client.latest_status, {})

    def test_declared_extension_and_file_mutation(self):
        path, _ = self.file(13, "slice.goo")
        self.client.upload_file(path)
        path, _ = self.file()
        def mutate(_handler, _fields):
            with path.open("ab") as target:
                target.write(b"changed")
            return 200, {"code": "000000"}
        self.device.on_upload = mutate
        with self.assertRaisesRegex(SDCPError, "变化"):
            self.client.upload_file(path)
        self.assertEqual(len(self.device.uploads), 2)

    def test_upload_deadline_is_bounded_and_does_not_retry(self):
        def stall(_handler, _fields):
            time.sleep(0.5)
            return 200, {"code": "000000"}
        self.device.on_upload = stall
        path, _ = self.file(20)
        before = time.monotonic()
        with self.assertRaises(SDCPError):
            self.client.upload_file(path, timeout=0.15)
        self.assertLess(time.monotonic() - before, 0.8)
        self.assertEqual(len(self.device.uploads), 1)

    def test_directory_bound_stops_unbounded_device_tree(self):
        def listing(handler, request):
            url = request["Data"]["Data"]["Url"]
            handler.ack(request, FileList=[{"name": url + "next/", "type": 0}])
        self.device.on_command = listing
        with patch("marsdesk.sdcp_v3.MAX_DEPTH", 2), self.assertRaisesRegex(SDCPError, "目录"):
            self.client.list_files()
        self.assertEqual(len(self.device.commands), 3)

    def test_protocol_error_during_upload_prevents_success(self):
        def error(_handler, _fields):
            self.client._on_message(json.dumps({"Topic": "sdcp/error/board", "Data": {
                "MainboardID": "board", "Data": {"ErrorCode": 2}}}))
            return 200, {"code": "000000"}
        self.device.on_upload = error
        path, _ = self.file()
        with self.assertRaisesRegex(SDCPError, "格式错误"):
            self.client.upload_file(path)
        self.assertEqual(len(self.device.uploads), 1)

    def test_websocket_redirect_is_rejected_without_following(self):
        self.client.disconnect()
        self.device.redirect_websocket = True
        before = self.device.get_requests
        with self.assertRaises(SDCPError):
            self.client.connect(timeout=1)
        self.assertFalse(self.client.connected)
        self.assertEqual(self.device.get_requests - before, 1)


if __name__ == "__main__":
    unittest.main()
