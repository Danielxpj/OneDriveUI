"""How far each folder's upload is.

The activity feed is about files, and copying a folder in raises a question about
the folder: is all of it in OneDrive yet? rclone has no answer — it knows the files
that are waiting (``vfs/queue``) and forgets each one as it finishes. So this keeps
the files it has seen waiting, by top folder, until all of them have arrived.

A file that left the queue has either arrived or is gone (deleted, or renamed while
it waited), and its sidecar tells which: rclone clears ``Dirty`` only once OneDrive
has the file. Leaving the queue is never taken as proof on its own.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Final

from PySide6.QtCore import QObject, QTimer, Signal

from onedriveui.errors import SafetyRefusal
from onedriveui.models import QueueItem, TransferInfo, UploadBatch
from onedriveui.rc import vfs
from onedriveui.rc.client import RC_FAILURES
from onedriveui.rc.vfs_cache import meta_path, read_sidecar

log = logging.getLogger(__name__)

__all__ = ["UploadTracker", "MIN_FILES"]

#: Fewer files than this are followed well enough one by one.
MIN_FILES: Final = 3
POLL_MS: Final = 1000
#: How long a finished folder stays on show, and how long after finishing more
#: files still count as the same copy.
KEEP_S: Final = 15 * 60
SAME_COPY_S: Final = 120


@dataclass(slots=True)
class _Batch:
    sizes: dict[str, int] = field(default_factory=dict)
    waiting: set[str] = field(default_factory=set)
    finished: float = 0.0


def common_folder(paths: Iterable[str]) -> str:
    """The deepest folder all of these files are in. "" is the sync folder."""
    folders = [path.split("/")[:-1] for path in paths]
    if not folders:
        return ""
    out = []
    for names in zip(*folders):
        if len(set(names)) > 1:
            break
        out.append(names[0])
    return "/".join(out)


class UploadTracker(QObject):
    """Follows the uploads of one account, folder by folder.

    Args:
        endpoint: ``() -> RcEndpoint | None`` for the mount's rc daemon.
        run: ``(work, done) -> None``: ``work`` on a worker, then ``done`` with its
            result on this thread.
        parent: Qt parent.
    """

    #: The folders to show, a tuple of :class:`~onedriveui.models.UploadBatch`.
    changed = Signal(object)
    #: Files that have just reached OneDrive, a list of paths in the sync folder.
    arrived = Signal(list)

    def __init__(self, *, endpoint: Callable[[], Any],
                 run: Callable[[Callable, Callable], Any],
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._endpoint = endpoint
        self._run = run
        self._info: Any = None
        self._batches: dict[str, _Batch] = {}
        self._moving: dict[str, int] = {}
        self._shown: tuple[UploadBatch, ...] = ()
        self._asking = False
        self._timer = QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self._poll)

    # ── inputs ───────────────────────────────────────────────────────────
    def on_vfs(self, info: Any) -> None:
        """The mount's counters. They say when there is something to follow."""
        self._info = info
        if info.uploads_queued or info.uploads_in_progress:
            if not self._timer.isActive() or self._timer.interval() != POLL_MS:
                self._timer.start(POLL_MS)
                self._poll()

    def on_transfers(self, transfers: list[TransferInfo]) -> None:
        """What is moving right now, for the bytes of files half way."""
        self._moving = {t.name: t.bytes for t in transfers if t.is_upload}

    def batches(self) -> tuple[UploadBatch, ...]:
        return self._shown

    def stop(self) -> None:
        self._timer.stop()

    # ── following ────────────────────────────────────────────────────────
    def _poll(self) -> None:
        endpoint, info = self._endpoint(), self._info
        if self._asking or endpoint is None or info is None:
            return
        self._asking = True
        waiting = {name for batch in self._batches.values()
                   for name in batch.waiting}
        self._run(lambda: self._ask(endpoint, info, waiting), self._answer)

    @staticmethod
    def _ask(endpoint: Any, info: Any, waiting: set[str]
             ) -> tuple[list[QueueItem], set[str], set[str]] | None:
        """On a worker: the queue, and which files arrived or are gone."""
        try:
            queue = vfs.queue(endpoint)
        except RC_FAILURES:
            return None
        arrived, gone = set(), set()
        for name in waiting - {item.name for item in queue}:
            try:
                sidecar = meta_path(info, name)
                meta = read_sidecar(sidecar)
                if meta:
                    if not meta.get("Dirty"):
                        arrived.add(name)
                elif not sidecar.exists():
                    gone.add(name)
            except (OSError, ValueError, SafetyRefusal):
                continue
        return queue, arrived, gone

    def _answer(self, result: Any) -> None:
        self._asking = False
        if result is not None:
            self.take(*result)
            if result[1]:
                self.arrived.emit(sorted(result[1]))

    def take(self, queue: list[QueueItem], arrived: set[str],
             gone: set[str]) -> None:
        """Apply one look at the queue."""
        now = time.monotonic()
        for item in queue:
            top = item.name.split("/", 1)[0] if "/" in item.name else ""
            batch = self._batches.get(top)
            if batch is None or (batch.finished
                                 and now - batch.finished > SAME_COPY_S):
                batch = self._batches[top] = _Batch()
            batch.finished = 0.0
            batch.sizes[item.name] = max(0, item.size)
            batch.waiting.add(item.name)
        for top, batch in list(self._batches.items()):
            batch.waiting -= arrived
            for name in gone & batch.waiting:
                batch.waiting.discard(name)
                batch.sizes.pop(name, None)
            if not batch.sizes or batch.finished and now - batch.finished > KEEP_S:
                del self._batches[top]
            elif not batch.waiting and not batch.finished:
                batch.finished = now
        # A finished folder is only waiting to be taken off again.
        self._timer.setInterval(
            POLL_MS if any(b.waiting for b in self._batches.values()) else 30_000)
        if not self._batches:
            self._timer.stop()
        self._show()

    def _show(self) -> None:
        shown = tuple(self._describe(batch) for batch in self._batches.values()
                      if len(batch.sizes) >= MIN_FILES)
        if shown != self._shown:
            self._shown = shown
            self.changed.emit(shown)

    def _describe(self, batch: _Batch) -> UploadBatch:
        there = sum(min(size, self._moving.get(name, 0)) if name in batch.waiting
                    else size for name, size in batch.sizes.items())
        return UploadBatch(
            folder=common_folder(batch.sizes), total=len(batch.sizes),
            done=len(batch.sizes) - len(batch.waiting),
            size=sum(batch.sizes.values()), bytes=there)
