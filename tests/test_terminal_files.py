import base64
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from marsdesk.terminal_files import (
    TerminalFilesError, TerminalProfileStore, _parse_listing, _Terminal,
    list_terminal_files,
)


def listing(*items):
    rows = [b'MD_LIST_V1']
    for source, size, path in items:
        rows.append(b'MD_FILE|' + source.encode() + b'|' + str(size).encode()
                    + b'|' + base64.b64encode(path.encode('utf-8')))
    rows.append(b'MD_COUNT|' + str(len(items)).encode())
    return b'\r\n'.join(rows) + b'\r\n'


class TerminalListingTests(unittest.TestCase):
    def test_preserves_chinese_spaces_punctuation_and_zero_size(self):
        entries = _parse_listing(listing(
            ('local', 0, '/media/mmcblk0p2/立方体 (1).goo'),
            ('usb', 123, '/media/sda1/a;$(name).GOO'),
        ))
        self.assertEqual(len(entries), 2)
        local = next(entry for entry in entries if entry['Source'] == '内置存储')
        self.assertEqual(local['Filename'], '立方体 (1).goo')
        self.assertEqual(local['Size'], 0)
        self.assertTrue(all(entry['ReadOnly'] for entry in entries))

    def test_explicit_zero_count_is_empty(self):
        self.assertEqual(_parse_listing(listing()), [])

    def test_missing_partial_or_malformed_data_is_not_empty(self):
        samples = [b'', b'/root: ', b'MD_LIST_V1\r\n',
                   b'MD_LIST_V1\nMD_COUNT|1\n',
                   b'MD_LIST_V1\nMD_FILE|local|-1|xxx\nMD_COUNT|1\n',
                   b'MD_LIST_V1\nMD_FILE|local|1|???\nMD_COUNT|1\n']
        for sample in samples:
            with self.subTest(sample=sample), self.assertRaises(TerminalFilesError):
                _parse_listing(sample)

    def test_path_must_match_source_and_known_storage(self):
        for source, path in [
            ('local', '/etc/a.goo'), ('local', '/media/mmcblk0p2/../x.goo'),
            ('local', '/media/sda1/a.goo'), ('usb', '/media/mmcblk0p2/a.goo'),
            ('usb', '/media/other/a.goo'), ('local', '/media/mmcblk0p2/folder/a.goo'),
            ('local', '/media/mmcblk0p2/a.txt'),
        ]:
            with self.subTest(path=path), self.assertRaises(TerminalFilesError):
                _parse_listing(listing((source, 1, path)))

    def test_duplicate_paths_do_not_create_duplicate_rows(self):
        self.assertEqual(len(_parse_listing(listing(
            ('local', 1, '/media/mmcblk0p2/a.goo'),
            ('local', 1, '/media/mmcblk0p2/a.goo'),
        ))), 1)


class TelnetTests(unittest.TestCase):
    def test_handles_fragmented_negotiation_and_escaped_iac(self):
        sock = MagicMock()
        terminal = _Terminal(sock)
        for chunk in [b'abc\xff', b'\xfb', b'\x01d\xff\xffe\xff\xfa', b'\x18x\xff', b'\xf0fg']:
            terminal._feed(chunk)
        self.assertEqual(terminal.cooked, b'abcd\xffefg')
        self.assertEqual(terminal.raw, b'')
        sock.sendall.assert_called_once_with(b'\xff\xfe\x01')

    def test_partial_read_retains_next_response(self):
        sock = MagicMock()
        sock.recv.side_effect = [b'abc', b'ENDnext\n']
        terminal = _Terminal(sock)
        self.assertEqual(terminal.read_until(b'END'), b'abcEND')
        self.assertEqual(terminal.read_until(b'\n'), b'next\n')

    def test_close_and_oversize_fail(self):
        sock = MagicMock()
        sock.recv.return_value = b''
        with self.assertRaises(TerminalFilesError):
            _Terminal(sock).read_until(b'missing')
        with self.assertRaises(TerminalFilesError):
            _Terminal(sock)._feed(b'x' * (2 * 1024 * 1024 + 1))

    def test_authenticated_listing_and_fixed_command(self):
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.recv.return_value = (b'login:Password:\r\nMD_AUTH_auth\r\n'
                                 b'\r\nMD_BEGIN_begin\r\n' + listing(('local', 14, '/media/mmcblk0p2/中文.goo'))
                                 + b'\r\nMD_END_end:0\r\n')
        profile = dict(port=2323, username='root', password='test-only-secret')
        with patch('marsdesk.terminal_files.socket.create_connection', return_value=sock), \
             patch('marsdesk.terminal_files.secrets.token_hex', side_effect=['auth', 'begin', 'end']):
            entries = list_terminal_files('192.168.20.19', profile)
        self.assertEqual(entries[0]['Filename'], '中文.goo')
        commands = b''.join(call.args[0] for call in sock.sendall.call_args_list)
        self.assertNotIn('中文.goo'.encode(), commands)
        self.assertIn(b'ls -lind --full-time', commands)
        sock.__exit__.assert_called_once()

    def test_failed_login_or_network_timeout_never_returns_empty(self):
        profile = dict(port=2323, username='root', password='test-only-secret')
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.recv.side_effect = [b'login:', b'Password:', b'Login incorrect\r\nlogin:', socket.timeout()]
        with patch('marsdesk.terminal_files.socket.create_connection', return_value=sock):
            with self.assertRaises(TerminalFilesError) as error:
                list_terminal_files('192.168.20.19', profile)
        self.assertNotIn(profile['password'], str(error.exception))

    def test_public_target_rejected_before_connection(self):
        with patch('marsdesk.terminal_files.socket.create_connection') as connect:
            with self.assertRaises(TerminalFilesError):
                list_terminal_files('8.8.8.8', dict(port=2323, username='root', password='example'))
        connect.assert_not_called()


@unittest.skipUnless(os.name == 'nt', 'Windows DPAPI required')
class TerminalProfileTests(unittest.TestCase):
    def test_dpapi_round_trip_is_bound_to_printer_identity_and_has_no_plaintext(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'profiles.json'
            store = TerminalProfileStore(path)
            profile = dict(port=2323, username='root', password='test-only-local-secret')
            store.save('192.168.20.19', 'board-one', **profile)
            self.assertEqual(store.load('192.168.20.19', 'board-one'), profile)
            self.assertIsNone(store.load('192.168.20.19', 'board-two'))
            self.assertIsNone(store.load('192.168.20.20', 'board-one'))
            self.assertNotIn(profile['password'], path.read_text())
            sealed = next(iter(json.loads(path.read_text()).values()))
            self.assertNotIn(profile['password'].encode(), base64.b64decode(sealed))

    def test_corrupt_profile_is_a_read_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'profiles.json'
            path.write_text(json.dumps({'192.168.20.19/board': 'invalid'}))
            with self.assertRaises(TerminalFilesError):
                TerminalProfileStore(path).load('192.168.20.19', 'board')


if __name__ == '__main__':
    unittest.main()
