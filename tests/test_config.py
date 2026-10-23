import tempfile
import unittest
from pathlib import Path

from marsdesk.config import AppSettings, SettingsStore


class SettingsStoreTests(unittest.TestCase):
    def test_round_trip_does_not_restore_auto_upload_enabled(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SettingsStore(Path(directory) / "settings.json")
            store.save(AppSettings("192.168.20.19", directory, auto_send=True, include_existing=True))
            loaded = store.load()
            self.assertEqual(loaded.printer_ip, "192.168.20.19")
            self.assertEqual(loaded.watch_folder, directory)
            self.assertTrue(loaded.include_existing)
            self.assertFalse(loaded.auto_send)


if __name__ == "__main__":
    unittest.main()
