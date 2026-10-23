"""SMB file/session simulation plus real spawn-worker lifetime tests.

No SMB host is contacted. The file API tests use a temporary local directory;
the Windows session API is replaced by an explicit, stateful fake.
"""
import dataclasses
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from marsdesk.epax_smb import (CONNECT_TEMPORARY, ERROR_NOT_CONNECTED, EpaxSmbPrinterClient,
                               _SmbSession, _perform, _share, _validate_request)
from marsdesk.sdcp import PrinterInfo, SDCPError, SDCPUnsupportedError


class FakeNetwork:
    instances = []
    existing_code = ERROR_NOT_CONNECTED
    existing_name = "test-user"
    add_code = 0
    cancel_code = 0

    def __init__(self):
        self.added = []
        self.canceled = []
        self.instances.append(self)

    def existing_user(self, share):
        return self.existing_code, self.existing_name

    def add(self, share, username, password):
        self.added.append((share, username, password))
        return self.add_code

    def cancel(self, share):
        self.canceled.append(share)
        return self.cancel_code


def simulated_success_worker(channel):
    request = channel.recv()
    if request["action"] == "upload":
        channel.send({"event": "progress", "bytes_sent": request["size"], "total_bytes": request["size"]})
    channel.send({"event": "result"})
    channel.close()


def stalled_write_worker(channel):
    request = channel.recv()
    # This marker is a local test file, not a network location. If terminate
    # failed, a delayed write would appear after the adapter reported timeout.
    time.sleep(0.7)
    Path(request["marker"]).write_text("unexpected background write")
    channel.send({"event": "result"})
    channel.close()


class SmbFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.share = self.root / "emmc"
        self.share.mkdir()
        self.source = self.root / "model.ctb"
        self.source.write_bytes(b"slice" * 250000)
        FakeNetwork.instances.clear()
        FakeNetwork.existing_code = ERROR_NOT_CONNECTED
        FakeNetwork.existing_name = "test-user"
        FakeNetwork.add_code = FakeNetwork.cancel_code = 0
        self.network_patch = patch("marsdesk.epax_smb._WindowsNetwork", FakeNetwork)
        self.share_patch = patch("marsdesk.epax_smb._share", return_value=str(self.share))
        self.network_patch.start()
        self.share_patch.start()

    def tearDown(self):
        self.network_patch.stop()
        self.share_patch.stop()
        self.temp.cleanup()

    def request(self):
        stat = self.source.stat()
        return {"action": "upload", "ip": "127.0.0.1", "username": "test-user", "password": "sensitive-value",
                "source": str(self.source), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}

    def test_copy_exact_bytes_in_bounded_chunks_without_postcopy_commands(self):
        events = []
        request = self.request()
        _perform(request, events.append)
        self.assertEqual((self.share / self.source.name).read_bytes(), self.source.read_bytes())
        progress = [event for event in events if event["event"] == "progress"]
        self.assertEqual([event["bytes_sent"] for event in progress], [1048576, 1250000])
        self.assertEqual(FakeNetwork.instances[0].canceled, [str(self.share)])
        self.assertNotIn("sensitive-value", str(events))
        self.assertEqual(request["password"], "")
        self.assertEqual(CONNECT_TEMPORARY, 4)

    def test_existing_filename_is_preserved_and_session_released(self):
        target = self.share / self.source.name
        target.write_bytes(b"existing user file")
        with self.assertRaises(FileExistsError):
            _perform(self.request(), lambda _event: None)
        self.assertEqual(target.read_bytes(), b"existing user file")
        self.assertEqual(FakeNetwork.instances[0].canceled, [str(self.share)])

    def test_existing_same_user_session_is_never_canceled(self):
        FakeNetwork.existing_code = 0
        events = []
        _perform(self.request(), events.append)
        self.assertEqual(FakeNetwork.instances[0].canceled, [])
        self.assertEqual(events[0], {"event": "session", "owned": False})

    def test_conflicting_session_or_add_failure_does_not_cancel_existing_state(self):
        FakeNetwork.existing_code = 0
        FakeNetwork.existing_name = "another-user"
        with self.assertRaises(SDCPError):
            _perform(self.request(), lambda _event: None)
        self.assertFalse(FakeNetwork.instances[-1].added)
        self.assertFalse(FakeNetwork.instances[-1].canceled)
        FakeNetwork.existing_code = ERROR_NOT_CONNECTED
        for code in (85, 1219):
            FakeNetwork.add_code = code
            with self.subTest(code=code), self.assertRaises(SDCPError):
                _perform(self.request(), lambda _event: None)
            self.assertFalse(FakeNetwork.instances[-1].canceled)

    def test_missing_emmc_share_does_not_fall_back_to_host_root(self):
        self.share.rmdir()
        with self.assertRaisesRegex(SDCPError, "emmc"):
            _perform(self.request(), lambda _event: None)
        self.assertFalse((self.share / self.source.name).exists())
        self.assertEqual(FakeNetwork.instances[0].canceled, [str(self.share)])

    def test_changed_source_rejected_before_remote_file_creation(self):
        request = self.request()
        self.source.write_bytes(b"changed")
        with self.assertRaisesRegex(SDCPError, "变化"):
            _perform(request, lambda _event: None)
        self.assertFalse((self.share / self.source.name).exists())

    def test_midcopy_mutation_is_failure_and_partial_file_not_silently_removed(self):
        def mutate(event):
            if event["event"] == "progress":
                with self.source.open("ab") as source:
                    source.write(b"changed")
        with self.assertRaisesRegex(SDCPError, "变化"):
            _perform(self.request(), mutate)
        self.assertTrue((self.share / self.source.name).exists())
        self.assertEqual(FakeNetwork.instances[0].canceled, [str(self.share)])

    def test_short_write_is_not_success(self):
        original_open = Path.open
        class ShortWriter:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def write(self, chunk):
                return len(chunk) - 1
        def opening(path, mode="r", *args, **kwargs):
            if mode == "xb":
                return ShortWriter()
            return original_open(path, mode, *args, **kwargs)
        with patch.object(Path, "open", opening), self.assertRaisesRegex(SDCPError, "写入不完整"):
            _perform(self.request(), lambda _event: None)
        self.assertEqual(FakeNetwork.instances[0].canceled, [str(self.share)])


class SmbWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "model.ctb"
        self.path.write_bytes(b"slice")
        info = PrinterInfo("127.0.0.1", "board", "board", "EPAX-SMB",
                           {"SAMBA_NAME": "test-user", "SAMBA_PASSWORD": "test-password"}, {})
        self.progress = []
        self.client = EpaxSmbPrinterClient("127.0.0.1", "127.0.0.2", info=info,
                         on_transfer=lambda value, message: self.progress.append(value))

    def tearDown(self):
        self.client.disconnect()
        self.temp.cleanup()

    def test_real_spawn_pipe_probe_upload_and_child_exit(self):
        with patch("marsdesk.epax_smb._smb_worker", simulated_success_worker):
            self.client.connect(timeout=3)
            self.client.upload_file(self.path, timeout=3)
        self.assertTrue(self.client.connected)
        self.assertEqual(self.progress[-1], 1)
        self.assertIsNone(self.client._worker_process)
        self.assertEqual(self.client.latest_status, {})

    def test_hard_timeout_terminates_worker_before_any_delayed_write(self):
        marker = Path(self.temp.name) / "must-not-exist"
        request = {"action": "probe", "marker": str(marker)}
        started = time.monotonic()
        with patch("marsdesk.epax_smb._smb_worker", stalled_write_worker), self.assertRaisesRegex(SDCPError, "超时"):
            self.client._run_worker(request, time.monotonic() + 0.2)
        self.assertLess(time.monotonic() - started, 1.5)
        time.sleep(0.8)
        self.assertFalse(marker.exists())
        self.assertIsNone(self.client._worker_process)

    def test_public_requests_require_explicit_protocol_and_bounded_credentials(self):
        with self.assertRaises(SDCPError):
            _validate_request({"action": "probe", "ip": "127.0.0.1", "username": "user", "password": "x\x00y"})
        self.client.info = dataclasses.replace(self.client.info, protocol_version="CHITU-UDP")
        with self.assertRaises(SDCPUnsupportedError):
            self.client._request("probe")

    def test_disconnect_joins_worker_before_returning(self):
        marker = Path(self.temp.name) / "must-not-exist-after-disconnect"
        failures = []
        def execute():
            try:
                self.client._run_worker({"action": "probe", "marker": str(marker)}, time.monotonic() + 4)
            except SDCPError as exc:
                failures.append(exc)
        with patch("marsdesk.epax_smb._smb_worker", stalled_write_worker):
            thread = threading.Thread(target=execute)
            thread.start()
            deadline = time.monotonic() + 2
            while self.client._worker_process is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIsNotNone(self.client._worker_process)
            self.client.disconnect()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertTrue(failures)
        time.sleep(0.8)
        self.assertFalse(marker.exists())

    def test_unc_share_is_fixed_to_numeric_ip_and_emmc(self):
        self.assertEqual(_share("192.0.2.1"), "\\\\192.0.2.1\\emmc")
        for value in ("host.example", "127.0.0.1\\other", "http://127.0.0.1"):
            with self.assertRaises(ValueError):
                _share(value)


if __name__ == "__main__":
    unittest.main()
