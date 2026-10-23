"""Protocol selection and UI service contracts, with no physical printer I/O."""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from marsdesk.config import AppSettings
from marsdesk.sdcp import (PrinterInfo, SDCPError, SDCPUnsupportedError, _FileServer,
                          create_printer_client, parse_discovery, supported_file_extensions, is_printer_idle)
from marsdesk.service import DeskService
from marsdesk.watcher import GooFolderWatcher
from marsdesk.webapp import DesktopBridge


class ProtocolIntegrationTests(unittest.TestCase):
    def info(self, version='V3.0.0', **attributes):
        return PrinterInfo('192.0.2.2', 'device', 'board', version,
                           dict(MachineName='ELEGOO Saturn 4 Ultra', **attributes), {})

    def test_flat_discovery_uses_sender_ip_and_selects_v3(self):
        info = parse_discovery('192.0.2.2', {'Id': 'device', 'Data': {
            'MainboardID': 'board', 'MainboardIP': '8.8.8.8', 'ProtocolVersion': 'V3.0.0',
            'MachineName': 'ELEGOO Saturn 4 Ultra', 'SupportFileType': ['CTB', 'GOO']}})
        self.assertEqual(info.printer_ip, '192.0.2.2')
        self.assertEqual(info.protocol_version, 'V3.0.0')
        self.assertEqual(supported_file_extensions(info), ('.ctb', '.goo'))
        with patch('marsdesk.sdcp.discover_printer', return_value=info), \
                patch('marsdesk.sdcp_v3.SDCPV3PrinterClient') as factory:
            client = create_printer_client('192.0.2.2', '192.0.2.1')
            self.assertIs(client, factory.return_value)
            self.assertEqual(factory.call_args.kwargs['info'], info)

    def test_v1_and_unknown_protocols_never_use_v3(self):
        for version in ('V1.0.0', '1.2.0'):
            with patch('marsdesk.sdcp.discover_printer', return_value=self.info(version)), \
                    patch('marsdesk.sdcp.SDCPPrinterClient') as factory:
                self.assertIs(create_printer_client('192.0.2.2', '192.0.2.1'), factory.return_value)
        for version in ('', 'V2.0.0', 'V4.0.0', 'V31.0.0'):
            with patch('marsdesk.sdcp.discover_printer', return_value=self.info(version)), \
                    self.assertRaises(SDCPUnsupportedError):
                create_printer_client('192.0.2.2', '192.0.2.1')

    def test_smb_requires_explicit_epax_model_and_discovery_credentials(self):
        info = self.info('CHITU-UDP', SAMBA_NAME='user', SAMBA_PASSWORD='test-secret')
        with patch('marsdesk.sdcp.discover_printer', return_value=info), \
                patch('marsdesk.legacy_chitu.LegacyChituPrinterClient') as udp, \
                patch('marsdesk.epax_smb.EpaxSmbPrinterClient') as smb:
            create_printer_client('192.0.2.2', '192.0.2.1')
            udp.assert_called_once()
            smb.assert_not_called()
            create_printer_client('192.0.2.2', '192.0.2.1', model_hint='EPAX X10 8K/8kW')
            self.assertEqual(smb.call_args.kwargs['info'].protocol_version, 'EPAX-SMB')
        with patch('marsdesk.sdcp.discover_printer', return_value=self.info('CHITU-UDP')), \
                self.assertRaises(SDCPError):
            create_printer_client('192.0.2.2', '192.0.2.1', model_hint='EPAX X10 8K/8kW')

    def test_file_types_exclude_firmware_and_unadvertised_formats(self):
        self.assertEqual(supported_file_extensions(self.info(SupportFileType=['CTB', '.goo', 'bin', 'gcode', '../ctb', None])),
                         ('.ctb', '.goo'))
        self.assertEqual(supported_file_extensions(self.info(SupportFileType=[])), ())
        self.assertEqual(supported_file_extensions(self.info()), ('.ctb',))
        self.assertFalse(is_printer_idle({'CurrentStatus': [0, 1]}))

    def service(self):
        store = Mock()
        store.load.return_value = AppSettings()
        service = DeskService(start_workers=False, settings_store=store, profiles=Mock())
        client = Mock(printer_ip='192.0.2.2', connected=True)
        client.info = self.info(SupportFileType=['CTB'], Capabilities=['FILE_TRANSFER', 'PRINT_CONTROL'])
        client.request_status.return_value = {'CurrentStatus': [0]}
        service._client = client
        service._update(connection='online', file_types=['.ctb'])
        return service, client

    def test_v3_duplicate_basenames_keep_directory_identity_and_confirm_full_path(self):
        service, client = self.service()
        client.list_files.return_value = [dict(Filename='same.ctb', ProtocolPath=path, ProtocolFile=True,
            Size=None, ReadOnly=False, CanManage=False) for path in ('/local/same.ctb', '/usb/same.ctb')]
        self.assertTrue(service.refresh_files())
        rows = service.snapshot()['files']
        self.assertNotEqual(rows[0]['id'], rows[1]['id'])
        self.assertTrue(all(row['can_print'] and not row['can_preview'] for row in rows))
        bridge = DesktopBridge(service)
        bridge._window = Mock()
        bridge._window.create_confirmation_dialog.return_value = True
        self.assertTrue(bridge.dispatch('control', dict(action='start', id=rows[1]['id'], confirmed=True))['ok'])
        client.start_print.assert_called_once_with('/usb/same.ctb')
        self.assertIn('/usb/same.ctb', bridge._window.create_confirmation_dialog.call_args.args[1])
        self.assertTrue(bridge.dispatch('delete', dict(id=rows[0]['id'], confirmed=True))['ok'])
        client.delete_file.assert_called_once_with('/local/same.ctb')

    def test_queue_and_watcher_follow_current_device_types(self):
        service, _ = self.service()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ('a.ctb', 'b.goo', 'firmware.bin', 'temp.ctb.part'):
                (root / name).write_bytes(b'payload')
            watcher = GooFolderWatcher(root, Mock(), extensions=service.file_extensions)
            self.assertEqual([p.name for p in watcher._iter_candidates()], ['a.ctb'])
            self.assertTrue(service.enqueue(root / 'a.ctb'))
            with self.assertRaises(ValueError):
                service.enqueue(root / 'b.goo')
            service._update(file_types=['.goo'])
            self.assertEqual([p.name for p in watcher._iter_candidates()], ['b.goo'])

    def test_v3_connect_fetches_attributes_before_enabling_formats(self):
        service, client = self.service()
        client.info = self.info()
        client.connect.return_value = client.info
        def report_attributes():
            client.info = self.info(SupportFileType=['GOO'], Capabilities=['FILE_TRANSFER', 'PRINT_CONTROL'])
            return client.info.attributes
        client.request_attributes.side_effect = report_attributes
        client.list_files.return_value = []
        with patch('marsdesk.service.create_printer_client', return_value=client), \
                patch('marsdesk.service.local_ip_for', return_value='192.0.2.1'):
            self.assertTrue(service.connect('192.0.2.2'))
        client.request_attributes.assert_called_once()
        self.assertEqual(service.snapshot()['file_types'], ['.goo'])

    def test_legacy_does_not_leak_credentials_or_enable_automatic_upload(self):
        service, _ = self.service()
        from marsdesk.legacy_chitu import LegacyChituPrinterClient, parse_legacy_discovery
        info = parse_legacy_discovery('192.0.2.2', b'ok ID:board BUFSIZE:1280 NAME:Old Printer SAMBA_NAME:user SAMBA_PASSWORD:test-secret')
        client = LegacyChituPrinterClient('192.0.2.2', '192.0.2.1', info=info)
        client._connected = True
        # No sockets or devices: exercise the service's upload-only branch.
        client._socket = Mock()
        client.upload_file = Mock()
        client.request_status = Mock(side_effect=SDCPUnsupportedError('status unavailable'))
        service._client = client
        service._settings.printer_ip = client.printer_ip
        service._update(upload_only=True, file_types=['.ctb'], auto_send=False)
        with patch('marsdesk.service.discover_printers', return_value=[info]):
            self.assertNotIn('test-secret', json.dumps(service.discover()))
        self.assertNotIn('test-secret', json.dumps(service.snapshot()))
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'test.ctb'
            source.write_bytes(b'slice')
            with self.assertRaises(ValueError):
                service.configure_monitor(temp, True, True, False)
            self.assertTrue(service.enqueue(source))
            with patch.object(service._stop, 'wait', side_effect=[False, True]):
                service._upload_loop()
            client.upload_file.assert_called_once_with(source.resolve())
            client.request_status.assert_not_called()
            self.assertEqual(service.snapshot()['queue'][0]['state'], 'done')
            self.assertEqual(service.snapshot()['files_state'], 'unsupported')


class PullRangeTests(unittest.TestCase):
    def test_ranges_head_authorization_and_retry_progress(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / 'test.goo'
            source.write_bytes(b'0123456789')
            server = _FileServer('127.0.0.1', '127.0.0.1', source, 'token', 10)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = f'http://127.0.0.1:{server.server_port}/token.ctb'
            def get(rng, method='GET'):
                return urllib.request.urlopen(urllib.request.Request(url, method=method, headers={'Range': rng}), timeout=2)
            def delivered(expected):
                # HTTP body receipt may precede the sender thread's metrics update.
                deadline = time.monotonic() + 2
                while server.transfer_snapshot()['bytes_sent'] < expected and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(server.transfer_snapshot()['bytes_sent'], expected)
            try:
                with get('bytes=3-', 'HEAD') as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers['Content-Length'], '10')
                    self.assertEqual(response.read(), b'')
                self.assertFalse(server.download_started.is_set())
                with get('bytes=3-6') as response:
                    self.assertEqual(response.status, 206)
                    self.assertEqual(response.headers['Content-Range'], 'bytes 3-6/10')
                    self.assertEqual(response.read(), b'3456')
                with get('bytes=3-6') as response:
                    self.assertEqual(response.read(), b'3456')
                delivered(4)
                with get('bytes=-3') as response:
                    self.assertEqual(response.read(), b'789')
                delivered(7)
                with get('bytes=0-2') as response:
                    self.assertEqual(response.read(), b'012')
                delivered(10)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    get('bytes=10-')
                self.assertEqual(error.exception.code, 416)
                self.assertEqual(error.exception.headers['Content-Range'], 'bytes */10')
                with self.assertRaises(urllib.error.HTTPError) as error:
                    get('bytes=0-1,3-4')
                self.assertEqual(error.exception.code, 400)
                server.allowed_ip = '192.0.2.2'
                with self.assertRaises(urllib.error.HTTPError) as error:
                    get('bytes=0-1')
                self.assertEqual(error.exception.code, 403)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(2)
