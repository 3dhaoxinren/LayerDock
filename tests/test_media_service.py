"""Service gates and stale-result protection; all printer writes are mocks."""
import unittest
from unittest.mock import Mock, patch

from marsdesk.config import AppSettings, clean_printers, is_fdm_device
from marsdesk.sdcp import PrinterInfo, SDCPError
from marsdesk.service import DeskService
from marsdesk.webapp import DesktopBridge
from test_file_operations import sample_header


class MediaServiceTests(unittest.TestCase):
    def setUp(self):
        store = Mock()
        store.load.return_value = AppSettings()
        self.service = DeskService(start_workers=False, settings_store=store, profiles=Mock())
        info = PrinterInfo('192.168.20.21', 'board', 'board', 'V3.0.0',
            dict(MachineName='Saturn 4 Ultra 16K', CameraStatus=1,
                 Capabilities=['FILE_TRANSFER', 'PRINT_CONTROL', 'VIDEO_STREAM']), {'CurrentStatus': 0})
        self.client = Mock(printer_ip=info.printer_ip, info=info, connected=True)
        self.client.request_status.return_value = {'CurrentStatus': 0}
        self.client.list_files.return_value = [dict(Filename='模型.goo', ProtocolPath='/local/模型.goo', Size=None)]
        self.client.supports_preview.return_value = True
        self.client.read_preview_header.return_value = (sample_header(), 24500000)
        self.client.start_camera.return_value = 'rtsp://192.168.20.21:554/video'
        self.service._client = self.client
        self.service._update(connection='online', ip=info.printer_ip)
        self.bridge = DesktopBridge(self.service)
        self.bridge._window = Mock()

    def tearDown(self):
        self.service.close()

    def test_fdm_metadata_filter_preserves_unknown_resin_devices(self):
        for attrs in ({'MachineName': 'ELEGOO Centauri Carbon'}, {'model': 'Neptune 4 Pro'},
                      {'PrinterType': 'FDM'}, {'Technology': 'FFF'}):
            self.assertTrue(is_fdm_device(attrs))
        for attrs in ({}, {'model': 'Mars 5 Ultra'}, {'MachineName': 'Saturn 4 Ultra 16K'},
                      {'model': 'unknown', 'file_types': []}):
            self.assertFalse(is_fdm_device(attrs))
        rows = clean_printers([dict(ip='192.168.20.165', model='Centauri Carbon'),
                               dict(ip='192.168.20.21', model='Saturn 4 Ultra 16K')])
        self.assertEqual([r['ip'] for r in rows], ['192.168.20.21'])

    def test_discovery_and_manual_connection_reject_fdm(self):
        fdm = PrinterInfo('192.168.20.165', 'f', 'f', 'V3.0.0', {'MachineName': 'Centauri Carbon'}, {})
        with patch('marsdesk.service.discover_printers', return_value=[fdm, self.client.info]):
            rows = self.service.discover()
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.service.snapshot()['filtered_devices'], 1)
        fdm_client = Mock(info=fdm, connected=True)
        fdm_client.connect.return_value = fdm
        with patch('marsdesk.service.create_printer_client', return_value=fdm_client), \
             patch('marsdesk.service.local_ip_for', return_value='192.168.20.206'):
            with self.assertRaises(SDCPError):
                self.service.connect(fdm.printer_ip)
        fdm_client.list_files.assert_not_called()
        fdm_client.disconnect.assert_called_once()

    def test_v3_preview_populates_size_caches_and_invalidates_on_refresh(self):
        self.service.refresh_files()
        first = self.service.snapshot()
        row = first['files'][0]
        self.assertTrue(row['can_preview'])
        image = self.service.preview(row['id'])
        self.assertTrue(image.startswith('data:image/png;base64,'))
        self.assertEqual(self.service.preview(row['id']), image)
        self.client.read_preview_header.assert_called_once_with('/local/模型.goo')
        self.assertEqual(self.service.snapshot()['files'][0]['size'], 24500000)
        self.assertEqual(self.service.snapshot()['files_revision'], first['files_revision'])
        self.service.refresh_files()
        self.assertGreater(self.service.snapshot()['files_revision'], first['files_revision'])
        self.service.preview(row['id'])
        self.assertEqual(self.client.read_preview_header.call_count, 2)

    def test_preview_does_not_return_result_after_same_identity_refresh(self):
        self.service.refresh_files()
        ident = self.service.snapshot()['files'][0]['id']
        def refresh(*args):
            self.service.refresh_files()
            return sample_header(), 200000
        self.client.read_preview_header.side_effect = refresh
        with self.assertRaises(SDCPError):
            self.service.preview(ident)
        self.assertIsNone(self.service.snapshot()['files'][0]['size'])

    def test_camera_closes_on_disconnect_and_error_and_frames_stay_separate(self):
        stream = Mock()
        stream.snapshot.return_value = dict(state='streaming', revision=2, frame='data:image/jpeg;base64,abc')
        with patch('marsdesk.camera.CameraStream', return_value=stream):
            self.service.start_camera()
        self.assertIn('frame', self.service.camera_snapshot())
        self.assertNotIn('frame', str(self.service.snapshot()))
        self.service.disconnect()
        stream.close.assert_called_once()
        self.client.stop_camera.assert_called_once()
        self.assertEqual(self.service.camera_snapshot()['state'], 'stopped')

    def test_camera_connection_change_cannot_deliver_old_frame(self):
        stream = Mock()
        with patch('marsdesk.camera.CameraStream', return_value=stream):
            self.service.start_camera()
        self.service._link_epoch = 'new-link'
        result = self.service.camera_snapshot()
        self.assertEqual(result['state'], 'stopped')
        self.assertNotIn('frame', result)
        stream.snapshot.assert_not_called()
        stream.close.assert_called_once()

    def test_camera_failed_start_releases_reservation_and_worker(self):
        stream = Mock()
        stream.start.side_effect = RuntimeError('start failed')
        with patch('marsdesk.camera.CameraStream', return_value=stream):
            with self.assertRaises(RuntimeError):
                self.service.start_camera()
        self.client.stop_camera.assert_called_once()
        stream.close.assert_called_once()

    def test_device_settings_require_native_confirmation_and_idle(self):
        self.bridge._window.create_confirmation_dialog.return_value = False
        with patch('marsdesk.service.printer_controls.rename_device') as rename:
            result = self.bridge.dispatch('device_control', dict(action='rename',value='新名称',confirmed=True))
            self.assertEqual(result, dict(ok=True, data=False))
            rename.assert_not_called()
            self.bridge._window.create_confirmation_dialog.return_value = True
            self.client.request_status.return_value = {'CurrentStatus': 1, 'PrintInfo': {'Status': 4}}
            result = self.bridge.dispatch('device_control', dict(action='rename',value='新名称',confirmed=True))
            self.assertFalse(result['ok'])
            rename.assert_not_called()

    def test_rename_and_timelapse_update_state_after_confirmed_success(self):
        self.bridge._window.create_confirmation_dialog.return_value = True
        with patch('marsdesk.service.printer_controls.rename_device', return_value='新名称') as rename:
            result = self.bridge.dispatch('device_control', dict(action='rename',value='新名称',confirmed=True))
            self.assertTrue(result['ok'])
            rename.assert_called_once_with(self.client, '新名称')
        self.assertEqual(self.service.snapshot()['device_name'], '新名称')
        self.assertEqual(self.client.info.attributes['Name'], '新名称')
        with patch('marsdesk.service.printer_controls.set_timelapse', return_value=True):
            self.bridge.dispatch('device_control', dict(action='timelapse',value=True,confirmed=True))
        self.assertEqual(self.service.snapshot()['status']['TimeLapseStatus'], 1)

    def test_settings_cannot_follow_reconnection_during_dialog(self):
        def confirm(*args):
            self.service._link_epoch = 'reconnected'
            return True
        self.bridge._window.create_confirmation_dialog.side_effect = confirm
        with patch('marsdesk.service.printer_controls.set_timelapse') as command:
            self.assertFalse(self.bridge.dispatch('device_control', dict(action='timelapse',value=True,confirmed=True))['ok'])
            command.assert_not_called()

    def test_history_rejects_results_from_previous_connection(self):
        def changed(*args, **kwargs):
            self.service._link_epoch = 'new-link'
            self.service._update(history=[], history_state='idle')
            return [dict(id='old')]
        with patch('marsdesk.service.printer_controls.history', side_effect=changed):
            with self.assertRaises(SDCPError):
                self.service.refresh_history()
        self.assertEqual(self.service.snapshot()['history'], [])
        self.assertEqual(self.service.snapshot()['history_state'], 'idle')


if __name__ == '__main__':
    unittest.main()
