"""Startup discovery lists printers without opening control connections."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from marsdesk.config import AppSettings
from marsdesk.sdcp import PrinterInfo, SDCPError
from marsdesk.service import DeskService
from marsdesk.webapp import build_html, main, _run_window


def printer(ip, model, board='board'):
    return PrinterInfo(ip, board, board, 'V3.0.0',
                       dict(MachineName=model, SupportFileType=['GOO'], SAMBA_PASSWORD='private-value'), {})


class StartupDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.store.load.return_value = AppSettings(printers=[dict(ip='192.168.20.19',model='Mars 4 Ultra')])
        self.service = DeskService(start_workers=False, settings_store=self.store, profiles=Mock())
        self.resin = printer('192.168.20.21', 'Saturn 4 Ultra 16K')
        self.fdm = printer('192.168.20.165', 'Centauri Carbon', 'fdm')

    def tearDown(self):
        self.service.close()

    def test_startup_runs_once_filters_fdm_and_does_not_connect_or_save(self):
        def discover():
            self.assertEqual(self.service.snapshot()['discovery_state'], 'scanning')
            return [self.resin, self.fdm]
        with patch('marsdesk.service.discover_printers', side_effect=discover) as scan, \
             patch('marsdesk.service.create_printer_client') as connect:
            self.service.startup_discovery()
            self.service.startup_discovery()
        scan.assert_called_once()
        connect.assert_not_called()
        self.store.save.assert_not_called()
        snap = self.service.snapshot()
        self.assertEqual(snap['discovery_state'], 'ready')
        self.assertEqual(snap['filtered_devices'], 1)
        self.assertEqual([r['ip'] for r in snap['discovered_printers']], ['192.168.20.21'])
        self.assertEqual([r['ip'] for r in snap['printers']], ['192.168.20.19'])
        self.assertNotIn('private-value', json.dumps(snap))
        self.assertEqual(snap['connection'], 'offline')
        self.assertEqual(snap['monitor_rules'], [])

    def test_failed_startup_keeps_manual_retry_available(self):
        with patch('marsdesk.service.discover_printers', side_effect=SDCPError('network unavailable')):
            self.service.startup_discovery()
        self.assertEqual(self.service.snapshot()['discovery_state'], 'error')
        self.assertIn('network unavailable', self.service.snapshot()['discovery_error'])
        with patch('marsdesk.service.discover_printers', return_value=[self.resin]):
            self.service.discover()
        self.assertEqual(self.service.snapshot()['discovery_state'], 'ready')
        self.assertEqual(self.service.snapshot()['discovery_error'], '')

    def test_rescan_replaces_seen_devices_but_retains_saved_and_active_connection(self):
        active = Mock(info=self.resin, connected=True)
        self.service._client = active
        self.service._update(connection='online', ip=self.resin.printer_ip)
        with patch('marsdesk.service.discover_printers', side_effect=[[self.resin], []]):
            self.service.discover()
            self.service.discover()
        snap = self.service.snapshot()
        self.assertEqual(snap['discovered_printers'], [])
        self.assertEqual(len(snap['printers']), 1)
        self.assertEqual(snap['connection'], 'online')
        self.assertIs(self.service._client, active)
        active.disconnect.assert_not_called()

    def test_overlapping_scans_are_rejected_and_shutdown_discards_late_results(self):
        def discover():
            with self.assertRaises(SDCPError):
                self.service.discover()
            self.service.close()
            return [self.resin]
        with patch('marsdesk.service.discover_printers', side_effect=discover) as scan:
            self.assertEqual(self.service.discover(), [])
            self.service.startup_discovery()
        scan.assert_called_once()
        self.assertEqual(self.service.snapshot()['discovered_printers'], [])

    def test_discovered_images_use_bundled_lookup_without_persisting_device(self):
        with patch('marsdesk.service.discover_printers', return_value=[self.resin]), \
             patch('marsdesk.service.lookup_model_image', return_value='local-image'):
            self.service.discover()
            self.assertEqual(self.service.printer_image(self.resin.printer_ip), 'local-image')
            self.assertNotIn('local-image', json.dumps(self.service.snapshot()))
            with self.assertRaises(ValueError):
                self.service.printer_image('192.168.20.99')
        self.store.save.assert_not_called()

    def test_default_window_and_cli_page_are_device(self):
        self.assertIn('"page": "device"', build_html())
        with tempfile.TemporaryDirectory() as folder, patch('sys.argv', ['MarsDesk.exe']), \
             patch('marsdesk.webapp.app_data_dir', return_value=Path(folder)), \
             patch('marsdesk.webapp.RotatingFileHandler'), \
             patch('marsdesk.webapp.logging.basicConfig'), \
             patch('marsdesk.webapp._desktop_instance') as instance, \
             patch('marsdesk.webapp._run_window') as run:
            instance.return_value.__enter__.return_value = True
            main()
        self.assertEqual(run.call_args.args[0].page, 'device')
        self.assertFalse(run.call_args.args[0].connect)

    def test_desktop_starts_discovery_without_connect_flag(self):
        view = MagicMock(settings={})
        service = Mock()
        view.start.side_effect = lambda callback, **kw: callback()
        with patch.dict('sys.modules', {'webview':view}), patch('marsdesk.webapp.DeskService', return_value=service):
            _run_window(SimpleNamespace(page='device',connect=False,debug_port=None))
        service.startup_discovery.assert_called_once()
        service.connect.assert_not_called()


if __name__ == '__main__':
    unittest.main()
