import gc
import time
import tkinter as tk
import unittest
from unittest.mock import MagicMock, patch

from marsdesk.app import MarsDeskApp, _flatten_file_entries, _entry_filename
from marsdesk.config import AppSettings
from marsdesk.sdcp import SDCPUnsupportedError
from marsdesk.terminal_files import TerminalFilesError


class FileUiTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.settings_patch = patch('marsdesk.app.SettingsStore')
        self.settings_patch.start().return_value.load.return_value = AppSettings()
        self.profiles_patch = patch('marsdesk.app.TerminalProfileStore')
        self.profiles = self.profiles_patch.start().return_value
        self.profiles.load.return_value = None
        self.app = MarsDeskApp(self.root)
        self.client = MagicMock()
        self.client.printer_ip = '192.168.20.19'
        self.client.connected = True
        self.client.info.mainboard_id = 'board-one'
        self.app.client = self.client
        self.app._set_connected_ui(True)

    def tearDown(self):
        self.app._file_operation = None
        self.app._close()
        self.app.worker.join(1)
        self.app.preview_worker.join(1)
        self.settings_patch.stop()
        self.profiles_patch.stop()
        # Tcl must be collected on its owning thread before another test starts
        # workers that could trigger cyclic GC for this destroyed interpreter.
        self.app = self.root = self.client = None
        gc.collect()

    def drain(self):
        deadline = time.monotonic() + 3
        while self.app._files_request is not None and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.assertIsNone(self.app._files_request)

    def test_page_entry_loads_mixed_filename_shapes(self):
        self.client.list_files.return_value = ['Box.goo', {'name': '中文.goo', 'usedSize': 14}]
        self.app._show_page('files')
        self.drain()
        rows = self.app.file_tree.get_children()
        self.assertEqual(len(rows), 2)
        self.assertEqual(self.app.file_tree.item(rows[1], 'values')[:2], ('中文.goo', '14 B'))
        self.assertEqual(self.app.file_count.get(), '2 个文件')

    def test_unsupported_without_profile_is_not_empty_directory(self):
        self.client.list_files.side_effect = SDCPUnsupportedError('unsupported')
        self.app._refresh_files()
        self.drain()
        self.assertEqual(self.app.file_count.get(), '读取失败')
        self.assertIn('读取设置', self.app.file_empty_text.get())
        self.assertEqual(str(self.app.file_refresh_button['state']), 'normal')

    def test_terminal_fallback_is_readonly_and_caches_unsupported(self):
        self.client.list_files.side_effect = SDCPUnsupportedError('unsupported')
        self.profiles.load.return_value = {'profile': 'test'}
        entries = [{'Filename': '立方体.goo', 'Size': 0, 'Source': '内置存储', 'ReadOnly': True}]
        with patch('marsdesk.app.list_terminal_files', return_value=entries) as terminal:
            self.app._refresh_files()
            self.drain()
            self.app.file_tree.selection_set('printer-0')
            self.app._update_file_actions()
            self.assertEqual(str(self.app.file_start_button['state']), 'disabled')
            self.assertEqual(str(self.app.file_delete_button['state']), 'disabled')
            self.app._start_selected()
            self.app._delete_selected()
            self.client.start_print.assert_not_called()
            self.client.delete_file.assert_not_called()
            self.app._refresh_files()
            self.drain()
        self.client.list_files.assert_called_once()
        self.assertEqual(terminal.call_count, 2)
        self.profiles.load.assert_called_with('192.168.20.19', 'board-one')

    def test_terminal_failure_then_retry_recovers(self):
        self.client.list_files.side_effect = SDCPUnsupportedError('unsupported')
        self.profiles.load.return_value = {'profile': 'test'}
        with patch('marsdesk.app.list_terminal_files', side_effect=TerminalFilesError('timeout')):
            self.app._refresh_files()
            self.drain()
        self.assertEqual(self.app.file_count.get(), '读取失败')
        with patch('marsdesk.app.list_terminal_files', return_value=[]):
            self.app._refresh_files()
            self.drain()
        self.assertEqual(self.app.file_count.get(), '0 个文件')
        self.assertEqual(self.app.file_empty_text.get(), '此存储位置没有切片文件')

    def test_stale_response_cannot_replace_new_client_or_new_request(self):
        request = object()
        self.app._files_request = request
        self.app._finish_files((MagicMock(), request, ['wrong.goo'], None, False))
        self.assertEqual(self.app.file_tree.get_children(), ())
        self.app._finish_files((self.client, object(), ['wrong.goo'], None, False))
        self.assertEqual(self.app.file_tree.get_children(), ())
        self.app._set_connected_ui(False)
        self.app._finish_files((self.client, request, ['wrong.goo'], None, False))
        self.assertEqual(self.app.file_tree.get_children(), ())

    def test_nested_names_are_preserved(self):
        entries = _flatten_file_entries({'Files': ['one.goo', {'FileList': [{'name': 'two.goo'}]}]})
        self.assertEqual([_entry_filename(item) for item in entries], ['one.goo', 'two.goo'])

    def test_busy_machine_blocks_terminal_changes(self):
        self.client.request_status.return_value = {'CurrentStatus': 2}
        entry = dict(Filename='a.goo', Path='/media/mmcblk0p2/a.goo', CanManage=True, FileToken='12')
        with patch('marsdesk.app.change_terminal_file') as change, patch('marsdesk.app.messagebox.showerror'):
            self.app._manage_terminal_file(entry)
            deadline = time.monotonic() + 3
            while self.app._file_operation is not None and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
        change.assert_not_called()

    def test_file_management_enabled_while_start_stays_disabled(self):
        self.app._show_files([dict(Filename='a.goo', Path='/media/mmcblk0p2/a.goo', CanManage=True,
                                   FileToken='12', ReadOnly=True, Size=10)])
        self.app.file_tree.selection_set('printer-0')
        self.app._update_file_actions()
        self.assertEqual(str(self.app.file_start_button['state']), 'disabled')
        self.assertEqual(str(self.app.file_delete_button['state']), 'normal')
        self.assertEqual(str(self.app.file_rename_button['state']), 'normal')

    def test_delete_requires_explicit_confirmation(self):
        self.app._show_files([dict(Filename='a.goo', Path='/media/mmcblk0p2/a.goo', CanManage=True,
                                   FileToken='12', ReadOnly=True, Size=10)])
        self.app.file_tree.selection_set('printer-0')
        with patch('marsdesk.app.messagebox.askyesno', return_value=False), patch.object(self.app, '_manage_terminal_file') as change:
            self.app._delete_selected()
        change.assert_not_called()

    def test_preview_has_space_at_default_window_size(self):
        self.root.geometry('1120x780+10000+10000')
        self.root.deiconify()
        self.app._show_page('files')
        self.root.update()
        self.assertGreaterEqual(self.app.preview_canvas.winfo_height(), 290)
        self.assertGreaterEqual(self.app.preview_canvas.winfo_width(), 290)
        self.assertGreaterEqual(self.app.file_tree.winfo_width(), 300)

    def test_preview_result_draws_pixels_and_rejects_stale_requests(self):
        from test_file_operations import sample_header
        from marsdesk.goo_preview import decode_preview
        request, key = object(), ('preview-test',)
        self.app._preview_request = request
        self.app._finish_preview((self.client, object(), key, decode_preview(sample_header()), None))
        self.assertIsNone(self.app._preview_image)
        self.app._finish_preview((self.client, request, key, decode_preview(sample_header()), None))
        self.assertEqual(self.app._preview_image.width(), 290)
        self.assertEqual(self.app._preview_image.get(0, 0), (255, 0, 0))


if __name__ == '__main__':
    unittest.main()
