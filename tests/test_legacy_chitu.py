"""Real loopback UDP tests using reconstructed, explicitly synthetic fixtures."""
import functools
import operator
import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from marsdesk.legacy_chitu import LegacyChituPrinterClient, parse_legacy_discovery
from marsdesk.sdcp import SDCPError, SDCPUnsupportedError


class UdpDevice:
    def __init__(self):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.settimeout(0.1)
        self.port = self.socket.getsockname()[1]
        self.packets, self.peers = [], []
        self.reply = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        while not self.stop.is_set():
            try:
                packet, peer = self.socket.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            self.packets.append(packet)
            self.peers.append(peer)
            response = self.reply(packet, peer) if self.reply else b"ok U:'utf-8'" if packet == b"M4001" else b"ok"
            if response is not None:
                try:
                    self.socket.sendto(response, peer)
                except OSError:
                    return

    def close(self):
        self.stop.set()
        self.socket.close()
        self.thread.join(1)


class LegacyDiscoveryTests(unittest.TestCase):
    def test_synthetic_key_value_fixture_preserves_identity_name_and_secret(self):
        # Reconstructed from the frontend parser, not a captured device response.
        packet = b"ok ID:board-123 IP:192.0.2.9 NAME:Test Printer BUFSIZE:1280 SAMBA_NAME:test SAMBA_PASSWORD:secret"
        info = parse_legacy_discovery("192.0.2.8", packet)
        self.assertIsNotNone(info)
        self.assertEqual(info.printer_ip, "192.0.2.8")
        self.assertEqual(info.mainboard_id, "board-123")
        self.assertEqual(info.protocol_version, "CHITU-UDP")
        self.assertEqual(info.attributes["Name"], "Test Printer")
        self.assertEqual(info.attributes["SAMBA_PASSWORD"], "secret")
        self.assertEqual(info.attributes["Capabilities"], ["FILE_TRANSFER"])
        self.assertNotIn("SupportFileType", info.attributes)
        self.assertEqual(info.initial_status, {})

    def test_unknown_missing_duplicate_malformed_and_oversized_discovery_rejected(self):
        packets = [b"garbage", b"ok", b"okay ID:x BUFSIZE:1280", b"ok ID:x", b"ok BUFSIZE:1280",
                   b"ok ID:x BUFSIZE:99999", b"ok ID:x BUFSIZE:-1", b"ok ID:x BUFSIZE:1.5",
                   b"ok ID:x ID:y BUFSIZE:1280", b"ok ID:../../bad BUFSIZE:1280",
                   b"ok ID:x\x00 BUFSIZE:1280", b"ok ID:x BUFSIZE:1280 NAME:" + b"a" * 9000]
        for packet in packets:
            with self.subTest(packet=packet[:80]):
                self.assertIsNone(parse_legacy_discovery("127.0.0.1", packet))


class LegacyUdpTests(unittest.TestCase):
    def setUp(self):
        self.device = UdpDevice()
        self.port_patch = patch("marsdesk.legacy_chitu.LEGACY_PORT", self.device.port)
        self.port_patch.start()
        self.temp = tempfile.TemporaryDirectory()
        self.connections, self.metrics, self.progress = [], [], []
        info = parse_legacy_discovery("127.0.0.1", b"ok ID:board BUFSIZE:1280 NAME:Test Printer")
        self.client = LegacyChituPrinterClient("127.0.0.1", "127.0.0.2", info=info,
                    on_connection=self.connections.append, on_transfer_metrics=self.metrics.append,
                    on_transfer=lambda fraction, message: self.progress.append((fraction, message)))
        self.client.connect()

    def tearDown(self):
        self.client.disconnect()
        self.device.close()
        self.port_patch.stop()
        self.temp.cleanup()

    def file(self, size=3007, name="模型.ctb"):
        path = Path(self.temp.name) / name
        data = (bytes(range(256)) * (size // 256 + 1))[:size]
        path.write_bytes(data)
        return path, data

    def frames(self):
        return [packet for packet in self.device.packets if packet not in (b"M4001", b"M29") and not packet.startswith(b"M28 ")]

    def test_upload_wire_sequence_offsets_checksum_and_no_print(self):
        path, content = self.file()
        self.client.upload_file(path)
        self.assertEqual(self.device.packets[:3], [b"M4001", b"M4001", "M28 模型.ctb".encode()])
        self.assertEqual(self.device.packets[-1], b"M29")
        self.assertTrue(all(peer == ("127.0.0.2", self.device.port) for peer in self.device.peers))
        data = bytearray()
        for index, frame in enumerate(self.frames()):
            self.assertEqual(frame[-1], 0x83)
            self.assertEqual(struct.unpack("<I", frame[-6:-2])[0], index * 1280)
            self.assertEqual(frame[-2], functools.reduce(operator.xor, frame[:-2], 0))
            data.extend(frame[:-6])
        self.assertEqual(data, content)
        self.assertEqual(self.metrics[-1]["bytes_sent"], len(content))
        self.assertEqual(self.metrics[-1]["speed_bps"], 0)
        self.assertEqual(self.progress[-1][0], 1)
        self.assertEqual(self.client.latest_status, {})

    def test_explicit_resend_rewinds_exactly_and_is_only_retry(self):
        seen = set()
        def reply(packet, _peer):
            if packet[-1:] == b"\x83":
                offset = struct.unpack("<I", packet[-6:-2])[0]
                if offset == 1280 and offset not in seen:
                    seen.add(offset)
                    return b"resend 0"
            return b"ok"
        self.device.reply = reply
        path, _ = self.file()
        self.client.upload_file(path)
        self.assertEqual([struct.unpack("<I", frame[-6:-2])[0] for frame in self.frames()], [0, 1280, 0, 1280, 2560])
        self.assertEqual(self.frames()[0], self.frames()[2])

    def test_error_and_garbage_fail_without_finalize_or_retry(self):
        for response in (b"Error disk full", b"garbage", b"okay", b"resend -1", b"resend 1.5", b"resend 1280"):
            with self.subTest(response=response):
                self.device.reply = lambda packet, _peer, result=response: result if packet[-1:] == b"\x83" else b"ok"
                before = len(self.frames())
                path, _ = self.file()
                with self.assertRaises(SDCPError):
                    self.client.upload_file(path)
                self.assertEqual(len(self.frames()) - before, 1)
                self.assertNotEqual(self.device.packets[-1], b"M29")
                self.assertFalse(self.client.connected)
                self.device.reply = None
                self.client.connect()

    def test_resend_limit_terminates_loop(self):
        self.device.reply = lambda packet, _peer: b"resend 0" if packet[-1:] == b"\x83" else b"ok"
        path, _ = self.file()
        with patch("marsdesk.legacy_chitu.MAX_RESENDS_PER_OFFSET", 2), self.assertRaisesRegex(SDCPError, "重传次数"):
            self.client.upload_file(path)
        self.assertEqual(len(self.frames()), 3)
        self.assertNotIn(b"M29", self.device.packets)

    def test_timeout_never_replays_unacknowledged_packet(self):
        self.device.reply = lambda packet, _peer: None if packet[-1:] == b"\x83" else b"ok"
        path, _ = self.file()
        before = time.monotonic()
        with self.assertRaisesRegex(SDCPError, "超时"):
            self.client.upload_file(path, timeout=0.15)
        self.assertLess(time.monotonic() - before, 0.8)
        self.assertEqual(len(self.frames()), 1)
        self.assertFalse(self.client.connected)

    def test_m28_failure_and_m29_missing_ack_cannot_report_success(self):
        path, _ = self.file(17)
        self.device.reply = lambda packet, _peer: b"Error" if packet.startswith(b"M28 ") else b"ok"
        with self.assertRaises(SDCPError):
            self.client.upload_file(path)
        self.assertFalse(self.frames())
        self.device.reply = None
        self.client.connect()
        self.device.reply = lambda packet, _peer: b"nonsense" if packet == b"M29" else b"ok"
        with self.assertRaises(SDCPError):
            self.client.upload_file(path)
        self.assertFalse(any(fraction == 1 for fraction, _ in self.progress))

    def test_utf8_declaration_preserves_filename_bytes(self):
        self.device.reply = lambda packet, _peer: b'ok U:"UTF-8"' if packet == b"M4001" else b"ok"
        path, _ = self.file(17)
        self.client.upload_file(path)
        self.assertIn("M28 模型.ctb".encode("utf-8"), self.device.packets)

    def test_unknown_encoding_prevents_file_creation(self):
        self.device.reply = lambda packet, _peer: b"ok U:base64" if packet == b"M4001" else b"ok"
        path, _ = self.file()
        with self.assertRaises(SDCPUnsupportedError):
            self.client.upload_file(path)
        self.assertFalse(any(packet.startswith(b"M28 ") for packet in self.device.packets))

    def test_remote_controls_and_status_are_explicitly_unsupported(self):
        before = len(self.device.packets)
        for action in (self.client.request_status, self.client.list_files, self.client.pause_print,
                       self.client.stop_print, self.client.continue_print,
                       lambda: self.client.start_print("slice.ctb"), lambda: self.client.delete_file("slice.ctb")):
            with self.assertRaises(SDCPUnsupportedError):
                action()
        self.assertEqual(len(self.device.packets), before)
        self.assertTrue(self.client.upload_only)
        self.assertFalse(self.client.supports_status)
        self.assertFalse(self.client.supports_file_list)

    def test_file_mutation_and_cancel_never_finalize_partial_upload(self):
        path, _ = self.file()
        def mutate(packet, _peer):
            if packet[-1:] == b"\x83":
                with path.open("ab") as target:
                    target.write(b"changed")
            return b"ok"
        self.device.reply = mutate
        with self.assertRaisesRegex(SDCPError, "变化"):
            self.client.upload_file(path)
        self.assertNotIn(b"M29", self.device.packets)
        self.device.reply = None
        self.client.connect()
        def cancel(packet, _peer):
            if packet[-1:] == b"\x83":
                self.client.cancel_upload()
            return b"ok"
        self.device.reply = cancel
        with self.assertRaisesRegex(SDCPError, "取消"):
            self.client.upload_file(path)
        self.assertNotIn(b"M29", self.device.packets)

    def test_wrong_source_port_cannot_acknowledge(self):
        rogue = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rogue.bind(("127.0.0.1", 0))
        def reply(packet, peer):
            if packet[-1:] == b"\x83":
                rogue.sendto(b"ok", peer)
                return None
            return b"ok"
        self.device.reply = reply
        path, _ = self.file()
        try:
            with self.assertRaisesRegex(SDCPError, "超时"):
                self.client.upload_file(path, timeout=0.15)
        finally:
            rogue.close()
        self.assertEqual(len(self.frames()), 1)
        self.assertNotIn(b"M29", self.device.packets)

    def test_discovered_buffer_size_and_default_zero(self):
        path, content = self.file(27)
        self.client.info.attributes["BUFSIZE"] = "10"
        self.client.upload_file(path)
        self.assertEqual([len(frame) - 6 for frame in self.frames()], [10, 10, 7])
        self.client.info.attributes["BUFSIZE"] = "0"
        self.client.upload_file(path)
        self.assertEqual(self.frames()[-1][:-6], content)

    def test_connect_requires_ok_handshake(self):
        self.client.disconnect()
        self.device.reply = lambda *_: b"Error busy"
        with self.assertRaises(SDCPError):
            self.client.connect()
        self.assertFalse(self.client.connected)
        self.assertEqual(self.client.latest_status, {})


if __name__ == "__main__":
    unittest.main()
