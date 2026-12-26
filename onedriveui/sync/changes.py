"""What was moved, renamed or deleted in the OneDrive folder.

rclone does not tell. Its mount reports a moved file under its old name only, and
says nothing at all about folders and deletions unless it logs every single read.
The kernel does: inotify works on a FUSE mount for everything done on this
computer, and pairs both ends of a move.

It watches directories, not trees, and listing the whole drive to watch it would
cost a request per folder. So the watched ones are the top two levels and every
folder the file manager shows (the Nautilus extension asks about its files), each
with the folders directly inside it. A change made elsewhere — in a terminal, deep
in a folder nobody opened — is not recorded, and neither is one made on another
device.

Programs save a file by writing a temporary one and renaming it over the original.
That is not something the user did, so names that look temporary are left out, and
so is a deletion that was followed by the same name appearing again.
"""

from __future__ import annotations

import ctypes
import logging
import os
import struct
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from PySide6.QtCore import QObject, QSocketNotifier, QTimer

from onedriveui.models import AccountInfo, ActivityVerb

log = logging.getLogger(__name__)

__all__ = ["Change", "ChangeWatcher", "is_temporary", "settle"]

_MOVED_FROM: Final = 0x40
_MOVED_TO: Final = 0x80
_CREATE: Final = 0x100
_DELETE: Final = 0x200
_UNMOUNT: Final = 0x2000
_OVERFLOW: Final = 0x4000
_IGNORED: Final = 0x8000
_ISDIR: Final = 0x40000000
_ONLYDIR: Final = 0x01000000
_MASK: Final = _MOVED_FROM | _MOVED_TO | _CREATE | _DELETE | _ONLYDIR
_EVENT = struct.Struct("iIII")

#: Changes are reported once this long passed without another, and no later than
#: the second number, so that deleting a folder is one change and not hundreds.
QUIET_MS: Final = 1500
LONGEST_S: Final = 20.0
#: The kernel's limit is per user and shared with every other program.
MAX_WATCHES: Final = 4096
#: A folder is looked at again when it is shown this long after the last time.
LOOK_AGAIN_S: Final = 60.0
#: A file that lived for less was a program's business.
SHORT_LIVED_S: Final = 30.0

_TEMP_SUFFIXES: Final = ("~", ".tmp", ".temp", ".part", ".partial", ".crdownload",
                         ".swp", ".swx", ".lock", ".bak")


def is_temporary(name: str) -> bool:
    """Whether a file name is one that programs use for their own files."""
    return name.startswith((".", "~$")) or name.lower().endswith(_TEMP_SUFFIXES)


@dataclass(frozen=True, slots=True)
class Change:
    """One change, with paths relative to the sync root."""

    verb: ActivityVerb
    path: str                   # where it is now, or where it was
    from_path: str = ""         # "" when that is not known
    is_dir: bool = False
    at: float = 0.0


def _parent(path: str) -> str:
    return path.rpartition("/")[0]


def _in_trash(path: str) -> bool:
    return path.split("/", 1)[0].startswith((".Trash", ".onedriveui-trash"))


def move(source: str, target: str, is_dir: bool, at: float) -> Change | None:
    """What a rename means to the user, or ``None`` when it means nothing."""
    if _in_trash(source):
        return None if _in_trash(target) else Change(
            ActivityVerb.RESTORED, target, "", is_dir, at)
    if _in_trash(target):
        return Change(ActivityVerb.DELETED, source, "", is_dir, at)
    if is_temporary(os.path.basename(source)) or is_temporary(
            os.path.basename(target)):
        return None
    same = _parent(source) == _parent(target)
    return Change(ActivityVerb.RENAMED if same else ActivityVerb.MOVED,
                  target, source, is_dir, at)


def settle(changes: Iterable[Change], appeared: dict[str, float]) -> list[Change]:
    """Drop what the rest of a burst makes redundant.

    Args:
        changes: The burst, in order.
        appeared: Path -> when a file of that name last appeared.
    """
    changes = list(changes)
    gone = {c.path for c in changes if c.verb is ActivityVerb.DELETED and c.is_dir}

    def inside_deleted(path: str) -> bool:
        while path := _parent(path):
            if path in gone:
                return True
        return False

    out = []
    for change in changes:
        if change.verb is ActivityVerb.DELETED:
            born = appeared.get(change.path)
            if born is not None and (born > change.at            # saved over
                                     or change.at - born < SHORT_LIVED_S):
                continue
            if inside_deleted(change.path):
                continue
        out.append(change)
    return out


class ChangeWatcher(QObject):
    """Watches the visited folders of one account's mount.

    Args:
        account: The account.
        report: Called with each :class:`Change`, on this thread.
        run: ``(work, done) -> None``: ``work`` on a worker, then ``done`` with its
            result on this thread. A mount that hangs must not take the UI along.
        parent: Qt parent.
    """

    def __init__(self, account: AccountInfo, *, report: Callable[[Change], Any],
                 run: Callable[[Callable, Callable], Any],
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.account = account
        self._root = str(Path(account.sync_root).expanduser())
        self._report = report
        self._run = run
        self._fd = -1
        self._notifier: QSocketNotifier | None = None
        self._libc: Any = None
        self._paths: dict[int, str] = {}            # watch -> directory
        self._looked: dict[str, float] = {}
        self._burst: list[Change] = []
        self._burst_began = 0.0
        self._leaving: dict[int, tuple[str, bool, float]] = {}      # by cookie
        self._appeared: dict[str, float] = {}
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(QUIET_MS)
        self._timer.timeout.connect(self.flush)

    # ── lifecycle ────────────────────────────────────────────────────────
    def start(self) -> bool:
        """Begin with the top two levels. Safe to call again after a remount."""
        if self._fd < 0:
            try:
                self._libc = ctypes.CDLL(None, use_errno=True)
                self._fd = self._libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            except (OSError, AttributeError):
                self._fd = -1
            if self._fd < 0:
                log.warning("no inotify; moves and deletions will not be recorded")
                return False
            self._notifier = QSocketNotifier(
                self._fd, QSocketNotifier.Type.Read, self)
            self._notifier.activated.connect(self._read)
        self._looked.clear()
        self.look_at("")
        return True

    def stop(self) -> None:
        self._timer.stop()
        if self._notifier is not None:
            self._notifier.setEnabled(False)
            self._notifier = None
        if self._fd >= 0:
            fd, self._fd = self._fd, -1
            os.close(fd)
        self._paths.clear()
        self._looked.clear()

    # ── what to watch ────────────────────────────────────────────────────
    def look_at(self, folder: str) -> None:
        """Watch a folder and those directly inside it. Cheap to repeat."""
        now = time.monotonic()
        if (self._fd < 0 or len(self._paths) >= MAX_WATCHES
                or now - self._looked.get(folder, -LOOK_AGAIN_S) < LOOK_AGAIN_S):
            return
        self._looked[folder] = now
        self._run(lambda: self._add(folder), self._added)

    def _add(self, folder: str) -> list[tuple[int, str]]:
        """On a worker. The folder was just listed by whoever is showing it."""
        full = os.path.join(self._root, folder)
        wanted = [folder]
        try:
            with os.scandir(full) as entries:
                wanted += [os.path.join(folder, entry.name) for entry in entries
                           if entry.is_dir(follow_symlinks=False)
                           and not entry.name.startswith(".")]
        except OSError:
            return []
        out = []
        for path in wanted[:MAX_WATCHES]:
            fd = self._fd
            if fd < 0:
                break
            watch = self._libc.inotify_add_watch(
                fd, os.fsencode(os.path.join(self._root, path)), _MASK)
            if watch >= 0:
                out.append((watch, path))
        return out

    def _added(self, watches: list[tuple[int, str]] | None) -> None:
        self._paths.update(watches or ())

    # ── what happened ────────────────────────────────────────────────────
    @property
    def watching(self) -> int:
        return len(self._paths)

    def _read(self, *_args: Any) -> None:
        while self._fd >= 0:
            try:
                data = os.read(self._fd, 1 << 16)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                log.debug("inotify read failed", exc_info=True)
                return
            at = 0
            while at + _EVENT.size <= len(data):
                watch, mask, cookie, length = _EVENT.unpack_from(data, at)
                at += _EVENT.size
                name = os.fsdecode(data[at:at + length].split(b"\0", 1)[0])
                at += length
                self._on_event(watch, mask, cookie, name)

    def _on_event(self, watch: int, mask: int, cookie: int, name: str) -> None:
        if mask & _OVERFLOW:
            log.info("too many changes at once; some were not recorded")
            return
        if mask & (_IGNORED | _UNMOUNT):
            self._looked.pop(self._paths.pop(watch, ""), None)
            return
        folder = self._paths.get(watch)
        if folder is None or not name:
            return
        path = f"{folder}/{name}" if folder else name
        is_dir, now = bool(mask & _ISDIR), time.time()
        if mask & _CREATE:
            self._appeared[path] = now
            if is_dir:
                self.look_at(path)
            return
        if mask & _MOVED_FROM:
            self._leaving[cookie] = (path, is_dir, now)
        elif mask & _MOVED_TO:
            source = self._leaving.pop(cookie, None)
            self._appeared[path] = now
            if source is None:
                # From a folder that is not watched.
                if not is_temporary(name) and not _in_trash(path):
                    self._note(Change(ActivityVerb.MOVED, path, "", is_dir, now))
                return
            if is_dir:
                self._renamed(source[0], path)
            self._note(move(source[0], path, is_dir, now))
        elif mask & _DELETE and not is_temporary(name) and not _in_trash(path):
            self._note(Change(ActivityVerb.DELETED, path, "", is_dir, now))
        self._wait()

    def _renamed(self, old: str, new: str) -> None:
        """A watch follows its directory; the path it stands for does not."""
        for watch, path in self._paths.items():
            if path == old or path.startswith(old + "/"):
                self._paths[watch] = new + path[len(old):]

    def _note(self, change: Change | None) -> None:
        if change is not None:
            if not self._burst:
                self._burst_began = time.monotonic()
            self._burst.append(change)
        self._wait()

    def _wait(self) -> None:
        if self._burst and time.monotonic() - self._burst_began > LONGEST_S:
            self.flush()
        else:
            self._timer.start()

    def flush(self) -> None:
        """Report the burst."""
        self._timer.stop()
        for path, is_dir, at in self._leaving.values():
            # To a folder that is not watched: only where it was is known.
            if not is_temporary(os.path.basename(path)) and not _in_trash(path):
                self._burst.append(Change(ActivityVerb.MOVED, "", path, is_dir, at))
        self._leaving.clear()
        burst, self._burst = self._burst, []
        for change in settle(burst, self._appeared):
            self._report(change)
        oldest = time.time() - 2 * SHORT_LIVED_S
        self._appeared = {path: at for path, at in self._appeared.items()
                          if at > oldest}
