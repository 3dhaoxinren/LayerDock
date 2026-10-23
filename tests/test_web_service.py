import base64
import json
import struct
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from marsdesk.config import AppSettings
from marsdesk.sdcp import SDCPError, SDCPUnsupportedError
from marsdesk.service import DeskService, _png_preview
from marsdesk.webapp import DesktopBridge, build_html, _desktop_instance
from test_file_operations import sample_header


class WebServiceTests(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.store.load.return_value = AppSettings(printer_ip='192.168.20.19')
        self.profiles = Mock()
        self.profiles.load.return_value = dict(port=2323, username='root', password='test-secret')
        self.service = DeskService(start_workers=False, settings_store=self.store, profiles=self.profiles)
        self.client = Mock(printer_ip='192.168.20.19', connected=True)
        self.client.info = SimpleNamespace(mainboard_id='board-a', initial_status={'CurrentStatus': [0]},
                                           attributes={'Capabilities': ['FILE_TRANSFER', 'PRINT_CONTROL']}, protocol_version='V1.0.0')
        self.client.request_status.return_value = {'CurrentStatus': [0]}
        self.service._client = self.client
        self.service._update(connection='online')
        self.row = dict(Filename='模型.goo', Path='/media/mmcblk0p2/模型.goo',
                        Size=200000, FileToken='inode:200000:date', ReadOnly=True, CanManage=True)
        self.client.list_files.return_value = [self.row]

    def load_file(self):
        self.assertTrue(self.service.refresh_files())
        return self.service.snapshot()['files'][0]['id']

    def test_unsupported_falls_back_and_retains_management_flags(self):
        self.client.list_files.side_effect = SDCPUnsupportedError('unsupported')
        with patch('marsdesk.service.list_terminal_files', return_value=[self.row]) as read:
            self.load_file()
            self.service.refresh_files()
        self.assertEqual(read.call_count, 2)
        self.client.list_files.assert_called_once()
        row = self.service.snapshot()['files'][0]
        self.assertTrue(row['can_manage'])
        self.assertTrue(row['can_print'])

    def test_start_confirmation_names_device_and_file_then_sends_once(self):
        ident = self.load_file()
        bridge = DesktopBridge(self.service)
        bridge._window = Mock()
        bridge._window.create_confirmation_dialog.return_value = True
        result = bridge.dispatch('control', dict(action='start', id=ident, confirmed=True))
        self.assertEqual(result, dict(ok=True, data=True))
        prompt = bridge._window.create_confirmation_dialog.call_args.args[1]
        self.assertIn('模型.goo', prompt)
        self.assertIn('192.168.20.19', prompt)
        self.client.start_print.assert_called_once_with('模型.goo')
        self.assertEqual(self.client.list_files.call_count, 2)
        self.client.request_status.assert_called_once()
        self.assertEqual(self.service.snapshot()['busy'], '')

    def test_cancelled_or_missing_start_confirmation_sends_nothing(self):
        ident = self.load_file()
        bridge = DesktopBridge(self.service)
        bridge._window = Mock()
        bridge._window.create_confirmation_dialog.return_value = False
        for confirmed in (False, True):
            self.assertEqual(bridge.dispatch('control', dict(action='start', id=ident, confirmed=confirmed)),
                             dict(ok=True, data=False))
        with self.assertRaises(ValueError):
            self.service.printer_action('start', ident=ident)
        self.client.start_print.assert_not_called()
        self.client.request_status.assert_not_called()

    def test_start_blocks_unsupported_usb_empty_and_invalid_files(self):
        for change in (dict(Size=0), dict(Path='/media/usb0/模型.goo'), dict(FileToken=''),
                       dict(Filename='not-a-slice.txt'), dict(Filename='../模型.goo'),
                       dict(Filename='a\n.goo')):
            with self.subTest(change=change):
                self.client.list_files.return_value = [dict(self.row, **change)]
                ident = self.load_file()
                self.assertFalse(self.service.snapshot()['files'][0]['can_print'])
                with self.assertRaises(ValueError):
                    self.service.printer_action('start', ident=ident, confirmed=True)
        self.client.info.attributes = {'Capabilities': ['FILE_TRANSFER']}
        self.client.list_files.return_value = [self.row]
        ident = self.load_file()
        self.assertFalse(self.service.snapshot()['files'][0]['can_print'])
        with self.assertRaises(ValueError):
            self.service.printer_action('start', ident=ident, confirmed=True)
        self.client.start_print.assert_not_called()

    def test_start_rejects_file_replaced_while_confirmation_open(self):
        ident = self.load_file()
        self.client.list_files.return_value = [dict(self.row, FileToken='replacement')]
        with self.assertRaises(ValueError):
            self.service.printer_action('start', ident=ident, confirmed=True)
        self.client.start_print.assert_not_called()

    def test_start_rejects_failed_metadata_refresh(self):
        ident = self.load_file()
        self.client.list_files.side_effect = SDCPError('unavailable')
        with self.assertRaises(SDCPError):
            self.service.printer_action('start', ident=ident, confirmed=True)
        self.client.start_print.assert_not_called()

    def test_start_rechecks_busy_unknown_and_failed_status(self):
        ident = self.load_file()
        for status in ({'CurrentStatus': 1}, {'CurrentStatus': [2]}, {}):
            with self.subTest(status=status):
                self.client.request_status.return_value = status
                with self.assertRaises(SDCPError):
                    self.service.printer_action('start', ident=ident, confirmed=True)
        self.client.request_status.side_effect = SDCPError('timeout')
        with self.assertRaises(SDCPError):
            self.service.printer_action('start', ident=ident, confirmed=True)
        self.client.start_print.assert_not_called()

    def test_completed_print_allows_next_start_and_file_management(self):
        ident = self.load_file()
        self.client.request_status.return_value = {'CurrentStatus': 1, 'PrintInfo': {'Status': 16}}
        self.assertTrue(self.service.printer_action('start', ident=ident, confirmed=True))
        self.client.start_print.assert_called_once_with('模型.goo')
        with patch('marsdesk.service.change_terminal_file') as change:
            self.assertTrue(self.service.change_file(ident, name='下个模型', confirmed=True))
            change.assert_called_once()

    def test_completed_print_blocks_stale_pause_resume_stop(self):
        self.client.request_status.return_value = {'CurrentStatus': 1, 'PrintInfo': {'Status': 16}}
        for action in ('pause', 'resume', 'stop'):
            with self.subTest(action=action), self.assertRaises(SDCPError):
                self.service.printer_action(action, confirmed=True)
        self.client.pause_print.assert_not_called()
        self.client.continue_print.assert_not_called()
        self.client.stop_print.assert_not_called()

    def test_active_print_still_accepts_explicit_control(self):
        self.client.request_status.return_value = {'CurrentStatus': 1, 'PrintInfo': {'Status': 3}}
        self.assertTrue(self.service.printer_action('pause', confirmed=True))
        self.client.pause_print.assert_called_once()

    def test_snapshot_exposes_shared_activity_and_keeps_raw_status(self):
        status = {'CurrentStatus': 1, 'PrintInfo': {'Status': 16}}
        self.service._update(status=status)
        snapshot = self.service.snapshot()
        self.assertEqual(snapshot['status'], status)
        self.assertEqual(snapshot['printer_activity'], dict(idle=True, completed=True,
                         print_active=False, label='打印完成'))
        self.service._update(status_error='timeout')
        self.assertFalse(self.service.snapshot()['printer_activity']['idle'])
        self.service._update(status_error='', connection='offline')
        self.assertFalse(self.service.snapshot()['printer_activity']['idle'])

    def test_start_rechecks_connection_after_status_and_rejects_transfer(self):
        ident = self.load_file()
        with self.service._io_lock, self.assertRaises(SDCPError):
            self.service.printer_action('start', ident=ident, confirmed=True)
        def disconnected():
            self.client.connected = False
            return {'CurrentStatus': 0}
        self.client.request_status.side_effect = disconnected
        with self.assertRaises(SDCPError):
            self.service.printer_action('start', ident=ident, confirmed=True)
        self.client.start_print.assert_not_called()

    def test_start_timeout_is_not_automatically_retried(self):
        ident = self.load_file()
        self.client.start_print.side_effect = SDCPError('timeout')
        with self.assertRaises(SDCPError):
            self.service.printer_action('start', ident=ident, confirmed=True)
        self.client.start_print.assert_called_once()
        self.assertEqual(self.service.snapshot()['busy'], '')

    def test_error_is_not_an_empty_success_or_stale_files(self):
        self.load_file()
        self.client.list_files.side_effect = SDCPError('failed')
        self.assertFalse(self.service.refresh_files())
        snapshot = self.service.snapshot()
        self.assertEqual(snapshot['files_state'], 'error')
        self.assertEqual(snapshot['files'], [])

    def test_late_list_after_disconnect_never_repopulates_state(self):
        entered, finish = threading.Event(), threading.Event()
        def delayed():
            entered.set()
            self.assertTrue(finish.wait(2))
            return [self.row]
        self.client.list_files.side_effect = delayed
        worker = threading.Thread(target=self.service.refresh_files)
        worker.start()
        self.assertTrue(entered.wait(2))
        self.service.disconnect()
        finish.set()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.service.snapshot()['files'], [])
        self.assertEqual(self.service.snapshot()['connection'], 'offline')

    def test_file_replacement_invalidates_open_dialog_selection(self):
        ident = self.load_file()
        self.client.list_files.return_value = [dict(self.row, FileToken='new-file')]
        self.service.refresh_files()
        with patch('marsdesk.service.change_terminal_file') as change:
            with self.assertRaises(ValueError):
                self.service.change_file(ident, confirmed=True)
            change.assert_not_called()

    def test_same_file_refresh_preserves_selection(self):
        ident = self.load_file()
        self.assertEqual(ident, self.load_file())

    def test_native_confirmation_cancel_never_deletes(self):
        ident = self.load_file()
        bridge = DesktopBridge(self.service)
        bridge._window = Mock()
        bridge._window.create_confirmation_dialog.return_value = False
        with patch('marsdesk.service.change_terminal_file') as change:
            self.assertEqual(bridge.dispatch('delete', {'id': ident, 'confirmed': True}), {'ok': True, 'data': False})
            change.assert_not_called()

    def test_busy_printer_blocks_file_mutation(self):
        ident = self.load_file()
        self.client.request_status.return_value = {'CurrentStatus': [1]}
        with patch('marsdesk.service.change_terminal_file') as change:
            with self.assertRaises(SDCPError):
                self.service.change_file(ident, confirmed=True)
            change.assert_not_called()
        self.assertEqual(self.service.snapshot()['busy'], '')

    def test_mutation_passes_observed_token_and_refreshes(self):
        ident = self.load_file()
        with patch('marsdesk.service.change_terminal_file') as change:
            self.assertTrue(self.service.change_file(ident, name='新模型', confirmed=True))
            self.assertEqual(change.call_args.args[2]['FileToken'], self.row['FileToken'])
        self.assertEqual(self.client.list_files.call_count, 2)

    def test_queue_is_bound_to_target_and_cancel_allows_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.goo'
            path.write_bytes(b'completed')
            self.assertTrue(self.service.enqueue(path))
            self.assertFalse(self.service.enqueue(path))
            self.service._settings.printer_ip = '192.168.20.20'
            self.assertEqual(self.service._jobs[0]['target'], '192.168.20.19')
            snapshot = self.service.snapshot()
            self.assertNotIn('path', snapshot['queue'][0])
            self.assertNotIn('signature', snapshot['queue'][0])
            self.service.cancel_job(snapshot['queue'][0]['id'])
            self.assertTrue(self.service.enqueue(path))
            self.assertFalse(snapshot['auto_send'])

    def test_credentials_never_enter_snapshot_or_terminal_get(self):
        payload = json.dumps([self.service.snapshot(), self.service.terminal_config()])
        self.assertNotIn('test-secret', payload)
        self.assertTrue(self.service.terminal_config()['has_password'])
        self.service.save_terminal(2323, 'root', '')
        self.assertEqual(self.profiles.save.call_args.args[-1], 'test-secret')

    def test_close_and_disconnect_reject_inflight_operation(self):
        with self.service._io_lock:
            self.assertFalse(self.service.close())
            with self.assertRaises(SDCPError):
                self.service.disconnect()
        self.assertFalse(self.service._stop.is_set())

    def test_failed_switch_during_upload_keeps_online_state(self):
        with self.service._io_lock, self.assertRaises(SDCPError):
            self.service.connect('192.168.20.20')
        self.assertEqual(self.service.snapshot()['connection'], 'online')
        self.assertIs(self.service._client, self.client)

    def test_private_bridge_rejects_arbitrary_commands(self):
        result = DesktopBridge(self.service).dispatch('run_shell', {'command': 'anything'})
        self.assertFalse(result['ok'])

    def test_theme_is_saved_and_invalid_choice_is_rejected(self):
        self.service.set_theme('dark')
        self.assertEqual(self.service.snapshot()['theme'], 'dark')
        self.assertEqual(self.store.save.call_args.args[0].theme, 'dark')
        with self.assertRaises(ValueError):
            self.service.set_theme('remote-page')

    def test_unchanged_snapshot_returns_no_data_without_copying_state(self):
        first = self.service.snapshot()
        with patch('marsdesk.service.copy.deepcopy', side_effect=AssertionError('should not copy')):
            self.assertIsNone(self.service.snapshot(since_revision=first['revision']))
        self.service._update(status={'CurrentStatus': 0})
        self.assertIsNotNone(self.service.snapshot(since_revision=first['revision']))

    def test_image_is_sent_once_then_only_when_changed(self):
        image = 'data:image/png;base64,' + 'A' * 100000
        self.service._update(model_image=image)
        first = self.service.snapshot()
        self.assertEqual(first['model_image'], image)
        self.service._update(status={'CurrentStatus': 0})
        next_state = self.service.snapshot(since_revision=first['revision'],
                                          model_image_revision=first['model_image_revision'])
        self.assertNotIn('model_image', next_state)
        self.assertEqual(next_state['model_image_revision'], first['model_image_revision'])
        self.service._update(model_image='')
        changed = self.service.snapshot(model_image_revision=first['model_image_revision'])
        self.assertEqual(changed['model_image'], '')
        self.assertNotEqual(changed['model_image_revision'], first['model_image_revision'])

    def test_identical_status_does_not_trigger_render_revision(self):
        status = {'CurrentStatus': 1, 'PrintInfo': {'Status': 16}}
        self.service._update(status=status, status_error='')
        revision = self.service.snapshot()['revision']
        self.service._update(status=dict(status), status_error='')
        self.assertIsNone(self.service.snapshot(since_revision=revision))

    def test_history_is_bounded_without_dropping_pending_work(self):
        self.service._jobs = [dict(id=str(i), state='done') for i in range(200)] + [dict(id='pending', state='queued')]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'next.goo'
            path.write_bytes(b'complete')
            self.service.enqueue(path)
        self.assertEqual(len(self.service._jobs), 101)
        self.assertTrue(any(job['id'] == 'pending' for job in self.service._jobs))

    @unittest.skipUnless(__import__('sys').platform == 'win32', 'Windows named mutex')
    def test_duplicate_desktop_is_blocked_and_lock_is_released(self):
        with _desktop_instance() as first:
            self.assertTrue(first)
            with _desktop_instance() as second:
                self.assertFalse(second)
        with _desktop_instance() as third:
            self.assertTrue(third)

    def test_progress_keeps_speed_and_ignores_old_connection_metrics(self):
        self.client.list_files.return_value = []
        self.client.connect.return_value = self.client.info
        with patch('marsdesk.service.create_printer_client', return_value=self.client) as factory, patch('marsdesk.service.local_ip_for', return_value='192.168.20.206'):
            self.service.connect('192.168.20.19')
        callbacks = factory.call_args.kwargs
        callbacks['on_transfer_metrics'](dict(bytes_sent=500, total_bytes=1000, speed_bps=250))
        callbacks['on_transfer'](0.5, '正在传输切片')
        transfer = self.service.snapshot()['transfer']
        self.assertEqual(transfer['speed_bps'], 250)
        self.assertEqual(transfer['bytes_sent'], 500)
        self.assertEqual(transfer['progress'], 50)
        self.service.disconnect()
        callbacks['on_transfer_metrics'](dict(speed_bps=999))
        self.assertNotIn('speed_bps', self.service.snapshot()['transfer'])

    def test_control_confirmation_cannot_follow_device_switch(self):
        previous = self.client
        self.service._client = Mock(connected=True, info=previous.info)
        with self.assertRaises(SDCPError):
            self.service.printer_action('stop', confirmed=True, expected_client=previous)
        self.service._client.stop_print.assert_not_called()

    def connect_with_callbacks(self):
        self.client.connect.return_value = self.client.info
        with patch('marsdesk.service.create_printer_client', return_value=self.client) as factory, patch('marsdesk.service.local_ip_for', return_value='192.168.20.206'):
            self.service.connect('192.168.20.19')
        return factory.call_args.kwargs

    def test_reconnect_restores_online_and_reloads_files_without_controls(self):
        callbacks = self.connect_with_callbacks()
        old_id = self.service.snapshot()['files'][0]['id']
        self.client.connected = False
        callbacks['on_connection'](False)
        self.assertEqual(self.service.snapshot()['connection'], 'reconnecting')
        self.assertEqual(self.service.snapshot()['files'], [])
        self.client.connected = True
        with patch.object(self.service._stop, 'wait', side_effect=[False, True]):
            self.service._status_loop()
        snapshot = self.service.snapshot()
        self.assertEqual(snapshot['connection'], 'online')
        self.assertEqual(snapshot['files_state'], 'ready')
        self.assertNotEqual(snapshot['files'][0]['id'], old_id)
        self.client.start_print.assert_not_called()
        self.client.upload_file.assert_not_called()

    def test_reconnect_waits_for_fresh_status(self):
        callbacks = self.connect_with_callbacks()
        callbacks['on_connection'](False)
        self.client.request_status.side_effect = SDCPError('timeout')
        with patch.object(self.service._stop, 'wait', side_effect=[False, True]):
            self.service._status_loop()
        self.assertEqual(self.service.snapshot()['connection'], 'reconnecting')
        self.assertEqual(self.service.snapshot()['files'], [])

    def test_list_started_before_link_loss_cannot_repopulate_files(self):
        callbacks = self.connect_with_callbacks()
        def disconnected_during_read():
            callbacks['on_connection'](False)
            return [self.row]
        self.client.list_files.side_effect = disconnected_during_read
        self.assertFalse(self.service.refresh_files())
        self.assertEqual(self.service.snapshot()['connection'], 'reconnecting')
        self.assertEqual(self.service.snapshot()['files'], [])

    def test_native_print_confirmation_expires_after_same_device_reconnect(self):
        callbacks = self.connect_with_callbacks()
        bridge = DesktopBridge(self.service)
        bridge._window = Mock()
        def reconnect_while_confirming(*_):
            callbacks['on_connection'](False)
            with patch.object(self.service._stop, 'wait', side_effect=[False, True]):
                self.service._status_loop()
            return True
        bridge._window.create_confirmation_dialog.side_effect = reconnect_while_confirming
        self.assertFalse(bridge.dispatch('control', {'action':'stop', 'confirmed':True})['ok'])
        self.client.stop_print.assert_not_called()

    def test_explicit_disconnect_is_not_undone_by_old_callbacks(self):
        callbacks = self.connect_with_callbacks()
        self.service.disconnect()
        callbacks['on_connection'](False)
        callbacks['on_connection'](True)
        with patch.object(self.service._stop, 'wait', side_effect=[False, True]):
            self.service._status_loop()
        self.assertEqual(self.service.snapshot()['connection'], 'offline')

    def test_unknown_status_keeps_upload_waiting(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'a.goo'
            path.write_bytes(b'completed')
            self.service.enqueue(path)
            self.client.request_status.side_effect = SDCPError('timeout')
            with patch.object(self.service._stop, 'wait', side_effect=[False, True]):
                self.service._upload_loop()
            self.assertEqual(self.service.snapshot()['queue'][0]['state'], 'queued')
            self.client.upload_file.assert_not_called()

    def test_queue_refuses_file_changed_since_enqueue(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'a.goo'
            path.write_bytes(b'completed')
            self.service.enqueue(path)
            path.write_bytes(b'replaced with a different slice')
            with patch.object(self.service._stop, 'wait', side_effect=[False, True]):
                self.service._upload_loop()
            self.assertEqual(self.service.snapshot()['queue'][0]['state'], 'error')
            self.client.upload_file.assert_not_called()

    def test_upload_finishes_without_start_print_or_readback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'a.goo'
            path.write_bytes(b'completed')
            self.service.enqueue(path)
            with patch.object(self.service._stop, 'wait', side_effect=[False, True]):
                self.service._upload_loop()
            self.assertEqual(self.service.snapshot()['queue'][0]['state'], 'done')
            self.client.upload_file.assert_called_once_with(path.resolve())
            self.client.start_print.assert_not_called()

    def test_completed_print_releases_upload_queue(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'next.goo'
            path.write_bytes(b'completed slice')
            self.service.enqueue(path)
            self.client.request_status.return_value = {'CurrentStatus': 1, 'PrintInfo': {'Status': 16}}
            with patch.object(self.service._stop, 'wait', side_effect=[False, True]):
                self.service._upload_loop()
            self.assertEqual(self.service.snapshot()['queue'][0]['state'], 'done')
            self.client.upload_file.assert_called_once_with(path.resolve())
            self.client.start_print.assert_not_called()

    def test_native_file_picker_cancel_does_not_enqueue(self):
        bridge = DesktopBridge(self.service)
        bridge._window = Mock()
        bridge._window.create_file_dialog.return_value = None
        self.assertEqual(bridge.dispatch('upload'), dict(ok=True, data=0))
        self.assertEqual(self.service.snapshot()['queue'], [])

    def test_png_is_valid_and_preserves_rgb(self):
        png = base64.b64decode(_png_preview(sample_header()).split(',', 1)[1])
        self.assertEqual(png[:8], b'\x89PNG\r\n\x1a\n')
        pos, compressed = 8, b''
        while pos < len(png):
            length = struct.unpack('>I', png[pos:pos+4])[0]
            kind, payload = png[pos+4:pos+8], png[pos+8:pos+8+length]
            self.assertEqual(struct.unpack('>I', png[pos+8+length:pos+12+length])[0], zlib.crc32(kind+payload)&0xffffffff)
            if kind == b'IDAT':
                compressed += payload
            pos += 12 + length
        rows = zlib.decompress(compressed)
        self.assertEqual(len(rows), 290 * 871)
        self.assertEqual(rows[1:10], b'\xff\0\0\0\xff\0\0\0\xff')

    def test_shutdown_and_disabled_monitor_do_not_enqueue(self):
        candidate = SimpleNamespace(path=Path('missing.goo'))
        self.service._candidate(candidate)
        self.assertEqual(self.service.snapshot()['queue'], [])
        self.service.close()
        with self.assertRaises(SDCPError):
            self.service.configure_monitor('', False, False, False)

    def test_html_has_no_unreplaced_placeholders_or_remote_assets(self):
        html = build_html()
        self.assertNotIn('/*__SCRIPT__*/', html)
        self.assertNotIn('/*__STYLE__*/', html)
        self.assertNotIn('src="https:', html)
        self.assertIn("connect-src 'none'", html)


if __name__ == '__main__':
    unittest.main()
