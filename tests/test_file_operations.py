import base64
import unittest
from unittest.mock import patch

from marsdesk.terminal_files import (
    TerminalFilesError, change_terminal_file, rename_target, read_preview_header,
)
from marsdesk.goo_preview import PreviewError, decode_preview


def sample_header():
    data = bytearray(196608)
    data[4:12] = b'\x07\x00\x00\x00DLP\x00'
    data[27106:27108] = b'\r\n'
    data[195308:195310] = b'\r\n'
    data[27108:27114] = b'\xf8\x00\x07\xe0\x00\x1f'
    return bytes(data)


class GooPreviewTests(unittest.TestCase):
    def test_big_endian_red_green_blue_decoding(self):
        ppm = decode_preview(sample_header())
        self.assertTrue(ppm.startswith(b'P6\n290 290\n255\n'))
        self.assertEqual(ppm.split(b'\n', 3)[3][:9], b'\xff\x00\x00\x00\xff\x00\x00\x00\xff')

    def test_empty_truncated_unknown_or_bad_delimiter_is_unavailable(self):
        for data in [b'', sample_header()[:200], bytes(196608), sample_header()[:195309]]:
            with self.subTest(length=len(data)), self.assertRaises(PreviewError):
                decode_preview(data)

    def test_header_transfer_is_bounded_and_decoded(self):
        data = sample_header()
        response = b'\r\nMD_IMAGE_BEGIN\r\n' + base64.b64encode(data) + b'\r\nMD_IMAGE_END\r\n'
        entry = dict(Path='/media/mmcblk0p2/中文.goo', FileToken='12:34:1980-01-01:00:00:00:+0000')
        with patch('marsdesk.terminal_files._run_terminal_script', return_value=response) as run:
            self.assertEqual(read_preview_header('192.168.20.19', {}, entry), data)
        script = run.call_args.args[2]
        self.assertIn('bs=65536 count=3', script)
        self.assertNotIn('中文.goo', script)
        for bad in [b'', b'MD_IMAGE_BEGIN\r\n???\nMD_IMAGE_END']:
            with patch('marsdesk.terminal_files._run_terminal_script', return_value=bad), self.assertRaises(TerminalFilesError):
                read_preview_header('192.168.20.19', {}, entry)


class FileMutationTests(unittest.TestCase):
    def test_rename_accepts_chinese_and_normalizes_extension(self):
        self.assertEqual(rename_target('/media/mmcblk0p2/a.goo', '立方体 (2)'), '/media/mmcblk0p2/立方体 (2).goo')

    def test_rejects_paths_windows_invalid_names_empty_or_same_name(self):
        for name in ['', '../b.goo', 'folder/b.goo', '.hidden', 'a:bad', 'bad\nname', 'A.GOO', 'a' * 250]:
            with self.subTest(name=name), self.assertRaises(TerminalFilesError):
                rename_target('/media/mmcblk0p2/a.goo', name)

    def test_mutations_use_encoded_paths_and_protect_source_identity(self):
        path = '/media/mmcblk0p2/a;$(echo bad).goo'
        entry = dict(Path=path, FileToken='12:1:1980-01-01:00:00:00:+0000')
        with patch('marsdesk.terminal_files._run_terminal_script') as run:
            change_terminal_file('192.168.20.19', {}, entry, new_name='新文件.goo')
        script = run.call_args.args[2]
        self.assertNotIn('$(echo bad)', script)
        self.assertNotIn('新文件.goo', script)
        self.assertIn('readlink -f', script)
        self.assertIn('exit 11', script)
        self.assertIn('exit 12', script)
        self.assertIn('mv -nT --', script)
        self.assertTrue(run.call_args.kwargs['mutation'])
        with patch('marsdesk.terminal_files._run_terminal_script') as run:
            change_terminal_file('192.168.20.19', {}, entry)
        self.assertIn('rm -- "$slice"', run.call_args.args[2])
        self.assertNotIn('rm -r', run.call_args.args[2])

    def test_bad_paths_or_missing_identity_never_reach_terminal(self):
        for entry in [dict(Path='/etc/a.goo', FileToken='12'),
                      dict(Path='/media/mmcblk0p2/a.goo'),
                      dict(Path='/media/mmcblk0p2/a.goo', FileToken='$(id)')]:
            with patch('marsdesk.terminal_files._run_terminal_script') as run:
                with self.assertRaises(TerminalFilesError):
                    change_terminal_file('192.168.20.19', {}, entry)
                run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
