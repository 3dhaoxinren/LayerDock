import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

from marsdesk.sdcp import (
    SDCPError,
    SDCPUnsupportedError,
    SDCPPrinterClient,
    PrinterInfo,
    _FileServer,
    _broadcast_addresses,
    discover_printers,
    parse_discovery,
    is_printer_idle,
)


class SDCPTests(unittest.TestCase):
    def test_start_print_publishes_v1_command_and_requires_acknowledgement(self):
        client = SDCPPrinterClient('192.0.2.2', '192.0.2.1')
        client.info = PrinterInfo('192.0.2.2', 'printer', 'board', 'V1.0.0', {}, {})
        client.broker = MagicMock()
        def acknowledge(topic, payload):
            message = json.loads(payload)
            self.assertEqual(topic, '/sdcp/request/board')
            self.assertEqual(message['Data']['Cmd'], 128)
            self.assertEqual(message['Data']['Data'], {'Filename': '模型.goo', 'Startlayer': 0})
            self.assertEqual(message['Data']['MainboardID'], 'board')
            response = {'Data': {'Cmd': 128, 'RequestID': message['Data']['RequestID'], 'Data': {'Ack': 0}}}
            client._on_publish('/sdcp/response/board', json.dumps(response).encode(), 'board')
        client.broker.publish.side_effect = acknowledge
        client.start_print('模型.goo')
        client.broker.publish.assert_called_once()

    def test_start_print_does_not_treat_empty_response_as_success(self):
        client = SDCPPrinterClient('192.0.2.2', '192.0.2.1')
        for response in ({}, {'Data': {'Data': {}}}, {'Data': {'Data': {'Ack': None}}},
                         {'Data': {'Data': {'Ack': 1}}}, {'Data': []}):
            with self.subTest(response=response):
                client.send_command = MagicMock(return_value=response)
                with self.assertRaises(SDCPError):
                    client.start_print('模型.goo')
                client.send_command.assert_called_once()

    def test_missing_file_list_is_unsupported_instead_of_empty(self):
        client = SDCPPrinterClient('192.168.20.19', '192.168.20.206')
        client.send_command = MagicMock(return_value={'Data': {'Cmd': 258, 'Data': {}}})
        with self.assertRaises(SDCPUnsupportedError):
            client.list_files()

    def test_explicit_empty_file_list_is_valid(self):
        client = SDCPPrinterClient('192.168.20.19', '192.168.20.206')
        client.send_command = MagicMock(return_value={'Data': {'Data': {'FileList': []}}})
        self.assertEqual(client.list_files(), [])

    def test_malformed_file_list_is_a_protocol_error(self):
        client = SDCPPrinterClient('192.168.20.19', '192.168.20.206')
        for response in [{'Data': []}, {'Data': {'Data': []}}, {'Data': {'Data': {'FileList': None}}}]:
            client.send_command = MagicMock(return_value=response)
            with self.subTest(response=response), self.assertRaises(SDCPError) as error:
                client.list_files()
            self.assertNotIsInstance(error.exception, SDCPUnsupportedError)

    def test_broadcast_addresses_cover_each_local_subnet(self):
        self.assertEqual(
            _broadcast_addresses([("192.168.20.197", 24), ("10.4.2.3", 16)]),
            ["10.4.255.255", "192.168.20.255", "255.255.255.255"],
        )

    def test_point_to_point_and_invalid_interfaces_do_not_break_discovery(self):
        self.assertEqual(
            _broadcast_addresses([("192.0.2.1", 31), ("bad-address", 24)]),
            ["255.255.255.255"],
        )

    def test_discovery_broadcasts_to_each_subnet_and_deduplicates_by_ip(self):
        import socket

        response = json.dumps({
            "Id": "printer-id",
            "Data": {
                "MainboardID": "board-id",
                "Attributes": {"MachineName": "Mars 4 Ultra", "ProtocolVersion": "V1.0.0"},
                "Status": {"CurrentStatus": 0},
            },
        }).encode()
        fake_socket = MagicMock()
        fake_socket.recvfrom.return_value = (response, ("192.168.20.19", 3000))
        with (
            patch("marsdesk.sdcp._ipv4_interfaces", return_value=[("192.168.20.2", 24)]),
            patch("marsdesk.sdcp.socket.socket", return_value=fake_socket),
            patch("marsdesk.sdcp.time.monotonic", side_effect=[0.0, 0.25, 0.75, 1.0]),
        ):
            printers = discover_printers(timeout=0.5)
        self.assertEqual([printer.printer_ip for printer in printers], ["192.168.20.19"])
        destinations = [call.args[1][0] for call in fake_socket.sendto.call_args_list]
        self.assertEqual(destinations, ["192.168.20.255", "255.255.255.255"])

    def test_parse_discovery(self):
        info = parse_discovery("192.168.20.19", {
            "Id": "printer-id",
            "Data": {
                "MainboardID": "board-id",
                "Attributes": {"ProtocolVersion": "V1.0.0", "MachineName": "Mars 4 Ultra"},
                "Status": {"CurrentStatus": 0},
            },
        })
        self.assertEqual(info.mainboard_id, "board-id")
        self.assertEqual(info.protocol_version, "V1.0.0")
        self.assertEqual(info.initial_status["CurrentStatus"], 0)

    def test_discovery_without_board_id_is_rejected(self):
        with self.assertRaises(SDCPError):
            parse_discovery("192.168.20.19", {"Id": "printer"})

    def test_discovery_ignores_malformed_nested_payloads(self):
        with self.assertRaises(SDCPError):
            parse_discovery("192.168.20.19", {"Data": ["unexpected"]})

    def test_discovery_rejects_mqtt_topic_metacharacters_in_board_id(self):
        with self.assertRaises(SDCPError):
            parse_discovery("192.168.20.19", {
                "Data": {"MainboardID": "board/other", "Attributes": {}}
            })

    def test_mqtt_timeout_points_to_printer_to_computer_tcp_rule(self):
        info = PrinterInfo("192.168.20.19", "printer", "board", "V1.0.0", {}, {})
        broker = MagicMock()
        broker.wait_connected.return_value = False
        udp = MagicMock()
        client = SDCPPrinterClient("192.168.20.19", "192.168.20.206")

        with (
            patch("marsdesk.sdcp.discover_printer", return_value=info),
            patch("marsdesk.sdcp.MqttBroker", return_value=broker),
            patch("marsdesk.sdcp.socket.socket", return_value=udp),
        ):
            with self.assertRaises(SDCPError) as error:
                client.connect(timeout=3)

        self.assertIn("192.168.20.19", str(error.exception))
        self.assertIn("192.168.20.206:1883/TCP", str(error.exception))
        self.assertIn("临时 HTTP 端口只在上传切片时使用", str(error.exception))
        self.assertTrue(broker.stop.called)

    def test_printer_idle_status_handles_scalar_and_array(self):
        self.assertTrue(is_printer_idle({"CurrentStatus": 0}))
        self.assertTrue(is_printer_idle({"CurrentStatus": [0]}))
        self.assertFalse(is_printer_idle({"CurrentStatus": [2]}))
        self.assertFalse(is_printer_idle({}))

    def test_temporary_download_is_token_limited_and_printer_ip_limited(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "slice.goo"
            path.write_bytes(b"slice-data")
            server = _FileServer("127.0.0.1", "127.0.0.1", path, "secret-token", path.stat().st_size)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                head = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/secret-token.ctb', method='HEAD')
                with urllib.request.urlopen(head, timeout=2) as response:
                    self.assertEqual(int(response.headers['Content-Length']), path.stat().st_size)
                    self.assertEqual(response.read(), b'')
                self.assertFalse(server.download_started.is_set())
                wrong_head = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/other.ctb', method='HEAD')
                with self.assertRaises(urllib.error.HTTPError) as head_error:
                    urllib.request.urlopen(wrong_head, timeout=2)
                self.assertEqual(head_error.exception.code, 404)
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{server.server_port}/secret-token.ctb", timeout=2
                ) as response:
                    self.assertEqual(response.read(), b"slice-data")
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(
                        f"http://127.0.0.1:{server.server_port}/other.ctb", timeout=2
                    )
                self.assertEqual(error.exception.code, 404)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(1)

    def test_status_request_returns_fresh_status_not_cached_idle_state(self):
        client = SDCPPrinterClient("192.0.2.2", "192.0.2.1")
        client.info = PrinterInfo("192.0.2.2", "printer", "board", "V1.0.0", {}, {"CurrentStatus": 0})

        class FakeBroker:
            def is_connected(self, _client_id):
                return True

            def publish(self, topic, payload):
                request = json.loads(payload)
                request_id = request["Data"]["RequestID"]
                client._on_publish(
                    "/sdcp/response/board",
                    json.dumps({"Data": {"Cmd": 0, "RequestID": request_id, "Data": {"Ack": 0}}}).encode(),
                    "board",
                )
                client._on_publish(
                    "/sdcp/status/board",
                    b'{"Data":{"Status":{"CurrentStatus":2}}}',
                    "board",
                )

        client.broker = FakeBroker()
        self.assertEqual(client.request_status()["CurrentStatus"], 2)

    def test_transfer_zero_bytes_is_waiting_not_receiving(self):
        progress = MagicMock()
        client = SDCPPrinterClient('192.0.2.2', '192.0.2.1', on_transfer=progress)
        client._upload_done = threading.Event()
        client._upload_filename, client._upload_size = 'new.goo', 100
        client._track_transfer({'CurrentStatus': 2, 'FileTransferInfo': {'Filename': 'new.goo', 'Status': 0, 'DownloadOffset': 0, 'FileTotalSize': 100}})
        self.assertEqual(progress.call_args.args, (0.0, '等待打印机连接传输端口'))

    def test_old_idle_transfer_result_cannot_fail_a_new_upload(self):
        progress = MagicMock()
        client = SDCPPrinterClient('192.0.2.2', '192.0.2.1', on_transfer=progress)
        client._upload_done = threading.Event()
        client._upload_filename, client._upload_size = 'new.goo', 100
        for old_status in (2,3):
            client._track_transfer({'CurrentStatus':0,'FileTransferInfo':{'Filename':'new.goo','Status':old_status,'DownloadOffset':60,'FileTotalSize':100}})
        self.assertFalse(client._upload_done.is_set())
        self.assertFalse(client._upload_started)
        progress.assert_not_called()
        client._track_transfer({'CurrentStatus':2,'FileTransferInfo':{'Filename':'new.goo','Status':0,'DownloadOffset':0,'FileTotalSize':100}})
        self.assertTrue(client._upload_started)
        self.assertFalse(client._upload_done.is_set())

    def test_missing_http_connection_fails_with_specific_port(self):
        client = SDCPPrinterClient('192.0.2.2', '192.0.2.1')
        client.info = PrinterInfo('192.0.2.2', 'printer', 'board', 'V1.0.0', {}, {})
        client.broker = MagicMock()
        client._upload_done = MagicMock()
        client._upload_done.wait.return_value = False
        server = MagicMock(server_port=1884)
        server.transfer_snapshot.return_value = dict(bytes_sent=0, total_bytes=100, speed_bps=0, started=False, last_activity=0)
        with patch('marsdesk.sdcp.time.monotonic', side_effect=[10, 36]):
            with self.assertRaisesRegex(SDCPError, '192.0.2.1:1884'):
                client._wait_for_upload(server, 1800)

    def test_http_counter_measures_bytes_and_speed(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'test.goo'
            source.write_bytes(b'x' * 1000)
            server = _FileServer('127.0.0.1', '127.0.0.1', source, 'token', 1000)
            try:
                with patch('marsdesk.sdcp.time.monotonic', side_effect=[10, 11, 12, 12.5, 15]):
                    server.begin_download()
                    server.record_bytes(600)
                    metrics = server.transfer_snapshot()
                    paused_frame = server.transfer_snapshot()
                    stalled = server.transfer_snapshot()
                self.assertEqual(metrics['bytes_sent'], 600)
                self.assertEqual(metrics['speed_bps'], 300)
                self.assertEqual(metrics['total_bytes'], 1000)
                self.assertGreater(paused_frame['speed_bps'], 0)
                self.assertEqual(stalled['speed_bps'], 0)
            finally:
                server.server_close()

    def test_upload_streams_and_waits_for_printer_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / '测试.goo'
            payload = b'local simulated slice' * 20000
            source.write_bytes(payload)
            metrics = MagicMock()
            client = SDCPPrinterClient('127.0.0.1', '127.0.0.1', on_transfer_metrics=metrics)
            client.info = PrinterInfo('127.0.0.1', 'printer', 'board', 'V1.0.0', {}, {})
            client.broker = MagicMock()
            downloads = []
            def accept(command, data, **_kwargs):
                self.assertEqual(command, 256)
                url = data['URL'].replace('${ipaddr}', '127.0.0.1')
                with urllib.request.urlopen(urllib.request.Request(url, method='HEAD'),timeout=2) as response:
                    self.assertEqual(int(response.headers['Content-Length']), len(payload))
                with urllib.request.urlopen(url, timeout=2) as response:
                    downloads.append(response.read())
                self.assertFalse(client._upload_done.is_set())
                client._track_transfer({'CurrentStatus': 2, 'FileTransferInfo': {'Filename': source.name, 'Status': 1, 'DownloadOffset': len(payload), 'FileTotalSize': len(payload)}})
                client._track_transfer({'CurrentStatus': 0, 'FileTransferInfo': {'Filename': source.name, 'Status': 2, 'DownloadOffset': len(payload), 'FileTotalSize': len(payload)}})
            client.send_command = MagicMock(side_effect=accept)
            with patch('marsdesk.sdcp.TRANSFER_HTTP_PORT', 0):
                client.upload_file(source, timeout=2)
            self.assertEqual(downloads, [payload])
            self.assertEqual(metrics.call_args.args[0]['bytes_sent'], len(payload))
            self.assertEqual(metrics.call_args.args[0]['speed_bps'], 0)
            self.assertEqual(client.send_command.call_count, 1)


class SDCPReplyAndTransferBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.client = SDCPPrinterClient('127.0.0.1', '127.0.0.1')
        self.client.info = PrinterInfo('127.0.0.1', 'printer', 'board', 'V1.0.0', {}, {})
        self.client.broker = MagicMock()
        self.client.broker.is_connected.return_value = True

    def respond(self, **changes):
        def reply(_topic, payload):
            request = json.loads(payload)['Data']
            response = dict(request, Data={'Ack': 0}, **changes)
            self.client._on_publish('/sdcp/response/board', json.dumps({'Data': response}).encode(), 'board')
        self.client.broker.publish.side_effect = reply

    def test_wrong_command_board_topic_or_client_cannot_complete_request(self):
        for change in ({'Cmd': 0}, {'Cmd': '129'}, {'MainboardID': 'other'}, {'RequestID': 'other'}):
            self.respond(**change)
            with self.subTest(change=change), self.assertRaises(SDCPError):
                self.client.send_command(129, timeout=0.02)
        for topic, peer in (('prefix/sdcp/response/board', 'board'), ('/sdcp/response/board', 'other')):
            def reply(_topic, payload):
                request = json.loads(payload)['Data']
                request['Data'] = {'Ack': 0}
                self.client._on_publish(topic, json.dumps({'Data': request}).encode(), peer)
            self.client.broker.publish.side_effect = reply
            with self.subTest(topic=topic, peer=peer), self.assertRaises(SDCPError):
                self.client.send_command(129, timeout=0.02)

    def test_mutating_commands_require_explicit_non_boolean_success(self):
        for command in (128, 129, 130, 131, 255, 256, 259):
            for body in ({}, {'Ack': None}, {'Ack': False}, {'Ack': 1}):
                def reply(_topic, payload):
                    request = json.loads(payload)['Data']
                    request['Data'] = body
                    self.client._on_publish('/sdcp/response/board', json.dumps({'Data': request}).encode(), 'board')
                self.client.broker.publish.side_effect = reply
                with self.subTest(command=command, body=body), self.assertRaises(SDCPError):
                    self.client.send_command(command, timeout=0.02)

    def test_readonly_empty_list_response_reaches_unsupported_fallback(self):
        def reply(_topic, payload):
            request = json.loads(payload)['Data']
            request['Data'] = {}
            self.client._on_publish('/sdcp/response/board', json.dumps({'Data': request}).encode(), 'board')
        self.client.broker.publish.side_effect = reply
        with self.assertRaises(SDCPUnsupportedError):
            self.client.list_files()

    def test_disconnect_fails_pending_before_late_ack_and_does_not_replay(self):
        def reply(_topic, payload):
            request = json.loads(payload)['Data']
            self.client._on_mqtt_disconnect('board')
            request['Data'] = {'Ack': 0}
            self.client._on_publish('/sdcp/response/board', json.dumps({'Data': request}).encode(), 'board')
        self.client.broker.publish.side_effect = reply
        with self.assertRaisesRegex(SDCPError, '断开'):
            self.client.send_command(130, timeout=0.2)
        self.client.broker.publish.assert_called_once()
        self.assertEqual(self.client._pending, {})

    def test_disconnect_after_ack_wakes_status_wait_even_if_peer_reconnected(self):
        def reply(_topic, payload):
            request = json.loads(payload)['Data']
            request['Data'] = {'Ack': 0}
            self.client._on_publish('/sdcp/response/board', json.dumps({'Data': request}).encode(), 'board')
            self.client._on_mqtt_disconnect('board')
        self.client.broker.publish.side_effect = reply
        before = time.monotonic()
        with self.assertRaisesRegex(SDCPError, '断开'):
            self.client.request_status()
        self.assertLess(time.monotonic() - before, 0.2)

    def test_old_file_wrong_size_and_partial_success_cannot_complete_upload(self):
        self.client._upload_done = threading.Event()
        self.client._upload_filename, self.client._upload_size = 'new.goo', 1000
        self.client._upload_started, self.client._upload_sent = True, 64
        for filename, total, offset in [('old.goo', 1000, 1000), ('new.goo', 500, 500),
                                         ('new.goo', 1000, 64), ('new.goo', 1000, 1001)]:
            self.client._track_transfer({'CurrentStatus': 0, 'FileTransferInfo': {
                'Filename': filename, 'Status': 2, 'DownloadOffset': offset, 'FileTotalSize': total}})
            with self.subTest(filename=filename, total=total, offset=offset):
                self.assertFalse(self.client._upload_done.is_set())
        self.client._track_transfer({'CurrentStatus': 0, 'FileTransferInfo': {
            'Filename': 'new.goo', 'Status': 2, 'DownloadOffset': 1000, 'FileTotalSize': 1000}})
        self.assertTrue(self.client._upload_done.is_set())
        self.assertTrue(self.client._upload_result)

    def test_active_transfer_error_can_fail_before_idle(self):
        self.client._upload_done = threading.Event()
        self.client._upload_filename, self.client._upload_size = 'new.goo', 1000
        self.client._track_transfer({'CurrentStatus': 2, 'FileTransferInfo': {
            'Filename': 'new.goo', 'Status': 3, 'DownloadOffset': 1, 'FileTotalSize': 1000}})
        self.assertTrue(self.client._upload_done.is_set())
        self.assertFalse(self.client._upload_result)


if __name__ == "__main__":
    unittest.main()
