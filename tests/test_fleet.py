"""Offline fleet routing tests. All device connections and uploads are mocks."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from marsdesk.config import AppSettings, SettingsStore
from marsdesk.sdcp import PrinterInfo, SDCPError
from marsdesk.service import DeskService
from marsdesk.webapp import DesktopBridge


def device(ip, board, version='V3.0.0'):
    return PrinterInfo(ip, board, board, version,
                       dict(MachineName=board, SupportFileType=['goo', 'ctb'],
                            Capabilities=['FILE_TRANSFER', 'PRINT_CONTROL']), {'CurrentStatus': 0})


def client(info):
    value = Mock(printer_ip=info.printer_ip, info=info, connected=True)
    value.connect.return_value = info
    value.request_status.return_value = {'CurrentStatus': 0}
    value.list_files.return_value = []
    return value


class FleetTests(unittest.TestCase):
    def setUp(self):
        self.a = device('192.168.20.19', 'board-a', 'V1.0.0')
        self.b = device('192.168.20.21', 'board-b')
        self.c = device('192.168.20.237', 'board-c')
        store = Mock()
        store.load.return_value = AppSettings()
        self.service = DeskService(start_workers=False, settings_store=store, profiles=Mock())
        self.service._client = client(self.a)
        self.service._update(connection='online', ip=self.a.printer_ip)
        for info in (self.a, self.b, self.c):
            self.service._save_printer(self.service._printer_record(info))

    def loop(self, count=1):
        with patch.object(self.service._stop, 'wait', side_effect=[False] * count + [True]):
            self.service._upload_loop()

    def test_discovery_adds_all_and_does_not_save_credentials(self):
        info = device('192.168.20.30', 'other')
        info.attributes['SAMBA_PASSWORD'] = 'not-for-settings'
        with patch('marsdesk.service.discover_printers', return_value=[self.a, self.b, info]):
            self.service.discover()
            self.assertEqual(self.service.add_discovered(), 3)
        rows = self.service.snapshot()['printers']
        self.assertEqual(len(rows), 4)
        self.assertNotIn('not-for-settings', json.dumps(rows))
        self.assertEqual(next(p for p in rows if p['ip'] == info.printer_ip)['connection'], 'discovered')

    def test_same_file_can_be_queued_once_per_device(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / 'model.goo'
            file.write_bytes(b'slice')
            self.assertTrue(self.service.enqueue(file, target_ip=self.a.printer_ip))
            self.assertTrue(self.service.enqueue(file, target_ip=self.b.printer_ip))
            self.assertFalse(self.service.enqueue(file, target_ip=self.b.printer_ip))
            jobs = self.service.snapshot()['queue']
            self.assertEqual([j['target_ip'] for j in jobs], [self.a.printer_ip, self.b.printer_ip])
            self.service.cancel_job(jobs[1]['id'])
            self.assertTrue(self.service.enqueue(file, target_ip=self.b.printer_ip))

    def test_background_target_does_not_replace_viewed_device(self):
        current = self.service._client
        target = client(self.b)
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / 'model.goo'; file.write_bytes(b'slice')
            self.service.enqueue(file, target_ip=self.b.printer_ip)
            with patch('marsdesk.service.create_printer_client', return_value=target) as create, \
                 patch('marsdesk.service.local_ip_for', return_value='192.168.20.206'):
                self.loop()
            self.assertEqual(create.call_args.args[0], self.b.printer_ip)
            target.upload_file.assert_called_once_with(file.resolve())
            target.request_attributes.assert_called_once()
            target.disconnect.assert_called_once()
            target.start_print.assert_not_called()
            current.upload_file.assert_not_called()
            self.assertIs(self.service._client, current)
            self.assertEqual(self.service.snapshot()['ip'], self.a.printer_ip)
            self.assertEqual(self.service.snapshot()['queue'][0]['state'], 'done')

    def test_offline_target_does_not_block_other_printers(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / 'model.goo'; file.write_bytes(b'slice')
            self.service.enqueue(file, target_ip=self.b.printer_ip)
            self.service.enqueue(file, target_ip=self.a.printer_ip)
            with patch('marsdesk.service.create_printer_client', side_effect=SDCPError('offline')), \
                 patch('marsdesk.service.local_ip_for', return_value='192.168.20.206'):
                self.loop(2)
            self.assertEqual([j['state'] for j in self.service._jobs], ['queued', 'done'])
            self.assertGreater(self.service._jobs[0]['retry_after'], 0)
            self.service._client.upload_file.assert_called_once()

    def test_reassigned_ip_blocks_upload(self):
        target = client(device(self.b.printer_ip, 'replacement-board'))
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / 'model.goo'; file.write_bytes(b'slice')
            self.service.enqueue(file, target_ip=self.b.printer_ip)
            with patch('marsdesk.service.create_printer_client', return_value=target), \
                 patch('marsdesk.service.local_ip_for', return_value='192.168.20.206'):
                self.loop()
            target.upload_file.assert_not_called()
            self.assertEqual(self.service._jobs[0]['state'], 'error')

    def test_two_directory_rules_keep_targets_after_selection_changes(self):
        with tempfile.TemporaryDirectory() as folder, patch('marsdesk.service.GooFolderWatcher') as watcher:
            left, right = Path(folder) / 'A', Path(folder) / 'B'
            left.mkdir(); right.mkdir()
            first = self.service.save_monitor_rule(str(left), self.a.printer_ip, True, True, False)
            first_callback = watcher.call_args.args[1]
            second = self.service.save_monitor_rule(str(right), self.b.printer_ip, True, True, False)
            second_callback = watcher.call_args.args[1]
            self.service._client = client(self.c)
            self.service._settings.printer_ip = self.c.printer_ip
            for directory, callback in ((left, first_callback), (right, second_callback)):
                file = directory / 'slice.goo'; file.write_bytes(b'slice')
                callback(SimpleNamespace(path=file))
            self.assertEqual([j['target'] for j in self.service._jobs], [self.a.printer_ip, self.b.printer_ip])
            self.assertEqual([j['rule_id'] for j in self.service._jobs], [first, second])
            self.service.save_monitor_rule(str(left), self.a.printer_ip, False, True, False, first)
            self.assertFalse(self.service._job_enabled(self.service._jobs[0]))
            self.assertTrue(self.service._job_enabled(self.service._jobs[1]))
            with self.assertRaises(ValueError):
                self.service.remove_printer(self.b.printer_ip)

    def test_picker_cannot_follow_a_device_switch(self):
        bridge = DesktopBridge(self.service)
        bridge._window = Mock()
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / 'model.goo'; file.write_bytes(b'slice')
            def picker(*args, **kwargs):
                self.service._client = client(self.b)
                return [str(file)]
            bridge._window.create_file_dialog.side_effect = picker
            result = bridge.dispatch('upload', dict(target_ip=self.a.printer_ip))
            self.assertFalse(result['ok'])
            self.assertEqual(self.service._jobs, [])

    def test_second_v1_target_restores_original_listener(self):
        other = device(self.b.printer_ip, self.b.mainboard_id, 'V1.0.0')
        self.service._save_printer(self.service._printer_record(other))
        current, target = self.service._client, client(other)
        original_epoch = self.service._link_epoch
        current.list_files.return_value = [{'Filename': 'existing.goo', 'Size': 10}]
        self.service.refresh_files()
        old_id = self.service.snapshot()['files'][0]['id']
        self.service._preview_cache[old_id] = 'old-preview'
        def during_upload(*args):
            self.assertEqual(self.service.snapshot()['connection'], 'reconnecting')
            self.assertEqual(self.service.snapshot()['files'], [])
            self.assertNotEqual(self.service._link_epoch, original_epoch)
            with self.assertRaises(ValueError):
                self.service._entry(old_id)
        target.upload_file.side_effect = during_upload
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / 'model.goo'; file.write_bytes(b'slice')
            self.service.enqueue(file, target_ip=other.printer_ip)
            with patch('marsdesk.service.create_printer_client', return_value=target), \
                 patch('marsdesk.service.local_ip_for', return_value='192.168.20.206'):
                self.loop()
            current.disconnect.assert_called_once()
            current.connect.assert_called_once()
            target.upload_file.assert_called_once()
            self.assertFalse(self.service._background_transfer)
            self.assertEqual(self.service.snapshot()['connection'], 'online')
            self.assertEqual(current.list_files.call_count, 2)
            self.assertNotEqual(self.service.snapshot()['files'][0]['id'], old_id)
            self.assertNotIn(old_id, self.service._preview_cache)
            with self.assertRaises(SDCPError):
                self.service.printer_action('start', ident=old_id, confirmed=True,
                                            expected_client=current, expected_link_epoch=original_epoch)
            current.start_print.assert_not_called()

    def test_printer_image_is_saved_device_only_and_not_in_snapshots(self):
        with patch('marsdesk.service.lookup_model_image', return_value='bundled-png') as lookup:
            self.assertEqual(self.service.printer_image(self.a.printer_ip), 'bundled-png')
            lookup.assert_called_once_with(self.a.attributes['MachineName'])
            with self.assertRaises(ValueError):
                self.service.printer_image('../../private-file')
            self.assertNotIn('bundled-png', json.dumps(self.service.snapshot()))

    def test_connect_metadata_refresh_keeps_device_order(self):
        before = [row['ip'] for row in self.service.snapshot()['printers']]
        self.service._save_printer(self.service._printer_record(self.a))
        self.assertEqual([row['ip'] for row in self.service.snapshot()['printers']], before)

    def test_empty_directory_does_not_watch_working_directory(self):
        with patch('marsdesk.service.GooFolderWatcher') as watcher:
            with self.assertRaises(ValueError):
                self.service.save_monitor_rule('', self.a.printer_ip, True, True, False)
            self.assertEqual(self.service.snapshot()['monitor_rules'], [])
            watcher.assert_not_called()

    def test_settings_keep_devices_and_bindings_but_do_not_auto_start(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SettingsStore(Path(folder) / 'settings.json')
            settings = AppSettings(printers=self.service._settings.printers,
                         monitor_rules=[dict(id='abc123', folder=folder, target_ip=self.a.printer_ip,
                          target_board=self.a.mainboard_id, enabled=True, automatic=True, include_existing=False)])
            store.save(settings)
            restored = store.load()
            self.assertEqual(len(restored.printers), 3)
            self.assertEqual(restored.monitor_rules[0]['target_ip'], self.a.printer_ip)
            self.assertFalse(restored.monitor_rules[0]['enabled'])
            self.assertTrue(restored.monitor_rules[0]['automatic'])


if __name__ == '__main__':
    unittest.main()
