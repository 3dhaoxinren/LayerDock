import socket
import threading
import unittest

from marsdesk.mqtt import MqttBroker, encode_publish, encode_remaining_length, extract_packets


class MqttPacketTests(unittest.TestCase):
    def test_remaining_length_boundaries(self):
        self.assertEqual(encode_remaining_length(0), b"\x00")
        self.assertEqual(encode_remaining_length(127), b"\x7f")
        self.assertEqual(encode_remaining_length(128), b"\x80\x01")

    def test_parser_preserves_partial_packet(self):
        packet = encode_publish("/sdcp/status/board", b"{}")
        first, tail = extract_packets(packet[:4])
        self.assertEqual(first, [])
        self.assertEqual(tail, packet[:4])
        second, tail = extract_packets(tail + packet[4:])
        self.assertEqual(tail, b"")
        self.assertEqual(second[0][:2], (3, 0))
        self.assertTrue(second[0][2].endswith(b"{}"))
        self.assertEqual(int.from_bytes(second[0][2][:2], "big"), len("/sdcp/status/board"))


class MqttBrokerTests(unittest.TestCase):
    @staticmethod
    def _connect_packet(client_id: str) -> bytes:
        def field(value: str) -> bytes:
            body = value.encode()
            return len(body).to_bytes(2, "big") + body

        body = field("MQTT") + bytes([4, 2]) + b"\x00\x1e" + field(client_id)
        return b"\x10" + encode_remaining_length(len(body)) + body

    def test_connect_and_publish_routes_only_to_allowed_peer(self):
        received = []
        ready = threading.Event()
        broker = MqttBroker(
            "127.0.0.1",
            0,
            {"127.0.0.1"},
            on_publish=lambda topic, payload, client: (received.append((topic, payload, client)), ready.set()),
        )
        broker.start()
        peer = socket.create_connection(broker.address)
        peer.settimeout(1.0)
        try:
            peer.sendall(self._connect_packet("board"))
            self.assertEqual(peer.recv(4), b"\x20\x02\x00\x00")
            broker.publish("/sdcp/request/board", b'{"Data":{"Cmd":0}}')
            self.assertEqual(extract_packets(peer.recv(256))[0][0][0], 3)
            peer.sendall(encode_publish("/sdcp/status/board", b'{"Data":{"Status":{}}}', qos=1))
            self.assertTrue(ready.wait(1.0))
            self.assertEqual(received, [("/sdcp/status/board", b'{"Data":{"Status":{}}}', "board")])
            self.assertEqual(peer.recv(4), b"\x40\x02\x00\x01")
        finally:
            peer.close()
            broker.stop()


if __name__ == "__main__":
    unittest.main()
