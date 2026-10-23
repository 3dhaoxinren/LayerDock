import tempfile
import threading
import time
import unittest
from pathlib import Path

from marsdesk.watcher import GooFolderWatcher


class GooFolderWatcherTests(unittest.TestCase):
    def test_emits_only_stable_goo_and_reemits_after_change(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            candidate = folder / "plate.goo"
            candidate.write_bytes(b"first")
            (folder / "in-progress.tmp").write_bytes(b"x")
            emitted = []
            ready = threading.Event()

            def on_candidate(item):
                emitted.append((item.path.name, item.size))
                ready.set()

            watcher = GooFolderWatcher(
                folder,
                on_candidate,
                stable_seconds=0.5,
                poll_seconds=0.1,
                include_existing=False,
            )
            watcher.start()
            try:
                self.assertFalse(ready.wait(0.2))
                with candidate.open("ab") as stream:
                    stream.write(b"-complete")
                self.assertTrue(ready.wait(1.5))
                self.assertEqual(emitted, [("plate.goo", len(b"first-complete"))])

                ready.clear()
                with candidate.open("ab") as stream:
                    stream.write(b"-updated")
                self.assertTrue(ready.wait(1.5))
                self.assertEqual(len(emitted), 2)
            finally:
                watcher.stop()

    def test_existing_files_are_ignored_unless_requested(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "old.goo").write_bytes(b"existing")
            emitted = []
            watcher = GooFolderWatcher(
                folder,
                emitted.append,
                stable_seconds=0.5,
                poll_seconds=0.1,
                include_existing=False,
            )
            watcher.start()
            try:
                time.sleep(0.75)
                self.assertEqual(emitted, [])
            finally:
                watcher.stop()

    def test_existing_files_can_be_included_explicitly(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "old.goo").write_bytes(b"existing")
            ready = threading.Event()
            watcher = GooFolderWatcher(
                folder,
                lambda _item: ready.set(),
                stable_seconds=0.5,
                poll_seconds=0.1,
                include_existing=True,
            )
            watcher.start()
            try:
                self.assertTrue(ready.wait(1.5))
            finally:
                watcher.stop()


if __name__ == "__main__":
    unittest.main()
