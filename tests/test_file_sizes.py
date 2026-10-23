"""Header-only file metadata and cancellable, latest-list background updates."""
import http.client
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from marsdesk.config import AppSettings
from marsdesk.sdcp import PrinterInfo, SDCPError
from marsdesk.service import DeskService
from test_v3_media import MediaServer, client


class FileSizeHTTPTests(unittest.TestCase):
    def setUp(self):
        self.device = MediaServer()
        self.device.RequestHandlerClass.do_HEAD = self.head
        self.device.status = 200
        self.device.headers = {'Content-Length': '123456'}
        self.client = client()
        self.port = patch('marsdesk.sdcp_v3.V3_PORT', self.device.server_port)
        self.port.start()

    @staticmethod
    def head(handler):
        handler.server.requests.append((handler.path, dict(handler.headers), handler.command))
        handler.send_response(handler.server.status)
        for key, value in handler.server.headers.items():
            handler.send_header(key, value)
        handler.end_headers()

    def tearDown(self):
        self.port.stop()
        self.device.close()

    def test_head_only_encodes_exact_filename_without_reading_body(self):
        with patch.object(http.client.HTTPResponse, 'read', side_effect=AssertionError('no body read')):
            self.assertEqual(self.client.read_file_size('/local/中文%?#.ctb'), 123456)
        self.assertEqual(self.device.requests[0][0], '/media/mmcblk0p3/%E4%B8%AD%E6%96%87%25%3F%23.ctb')
        self.assertEqual(self.device.requests[0][2], 'HEAD')
        self.assertNotIn('Range', self.device.requests[0][1])
        self.device.headers['Content-Length'] = '0'
        self.assertEqual(self.client.read_file_size('/local/empty.goo'), 0)

    def test_invalid_or_missing_size_redirects_and_chunking_are_rejected(self):
        for status, headers in (
            (302, {'Content-Length':'123','Location':'http://other/secret'}),
            (404, {'Content-Length':'123'}), (200, {}),
            (200, {'Content-Length':'-1'}), (200, {'Content-Length':'9007199254740992'}),
            (200, {'Content-Length':'12,12'}),
            (200, {'Content-Length':'123','Transfer-Encoding':'chunked'}),
        ):
            self.device.status, self.device.headers = status, headers
            with self.assertRaises(SDCPError):
                self.client.read_file_size('/local/a.goo')

    def test_unsupported_models_and_paths_never_connect(self):
        self.assertTrue(client('Saturn 4 Ultra 16K').supports_file_size('/local/a.ctb'))
        self.assertFalse(client('Centauri Carbon').supports_file_size('/local/a.goo'))
        for name in ('/usb/a.goo', '/local/../a.goo', '/local/sub/a.ctb',
                     '/local/%2e%2e/a.goo', '//other/a.goo', '/local/a.bin'):
            with self.assertRaises(SDCPError):
                self.client.read_file_size(name)
        self.assertEqual(self.device.requests, [])

    def test_connection_change_after_response_discards_size(self):
        original = http.client.HTTPConnection.getresponse
        def changed(connection):
            response = original(connection)
            self.client._ws = SimpleNamespace(connected=True)
            return response
        with patch.object(http.client.HTTPConnection, 'getresponse', changed):
            with self.assertRaisesRegex(SDCPError, '连接已改变'):
                self.client.read_file_size('/local/a.goo')


class FileSizeServiceTests(unittest.TestCase):
    def setUp(self):
        store = Mock()
        store.load.return_value = AppSettings()
        self.service = DeskService(start_workers=False, settings_store=store, profiles=Mock())
        info = PrinterInfo('192.168.20.21','printer','board','V3.0.0',
                           {'MachineName':'Saturn 4 Ultra 16K'}, {})
        self.client = Mock(info=info, connected=True, printer_ip=info.printer_ip)
        self.client.supports_file_size.return_value = True
        self.client.supports_preview.return_value = True
        self.client.list_files.return_value = [dict(Filename=f'{i}.goo', ProtocolPath=f'/local/{i}.goo', Size=None) for i in range(3)]
        self.client.read_file_size.side_effect = lambda path, **kw: 100 + int(path[-5])
        self.service._client = self.client
        self.service._update(connection='online', ip=info.printer_ip)

    def tearDown(self):
        self.service.close()
        self.wait_done()

    def wait_done(self):
        deadline = time.monotonic() + 3
        while self.service._file_size_thread is not None:
            if time.monotonic() > deadline:
                self.fail('Metadata worker did not exit')
            time.sleep(0.01)

    def test_refresh_populates_all_sizes_without_preview_and_refetches_changed_size(self):
        self.service.refresh_files(); self.wait_done()
        first = self.service.snapshot()
        self.assertEqual([r['size'] for r in first['files']], [100,101,102])
        self.assertEqual(first['file_sizes_state'], 'ready')
        self.client.read_preview_header.assert_not_called()
        self.client.read_file_size.side_effect = lambda *a,**kw: 700
        self.service.refresh_files(); self.wait_done()
        second = self.service.snapshot()
        self.assertEqual([r['size'] for r in second['files']], [700]*3)
        self.assertEqual([r['id'] for r in first['files']], [r['id'] for r in second['files']])
        self.assertEqual(second['files_revision'], first['files_revision']+1)
        self.assertEqual(self.client.read_file_size.call_count, 6)

    def test_refresh_is_nonblocking_and_single_worker_discards_previous_results(self):
        entered, release = threading.Event(), threading.Event()
        def slow(*args, **kw):
            entered.set(); release.wait(2); return 123
        self.client.read_file_size.side_effect = slow
        self.service.refresh_files()
        self.assertTrue(entered.wait(1))
        worker = self.service._file_size_thread
        self.assertEqual(self.service.snapshot()['file_sizes_state'], 'loading')
        self.client.list_files.return_value = [dict(Filename='new.ctb',ProtocolPath='/local/new.ctb',Size=None)]
        self.service.refresh_files()
        self.assertIs(self.service._file_size_thread, worker)
        self.client.read_file_size.side_effect = lambda *a,**kw: 999
        release.set(); self.wait_done()
        snap = self.service.snapshot()
        self.assertEqual([(r['name'],r['size']) for r in snap['files']], [('new.ctb',999)])
        self.assertEqual(self.client.read_file_size.call_count, 2)

    def test_disconnection_rejects_inflight_metadata(self):
        entered, release = threading.Event(), threading.Event()
        def slow(*args, **kw):
            entered.set(); release.wait(2); return 123
        self.client.read_file_size.side_effect = slow
        self.service.refresh_files(); self.assertTrue(entered.wait(1))
        self.service.disconnect(); release.set(); self.wait_done()
        snap = self.service.snapshot()
        self.assertEqual(snap['files'], [])
        self.assertEqual(snap['file_sizes_state'], 'idle')
        self.assertEqual(self.client.read_file_size.call_count, 1)

    def test_partial_failures_do_not_hide_list_or_erase_other_sizes(self):
        self.client.read_file_size.side_effect = [12, SDCPError('missing'), 0]
        self.service.refresh_files(); self.wait_done()
        snap = self.service.snapshot()
        self.assertEqual(snap['files_state'], 'ready')
        self.assertEqual(snap['file_sizes_state'], 'partial')
        self.assertEqual([r['size'] for r in snap['files']], [12,None,0])
        self.assertFalse(any(r['size_pending'] for r in snap['files']))

    def test_repeated_failures_stop_and_known_or_unsupported_files_are_skipped(self):
        self.client.list_files.return_value *= 10
        self.client.read_file_size.side_effect = SDCPError('timeout')
        self.service.refresh_files(); self.wait_done()
        self.assertEqual(self.client.read_file_size.call_count, 3)
        self.client.read_file_size.reset_mock()
        self.client.list_files.return_value = [dict(Filename='known.goo',ProtocolPath='/local/known.goo',Size=12)]
        self.service.refresh_files(); self.wait_done()
        self.assertEqual(self.service.snapshot()['files'][0]['size'], 12)
        self.client.read_file_size.assert_not_called()
        self.client.supports_file_size.return_value = False
        self.client.list_files.return_value = [dict(Filename='usb.goo',ProtocolPath='/usb/usb.goo',Size=None)]
        self.service.refresh_files(); self.wait_done()
        self.client.read_file_size.assert_not_called()


if __name__ == '__main__':
    unittest.main()
