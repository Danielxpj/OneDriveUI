"""The Nautilus extension: emblems, a Status column, and a context submenu.

**This module may import the standard library and ``gi``. Nothing else.**

nautilus-python's loader ``dlopen``s the *system* ``libpython3.14.so.1.0`` and
runs this file inside Nautilus's own process. It does not see a virtualenv, it
does not see ``PYTHONPATH`` as set for our application, and it does not see the
``onedriveui`` package. An import of anything from it fails at load with **no
useful error at all** — Nautilus logs nothing, the extension simply never
appears, and every emblem silently stops working. A dedicated AST test enforces
this, because the failure mode gives you nothing to debug from.

Which means everything shared with the application — the wire protocol, the
emblem names, the action ids — is duplicated here as literals, and the tests
assert those literals still equal the ones in the package. Duplication with an
enforced equality is the only arrangement that survives the constraint.

Four more things about Nautilus that shape the code:

**Nothing here may wait.** Every hook runs on Nautilus's UI thread, and
``update_file_info`` runs once per file of a folder, back to back. It used to
ask the engine and wait up to 200 ms *for each one*, so whenever the engine was
busy a folder of a hundred files froze the window for twenty seconds. Now a hook
answers from memory and from rclone's sidecars, the engine is asked in batches
from the main loop, and a file is redrawn only if its answer turned out different.

**Threads do not run here.** Nautilus holds the interpreter lock between calls,
so a background thread only advances while a hook is itself waiting. Hence GLib
watches and timers, and not a worker. The one thread there is (see
:func:`_mtime_of`) exists precisely to be waited for, with a limit.

**The asynchronous protocol is unusable from Python.** ``update_file_info_full``
does get called, but with an ``OperationHandle`` that is null or left over from
another call, so a cancelled operation cannot be told from a live one; and it
handles a folder one file at a time. ``invalidate_extension_info()`` does the job.

**``get_background_items`` is called with an empty list.** Not with the folder,
not with ``None``: an empty list, on some versions with the folder as a separate
argument. Indexing ``files[0]`` there is the single most common way a Nautilus
Python extension crashes the file manager's menu.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import struct
import threading
import time
import zlib
from typing import Any

import gi

# Nautilus 50 ships the 4.1 typelib; earlier releases ship 4.0. Everything this
# file uses exists in both, so take whichever is installed, newest first.
for _api in ("4.1", "4.0"):
    try:
        gi.require_version("Nautilus", _api)
        break
    except ValueError:
        continue
else:
    raise ImportError("no Nautilus 4.x typelib found (need nautilus-python)")
from gi.repository import GLib, GObject, Nautilus  # noqa: E402

# ═════════════════════════════════════════════════════════════════════════════
# Duplicated constants
#
# These MUST equal their counterparts in the `onedriveui` package, and cannot
# import them (see the module docstring). `tests/test_nautilus_ext.py` asserts
# the equality, so a change on either side fails the suite rather than silently
# breaking emblems in a file manager nobody is testing.
# ═════════════════════════════════════════════════════════════════════════════

#: `paths.ipc_socket()`.
SOCKET_PATH = os.path.join(
    os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}",
    "onedriveui", "ipc.sock")

#: `paths.cache_roots_file()`.
CACHE_ROOTS_PATH = os.path.join(os.path.dirname(SOCKET_PATH), "cache-roots.json")

#: `platform.ipc.PROTOCOL_VERSION`.
PROTOCOL_VERSION = 1

#: `constants.NAUTILUS_IPC_TIMEOUT_MS`, in seconds: the most the mount may hold
#: the window. The engine may not hold it at all.
TIMEOUT_S = 0.2
#: How long nobody waits for the mount after it failed to answer in time.
STALL_S = 2.0

#: `models.FileState` -> the bare emblem stem, matching `icons.EMBLEM_FOR_STATE`.
#: Nautilus resolves `add_emblem("NAME")` as emblem-NAME -> NAME ->
#: emblem-NAME-symbolic -> NAME-symbolic, so the BARE stem is what goes in.
EMBLEM_FOR_STATE = {
    "online_only": "onedriveui-cloud",
    "local": "onedriveui-local",
    "pinned": "onedriveui-pinned",
    "partial": "onedriveui-syncing",
    "dirty": "onedriveui-syncing",
    "syncing": "onedriveui-syncing",
    "excluded": "onedriveui-excluded",
    "error": "onedriveui-error",
    "unknown": "",
}

#: The emblem of an online-only *file*. The engine reports a folder as
#: online-only too, so with one cloud for both nearly everything looked alike:
#: a file gets a hollow green check, and the cloud is left to folders.
ONLINE_FILE_EMBLEM = "onedriveui-online"

#: `strings.FILE_STATE_LABEL` — the Status column's text.
LABEL_FOR_STATE = {
    "online_only": "Available when online",
    "local": "Available on this device",
    "pinned": "Always available on this device",
    "partial": "Downloading…",
    "dirty": "Uploading…",
    "syncing": "Syncing…",
    "excluded": "Not syncing",
    "error": "Sync problem",
    "unknown": "",
}

#: The context submenu, as `(action id, label)`. The ids are
#: `models.RecoveryAction` values, so the server dispatches them through
#: `Supervisor.do()` exactly like the tray menu.
MENU_ITEMS = (
    ("pin", "Always keep on this device"),
    ("open_web", "View online"),
    ("stop_syncing_item", "Stop syncing this item"),
)
#: Takes the place of ``pin`` when everything selected is already kept.
UNPIN_ITEM = ("unpin", "Don't keep on this device")
#: What the menu says, greyed out, when nobody would carry an action out.
NOT_RUNNING_LABEL = "OneDrive is not running"

#: Directly in the context menu rather than in the submenu, where nobody found it.
FREE_ITEM = ("free_up_space", "Free up space")
#: The states of a file that has something to free. A folder is always offered it:
#: its own state says nothing about what is inside.
FREEABLE = ("local", "pinned", "partial")

#: How old an answer may be before a redraw asks again. The old one is shown
#: meanwhile.
STATE_TTL_S = 5.0
#: When to ask again about items an action was started on.
REFRESH_AFTER_MS = (1500, 6000, 20000)

#: Paths per request. `sync.filestate.LIVE_MAX`: up to this many the engine looks
#: at the disk; beyond it, at an index that can be hours old.
BATCH_MAX = 32
#: How long to gather paths before asking. A folder arrives in one burst.
GATHER_MS = 30
#: The engine announces every change of state, and often several in a row.
SETTLE_MS = 300
#: Between two attempts to reach an engine that is not there.
RECONNECT_S = 5
#: States that end by themselves. They are asked about again until they do, or
#: until `POLL_TRIES` answers in a row were the same.
PASSING = ("unknown", "partial", "dirty", "syncing")
POLL_S = 3
POLL_TRIES = 20
#: Remembered files, after which those Nautilus let go of are forgotten.
ITEMS_MAX = 20000

COLUMN_NAME = "OneDriveUI::status"
COLUMN_ATTRIBUTE = "onedriveui_status"
COLUMN_LABEL = "Status"


class Link:
    """The connection to the engine: one, kept open, and never waited for.

    Reading and writing happen when GLib says the socket is ready. Keeping it open
    is also what lets the engine say that something changed.
    """

    def __init__(self, on_open: Any, on_states: Any, on_invalidate: Any,
                 path: str = SOCKET_PATH) -> None:
        self.path = path
        #: A ``state`` request is waiting for its reply. One at a time, so a busy
        #: engine never finds a queue of them.
        self.busy = False
        self._on_open = on_open
        self._on_states = on_states
        self._on_invalidate = on_invalidate
        self._sock: socket.socket | None = None
        self._in = bytearray()
        self._out = bytearray()
        self._watches: list[int] = []
        self._writing = False
        self._retry = 0

    @property
    def is_open(self) -> bool:
        return self._sock is not None

    def open(self) -> bool:
        """Connect if needed. Immediate either way: it is a local socket."""
        if self._sock is not None:
            return True
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.setblocking(False)
        try:
            sock.connect(self.path)
        except OSError:                 # not running, or too busy to accept
            sock.close()
            if not self._retry:
                self._retry = GLib.timeout_add_seconds(RECONNECT_S, self._again)
            return False
        self._sock = sock
        self._watches = [GLib.io_add_watch(
            sock.fileno(), GLib.PRIORITY_DEFAULT_IDLE,
            GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self._readable)]
        self._send({"op": "hello", "v": PROTOCOL_VERSION})
        return self._sock is not None

    def _again(self) -> bool:
        self._retry = 0
        self.open()
        return False

    def ask(self, paths: list[str]) -> None:
        """Ask for states. The answer goes to ``on_states``."""
        self.busy = True
        self._send({"op": "state", "v": PROTOCOL_VERSION, "paths": paths})

    def do(self, action: str, paths: list[str]) -> bool:
        """Hand an action over. ``False`` when there is nobody to take it."""
        if not self.open():
            return False
        self._send({"op": "do", "v": PROTOCOL_VERSION,
                    "action": action, "paths": paths})
        return self.is_open

    def close(self) -> None:
        """Forget the connection, and try again in a while."""
        for watch in self._watches:
            GLib.source_remove(watch)
        self._watches = []
        if self._sock is not None:
            self._sock.close()
            self._sock = None
        self._in.clear()
        self._out.clear()
        self.busy = self._writing = False
        if not self._retry:
            self._retry = GLib.timeout_add_seconds(RECONNECT_S, self._again)

    def _send(self, frame: dict) -> None:
        self._out += json.dumps(frame).encode("utf-8") + b"\n"
        if not self._writing and not self._flush():
            self._writing = True
            self._watches.append(GLib.io_add_watch(
                self._sock.fileno(), GLib.PRIORITY_DEFAULT_IDLE,
                GLib.IO_OUT, self._writable))

    def _flush(self) -> bool:
        """Write what fits. ``False`` when some is left for later."""
        try:
            while self._out:
                del self._out[:self._sock.send(self._out)]
        except BlockingIOError:
            return False
        except OSError:
            self.close()
        return True

    def _writable(self, *_args: Any) -> bool:
        if not self._flush():
            return True
        if self._writing:               # not closed meanwhile
            self._writing = False
            self._watches.pop()
        return False

    def _readable(self, *_args: Any) -> bool:
        try:
            chunk = self._sock.recv(1 << 18)
        except BlockingIOError:
            return True
        except OSError:
            chunk = b""
        if not chunk:
            self.close()
            return True                 # `close` already removed this watch
        self._in += chunk
        *lines, rest = bytes(self._in).split(b"\n")
        self._in[:] = rest
        for line in lines:
            try:
                self._frame(json.loads(line))
            except Exception:  # noqa: BLE001 - one bad frame, not the connection
                pass
        return True

    def _frame(self, frame: Any) -> None:
        op = frame.get("op")
        if op == "invalidate":
            self._on_invalidate([p for p in frame.get("paths") or []
                                 if isinstance(p, str)])
        elif op == "hello":
            self._on_open(str(frame.get("root") or ""))
        elif op == "state":
            self.busy = False
            self._on_states(frame.get("states") or {})
        elif op == "error":
            self.busy = False
            self._on_states({})


# ═════════════════════════════════════════════════════════════════════════════
# Thumbnails
#
# Nautilus takes the mount for a local disk, so it reads every picture and video
# of a folder to draw it, and reading is what downloads a file. The freedesktop
# thumbnail specification has an answer: a file with a *failure mark* for its
# current mtime is not tried again. So online-only files get one, and lose it once
# they are on this disk. A thumbnail that already exists is shown regardless.
#
# This looks at rclone's sidecars directly. Asking the engine would not do: while
# it is busy or closed there is no answer, and the folder would be downloaded.
# ═════════════════════════════════════════════════════════════════════════════

FAIL_DIR = os.path.join(GLib.get_user_cache_dir(), "thumbnails", "fail",
                        "gnome-thumbnail-factory")
#: Tells our marks from those of files that really cannot be drawn.
MARK_SOFTWARE = b"OneDriveUI"

_roots: dict[str, str] = {}
_roots_stamp: tuple | None = None
_roots_seen = 0.0


def _cache_roots() -> dict[str, str]:
    """``{sync root: vfsMeta directory}``, read again only when it changed.

    Looked at once a second: it is needed several times for every file drawn.
    """
    global _roots, _roots_seen, _roots_stamp
    now = time.monotonic()
    if _roots_seen and now - _roots_seen < 1.0:
        return _roots
    _roots_seen = now
    try:
        info = os.stat(CACHE_ROOTS_PATH)
        stamp = (info.st_mtime_ns, info.st_ino)
        if stamp != _roots_stamp:
            with open(CACHE_ROOTS_PATH, encoding="utf-8") as handle:
                loaded = json.load(handle)
            _roots = loaded if isinstance(loaded, dict) else {}
            _roots_stamp = stamp
    except (OSError, ValueError):
        pass                            # the last answer is still the best one
    return _roots


def _sidecar_for(path: str) -> str:
    """Where rclone describes its copy of a file, or ``""`` outside a mount."""
    for root, meta in _cache_roots().items():
        if path.startswith(root + "/"):
            return os.path.join(meta, path[len(root) + 1:])
    return ""


def _on_disk(sidecar: str) -> str | None:
    """What the sidecar says of a file, as a state. ``None``: cannot be told now.

    The same rules as `rc.vfs_cache.classify`.
    """
    try:
        with open(sidecar, "rb") as handle:
            meta = json.load(handle)
        if meta.get("Dirty"):
            return "dirty"
        size, ranges = int(meta["Size"]), meta.get("Rs") or []
        if size == 0:
            return "local"
        if not ranges:
            return "online_only"
        if (len(ranges) == 1 and ranges[0]["Pos"] == 0
                and ranges[0]["Size"] >= size):
            return "local"
        return "partial"
    except (FileNotFoundError, NotADirectoryError):
        return "online_only"
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None                     # rclone is rewriting it


#: The last `stat` handed to a thread, and until when not to try another.
_prober: threading.Thread | None = None
_stalled_until = 0.0


def _mtime_of(path: str) -> int | None:
    """A file's mtime, or ``None`` if the mount does not answer in time.

    The only question asked of the mount itself, and a mount can take as long as
    the network does. After one timeout nobody waits again for a while, so a
    stalled mount costs the window one short pause and not one per file.
    """
    global _prober, _stalled_until
    if time.monotonic() < _stalled_until:
        return None
    if _prober is not None:
        _prober.join(0.01)              # lets a finished one actually finish
        if _prober.is_alive():
            _stalled_until = time.monotonic() + STALL_S
            return None
    found: list[int] = []

    def probe() -> None:
        try:
            found.append(int(os.stat(path).st_mtime))
        except OSError:
            found.append(-1)

    _prober = threading.Thread(target=probe, daemon=True)
    _prober.start()
    _prober.join(TIMEOUT_S)
    if not found:
        _stalled_until = time.monotonic() + STALL_S
        return None
    _prober = None
    return found[0]


def _mark_png(uri: str, mtime: int) -> bytes:
    """A failure mark: one transparent pixel and the two keys that identify it."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
            + chunk(b"tEXt", b"Software\0" + MARK_SOFTWARE)
            + chunk(b"tEXt", b"Thumb::URI\0" + uri.encode("ascii", "replace"))
            + chunk(b"tEXt", b"Thumb::MTime\0" + str(mtime).encode())
            + chunk(b"IDAT", zlib.compress(b"\0" * 5))
            + chunk(b"IEND", b""))


def _keep_from_downloading(uri: str, path: str, state: str | None) -> bool:
    """Mark an online-only file, or take our mark off one that has arrived.

    Called before Nautilus gets to the file's thumbnail.

    Returns:
        ``False`` when the mount did not answer, so it has to be tried again.
    """
    if state is None:
        return True
    mark = os.path.join(
        FAIL_DIR, hashlib.md5(uri.encode(), usedforsecurity=False).hexdigest() + ".png")
    try:
        with open(mark, "rb") as handle:
            found = handle.read(4096)
    except OSError:
        found = b""
    if state in ("local", "dirty"):
        if MARK_SOFTWARE in found:
            os.unlink(mark)
        return True
    mtime = _mtime_of(path)
    if mtime is None:
        return False
    if mtime < 0:
        return True                     # it is gone
    wanted = _mark_png(uri, mtime)
    if found == wanted:
        return True
    os.makedirs(FAIL_DIR, mode=0o700, exist_ok=True)
    partial = f"{mark}.{os.getpid()}"
    with open(partial, "wb") as handle:
        handle.write(wanted)
    os.chmod(partial, 0o600)
    os.replace(partial, mark)
    return True


def _path_of(file: Any) -> str:
    """A file's local path, or ``""`` for anything not on this machine."""
    try:
        if file.get_uri_scheme() != "file":
            return ""
        return file.get_location().get_path() or ""
    except Exception:  # noqa: BLE001 - Nautilus must never see a traceback
        return ""


def _emblem_for(file: Any, state: str) -> str:
    """The emblem stem for one item, or ``""`` for none."""
    if state == "online_only":
        try:
            if not file.is_directory():
                return ONLINE_FILE_EMBLEM
        except Exception:  # noqa: BLE001 - Nautilus must never see a traceback
            pass
    return EMBLEM_FOR_STATE.get(state, "")


def _merged(engine: str, disk: str | None) -> str:
    """One state out of what the engine said and what is on the disk.

    The sidecar was read just now, so it decides what is on this device. Only the
    engine knows what is kept, excluded, failing or on its way.
    """
    if disk is None:
        return engine
    if engine in ("unknown", "online_only", "local", "partial"):
        return disk
    if engine == "pinned" and disk != "local":
        return disk
    return engine


def _within(path: str, tops: set[str]) -> bool:
    """Whether a path is one of `tops` or inside one, however many there are."""
    while path and path != "/":
        if path in tops:
            return True
        path = path.rpartition("/")[0]
    return False


class Item:
    """What is known of one file that Nautilus has shown."""

    __slots__ = ("uri", "sidecar", "engine", "shown", "asked", "marked",
                 "marked_as", "tries")

    def __init__(self, uri: str, sidecar: str) -> None:
        self.uri = uri
        #: Empty for a folder, whose state only the engine knows.
        self.sidecar = sidecar
        self.engine = "unknown"
        #: The state it was last drawn with.
        self.shown = ""
        self.asked = 0.0
        #: When its thumbnail was last seen to, and in which state it was.
        self.marked = 0.0
        self.marked_as: str | None = None
        self.tries = 0

    def on_disk(self) -> str | None:
        return _on_disk(self.sidecar) if self.sidecar else None


class OneDriveUIProvider(GObject.GObject,
                         Nautilus.InfoProvider,
                         Nautilus.ColumnProvider,
                         Nautilus.MenuProvider):
    """Emblems, the Status column and the context submenu.

    One class implementing three interfaces, because Nautilus instantiates each
    provider separately and three objects would mean three connections and three
    caches of the same data.
    """

    def __init__(self):
        GObject.GObject.__init__(self)
        #: Absolute path -> what is known of it.
        self._items: dict[str, Item] = {}
        self._items_max = ITEMS_MAX
        #: Paths to ask about, the most recent last.
        self._want: dict[str, None] = {}
        #: Paths said to have changed, themselves or something inside.
        self._stale: set[str] = set()
        #: Files whose thumbnail could not be held back yet.
        self._unmarked: dict[str, None] = {}
        #: Files seen before knowing where OneDrive is.
        self._unplaced: dict[str, None] = {}
        #: The root the engine announced; `_cache_roots` appears after a scan.
        self._root = ""
        #: Name -> the timer that will call it.
        self._timers: dict[str, int] = {}
        # Connects on first use: Nautilus may create providers it never calls.
        self._link = Link(self._opened, self._answered, self._changed)

    def _later(self, name: str, delay_ms: int, call: Any) -> None:
        """Run `call` once after a while, unless it is already going to."""
        if name in self._timers:
            return

        def run() -> bool:
            self._timers.pop(name, None)
            call()
            return False

        self._timers[name] = GLib.timeout_add(delay_ms, run)

    # ═════════════════════════════════════════════════════════════════════════
    # Which files are ours
    # ═════════════════════════════════════════════════════════════════════════

    def _root_of(self, path: str) -> str:
        """The OneDrive folder a path is in, or ``""``.

        Everything else on the machine is left alone: no question, no menu.
        """
        for root in (*_cache_roots(), self._root):
            if root and (path == root or path.startswith(root + "/")):
                return root
        return ""

    # ═════════════════════════════════════════════════════════════════════════
    # InfoProvider
    # ═════════════════════════════════════════════════════════════════════════

    def update_file_info(self, file: Any) -> None:
        """Attach an emblem and the Status value, with what is known right now.

        Called for every file of a folder in one go. Whatever is missing is asked
        for afterwards, and the file redrawn if the answer changes anything.
        """
        path = _path_of(file)
        if not path:
            return
        try:
            state = self._look(file, path)
        except Exception:  # noqa: BLE001 - Nautilus must never see a traceback
            state = "unknown"
        emblem = _emblem_for(file, state)
        if emblem:
            # The BARE stem: Nautilus builds a GThemedIcon trying
            # emblem-NAME -> NAME -> emblem-NAME-symbolic -> NAME-symbolic.
            file.add_emblem(emblem)
        file.add_string_attribute(COLUMN_ATTRIBUTE,
                                  LABEL_FOR_STATE.get(state, ""))

    def _look(self, file: Any, path: str) -> str:
        self._link.open()
        if not self._root_of(path):
            if not self._root and not _cache_roots() and len(self._unplaced) < ITEMS_MAX:
                self._unplaced[file.get_uri()] = None
            return "unknown"

        item = self._items.get(path)
        if item is None:
            if len(self._items) >= self._items_max:
                self._forget_closed()
            item = self._items[path] = Item(file.get_uri(), "")
        now = time.monotonic()
        # Looked up each time: the roots may not have been known the first one.
        item.sidecar = "" if file.is_directory() else _sidecar_for(path)
        disk = item.on_disk()
        if disk is not None and (disk != item.marked_as
                                 or now - item.marked >= STATE_TTL_S):
            self._mark(path, item, disk)
        item.shown = _merged(item.engine, disk)
        if now - item.asked >= STATE_TTL_S:
            self._ask([path])
        return item.shown

    def _mark(self, path: str, item: Item, disk: str | None) -> None:
        try:
            if _keep_from_downloading(item.uri, path, disk):
                item.marked, item.marked_as = time.monotonic(), disk
                self._unmarked.pop(path, None)
                return
        except OSError:
            self._unmarked.pop(path, None)
            return
        self._unmarked[path] = None
        self._later("mark", int(STALL_S * 1000) + 100, self._mark_missed)

    def _mark_missed(self) -> None:
        """Try again the files the mount had no answer for."""
        for path in list(self._unmarked):
            item = self._items.get(path)
            if item is None:
                del self._unmarked[path]
                continue
            self._mark(path, item, item.on_disk())
            if path in self._unmarked:
                break                   # still stalled; `_mark` set the timer

    def _forget_closed(self) -> None:
        """Drop the files Nautilus no longer has."""
        for path, item in list(self._items.items()):
            if Nautilus.FileInfo.lookup_for_uri(item.uri) is None:
                del self._items[path]
        self._items_max = max(ITEMS_MAX, 2 * len(self._items))

    # ═════════════════════════════════════════════════════════════════════════
    # Asking the engine
    # ═════════════════════════════════════════════════════════════════════════

    def _ask(self, paths: Any) -> None:
        """Ask about these soon, together. Without an engine, not at all:
        `_opened` asks about everything once there is one."""
        if not self._link.is_open:
            return
        for path in paths:
            self._want.pop(path, None)
            self._want[path] = None
        if self._want and not self._link.busy:
            self._later("ask", GATHER_MS, self._ask_now)

    def _ask_now(self) -> None:
        if self._link.busy or not self._link.is_open:
            return
        batch: list[str] = []
        while self._want and len(batch) < BATCH_MAX:
            path = self._want.popitem()[0]      # the folder on screen first
            item = self._items.get(path)
            if item is not None:
                item.asked = time.monotonic()
                batch.append(path)
        if batch:
            self._link.ask(batch)

    def _opened(self, root: str) -> None:
        self._root = root
        for uri in self._unplaced:
            file = Nautilus.FileInfo.lookup_for_uri(uri)
            if file is not None and self._root_of(_path_of(file)):
                file.invalidate_extension_info()
        self._unplaced.clear()
        self._want.clear()
        self._changed(["/"])

    def _answered(self, states: dict) -> None:
        """Take a batch in, and redraw only what it changed."""
        for path, engine in states.items():
            item = self._items.get(path)
            if item is None:
                continue
            if engine != "unknown":     # "unknown" is no news, not news
                item.engine = engine
            state = _merged(item.engine, item.on_disk())
            if state != item.shown:
                item.tries = 0
                file = Nautilus.FileInfo.lookup_for_uri(item.uri)
                if file is None:
                    del self._items[path]
                    continue
                file.invalidate_extension_info()
            if state in PASSING and item.tries < POLL_TRIES:
                self._later("poll", POLL_S * 1000, self._poll)
        if self._want:
            self._later("ask", 0, self._ask_now)

    def _poll(self) -> None:
        """Ask again about what is on its way to another state."""
        passing = [(path, item) for path, item in self._items.items()
                   if item.shown in PASSING and item.tries < POLL_TRIES]
        paths = []
        for path, item in passing[-2 * BATCH_MAX:]:
            if Nautilus.FileInfo.lookup_for_uri(item.uri) is None:
                del self._items[path]
                continue
            item.tries += 1
            paths.append(path)
        self._ask(paths)

    def _changed(self, paths: list[str]) -> None:
        """Something about these, or inside them, is not what it was."""
        self._stale.update(paths)
        self._later("stale", SETTLE_MS, self._ask_stale)

    def _ask_stale(self) -> None:
        stale, self._stale = self._stale, set()
        everything = "/" in stale
        found = []
        for path, item in list(self._items.items()):
            if not everything and not _within(path, stale):
                continue
            if Nautilus.FileInfo.lookup_for_uri(item.uri) is None:
                del self._items[path]           # Nautilus let go of it
                continue
            item.tries = 0
            found.append(path)
        self._ask(found)

    # ═════════════════════════════════════════════════════════════════════════
    # ColumnProvider
    # ═════════════════════════════════════════════════════════════════════════

    def get_columns(self) -> tuple:
        """The Status column, matching Explorer's."""
        return (Nautilus.Column(
            name=COLUMN_NAME,
            attribute=COLUMN_ATTRIBUTE,
            label=COLUMN_LABEL,
            description="Whether this item is available on this device"),)

    # ═════════════════════════════════════════════════════════════════════════
    # MenuProvider
    # ═════════════════════════════════════════════════════════════════════════

    def get_file_items(self, *args: Any) -> tuple:
        """The menu for a selection. Called every time the selection changes.

        The signature is deliberately ``*args``: Nautilus 4 passes ``(files)``
        and Nautilus 3 passed ``(window, files)``. Declaring the wrong arity
        makes the menu silently not appear, which is indistinguishable from the
        extension not being installed.
        """
        try:
            return self._menu((args[-1] if args else None) or [])
        except Exception:  # noqa: BLE001 - Nautilus must never see a traceback
            return ()

    def get_background_items(self, *args: Any) -> tuple:
        """The menu for the folder background.

        Some versions pass **an empty list** and not the folder. Indexing
        ``files[0]`` here is the single most common way a Nautilus Python
        extension takes the file manager's menu down with it.
        """
        folder = args[-1] if args else None
        if folder is None or isinstance(folder, (list, tuple)):
            return ()
        return self.get_file_items([folder])

    def _menu(self, files: Any) -> tuple:
        chosen = []
        for file in files:
            path = _path_of(file)
            root = self._root_of(path) if path else ""
            if not root:
                return ()               # OneDrive has no say in this selection
            chosen.append((path, root, file.is_directory()))
        if not chosen:
            return ()
        if not self._link.open():
            return (Nautilus.MenuItem(name="OneDriveUI::menu",
                                      label=NOT_RUNNING_LABEL, sensitive=False),)

        states = {path: self._items[path].shown if path in self._items else "unknown"
                  for path, _root, _is_dir in chosen}
        paths = list(states)
        whole = any(path == root for path, root, _is_dir in chosen)
        freeable = [path for path, _root, is_dir in chosen
                    if is_dir or states[path] in FREEABLE]
        entries = []
        for action, label in MENU_ITEMS:
            if action == "pin" and all(s == "pinned" for s in states.values()):
                action, label = UNPIN_ITEM
            if action == "stop_syncing_item" and whole:
                continue                # that would be all of OneDrive
            entries.append(self._item(action, label, paths))

        top = Nautilus.MenuItem(name="OneDriveUI::menu", label="OneDrive",
                                tip="OneDrive actions")
        submenu = Nautilus.Menu()
        top.set_submenu(submenu)
        for entry in entries:
            submenu.append_item(entry)
        if not freeable:
            return (top,)
        return (self._item(*FREE_ITEM, freeable), top)

    def _item(self, action: str, label: str, paths: list[str]) -> Any:
        item = Nautilus.MenuItem(name=f"OneDriveUI::{action}", label=label)
        item.connect("activate", self._on_activate, action, paths)
        return item

    def _on_activate(self, _item: Any, action: str, paths: list[str]) -> None:
        """Hand the action to the engine, which runs it through ``do()``.

        Nothing is performed here. The extension has no guards, no database and
        no knowledge of invariants; it is a menu, and the one place that decides
        whether an action is safe is the Supervisor.
        """
        if self._link.do(action, paths):
            for delay in REFRESH_AFTER_MS:
                GLib.timeout_add(delay, self._look_again, paths)

    def _look_again(self, paths: list[str]) -> bool:
        self._changed(paths)
        return False                    # once
