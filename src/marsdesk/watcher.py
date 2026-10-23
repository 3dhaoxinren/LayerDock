"""Polling watcher for completed slices in a slicer output folder."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GooCandidate:
    path: Path
    size: int
    mtime_ns: int
    ctime_ns: int

    @property
    def signature(self) -> tuple[int, int, int]:
        return self.size, self.mtime_ns, self.ctime_ns


class GooFolderWatcher:
    """Detect non-empty .goo files after their size and timestamps settle."""

    def __init__(
        self,
        folder: Path,
        on_candidate: Callable[[GooCandidate], None],
        *,
        stable_seconds: float = 3.0,
        poll_seconds: float = 0.75,
        include_existing: bool = False,
        on_error: Callable[[str], None] | None = None,
        extensions: Callable[[], tuple[str, ...]] | None = None,
    ) -> None:
        self.folder = folder.expanduser().resolve()
        self.on_candidate = on_candidate
        self.stable_seconds = max(0.5, stable_seconds)
        self.poll_seconds = max(0.2, poll_seconds)
        self.include_existing = include_existing
        self.on_error = on_error
        self.extensions = extensions or (lambda: ('.goo',))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._observed: dict[Path, tuple[tuple[int, int, int], float, bool]] = {}

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        if not self.folder.is_dir():
            raise NotADirectoryError(self.folder)

        self._stop.clear()
        self._observed.clear()
        if not self.include_existing:
            for path in self._iter_candidates():
                signature = self._stat_signature(path)
                if signature is not None:
                    self._observed[path] = (signature, time.monotonic(), True)

        self._thread = threading.Thread(target=self._run, name="goo-folder-watcher", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _iter_candidates(self):
        try:
            entries = list(self.folder.iterdir())
        except OSError as exc:
            self._report(f"无法读取监视目录：{exc}")
            return []
        return [
            path for path in entries
            if path.suffix.lower() in self.extensions() and not path.is_symlink()
        ]

    @staticmethod
    def _stat_signature(path: Path) -> tuple[int, int, int] | None:
        try:
            info = path.stat()
        except OSError:
            return None
        if not path.is_file() or info.st_size <= 0:
            return None
        return info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def _run(self) -> None:
        while not self._stop.is_set():
            self._scan()
            self._stop.wait(self.poll_seconds)

    def _scan(self) -> None:
        now = time.monotonic()
        current = set(self._iter_candidates())
        for missing in self._observed.keys() - current:
            del self._observed[missing]

        for path in current:
            signature = self._stat_signature(path)
            if signature is None:
                self._observed.pop(path, None)
                continue

            previous = self._observed.get(path)
            if previous is None or previous[0] != signature:
                self._observed[path] = (signature, now, False)
                continue

            _, first_seen, emitted = previous
            if emitted or now - first_seen < self.stable_seconds:
                continue

            candidate = GooCandidate(path, *signature)
            self._observed[path] = (signature, first_seen, True)
            try:
                self.on_candidate(candidate)
            except Exception as exc:  # Keep the watcher alive if its consumer fails.
                logger.exception("Candidate callback failed for %s", path)
                self._report(f"处理文件失败：{path.name}：{exc}")

    def _report(self, message: str) -> None:
        if self.on_error:
            self.on_error(message)
        else:
            logger.warning(message)
