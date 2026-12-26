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

Three more things about Nautilus that shape the code:

**``update_file_info`` is synchronous.** The asynchronous protocol needs a
``Nautilus.OperationHandle``, which **cannot be constructed from Python**, so
returning ``IN_PROGRESS`` and completing later is not available. This runs on
Nautilus's UI thread, for every visible file, and it must answer immediately —
so it answers from an in-memory dict and says ``unknown`` when it does not know
yet, rather than blocking to find out.

**The module is imported twice per launch cycle.** Nautilus loads extension
modules once to enumerate them and again to instantiate them, so anything with a
side effect — opening the socket, starting a thread — is guarded, or the second
import fights the first for the same file descriptor.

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

#: `constants.NAUTILUS_IPC_TIMEOUT_MS`, in seconds. Nautilus's UI thread is
#: blocked for the duration, so this is a ceiling on how long the file manager
#: can be made to stutter — not a target.
TIMEOUT_S = 0.2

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

#: Directly in the context menu rather than in the submenu, where nobody found it.
FREE_ITEM = ("free_up_space", "Free up space")
#: The states of a file that has something to free. A folder is always offered it:
#: its own state says nothing about what is inside.
FREEABLE = ("local", "pinned", "partial")

#: How long a state is believed. The engine has no way to call this process, so a
#: file that was freed or downloaded would otherwise keep its old emblem for good.
STATE_TTL_S = 5.0
#: When to ask again about items an action was started on.
REFRESH_AFTER_MS = (1500, 6000)

COLUMN_NAME = "OneDriveUI::status"
COLUMN_ATTRIBUTE = "onedriveui_status"
COLUMN_LABEL = "Status"

#: Guards the double import. Module-level state is per-interpreter, and Nautilus
#: imports this file twice per launch cycle — once to enumerate the providers and
#: once to instantiate them. Without this the second import races the first for
#: the same socket.
_CLIENT_LOCK = threading.Lock()
_CLIENT: "IpcClient | None" = None


class IpcClient:
    """A short-lived newline-delimited-JSON client for the engine's socket.

    One connection per request rather than a persistent one, deliberately. A
    persistent socket inside Nautilus would need a reconnect strategy, a
    keepalive and a thread, and would hold a file descriptor open for the life
    of a file manager that may run for weeks. A connect costs microseconds on a
    unix socket, and if the engine is not running the connect fails immediately
    — which is exactly the answer we want.
    """

    #: Called with the paths named by an ``invalidate`` push. Set by the
    #: provider, which owns the cache those paths live in.
    on_invalidate = None

    def __init__(self, path: str = SOCKET_PATH, timeout_s: float = TIMEOUT_S):
        self.path = path
        self.timeout_s = timeout_s

    def request(self, payload: dict) -> dict | None:
        """Send one frame and read one reply.

        Args:
            payload: The request.

        Returns:
            The reply, or ``None`` when the engine is not running, is too slow,
            or answered something unparseable. **Never raises**: this is called
            on Nautilus's UI thread, where an exception is a traceback in the
            file manager's log and a file with no emblem.
        """
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(self.timeout_s)
                sock.connect(self.path)
                sock.sendall(json.dumps(payload).encode("utf-8") + b"\n")
                return self._read_reply(sock)
        except (OSError, ValueError):
            return None

    def _read_reply(self, sock: socket.socket) -> dict | None:
        """Read frames until one is not an unsolicited push.

        The server pushes ``invalidate`` frames whenever badges go stale, and one
        can arrive between our request and its reply. Treating it as the answer
        would make every status lookup return nothing.
        """
        buffer = b""
        while len(buffer) < 4 * 1024 * 1024:
            try:
                chunk = sock.recv(65536)
            except OSError:
                return None
            if not chunk:
                return None
            buffer += chunk
            while b"\n" in buffer:
                line, _, buffer = buffer.partition(b"\n")
                if not line.strip():
                    continue
                try:
                    frame = json.loads(line.decode("utf-8"))
                except ValueError:
                    return None
                if not isinstance(frame, dict):
                    continue
                if frame.get("op") == "invalidate":
                    # Not noise to be skipped: this is the server telling us a
                    # badge is stale. Dropping it meant a file that finished
                    # uploading kept its syncing emblem until the folder was
                    # reopened — the one thing `invalidate()` exists to prevent,
                    # and the reason it had no caller.
                    if self.on_invalidate is not None:
                        targets = frame.get("paths")
                        if isinstance(targets, list):
                            try:
                                self.on_invalidate(
                                    [t for t in targets if isinstance(t, str)])
                            except Exception:
                                pass
                    continue
                return frame
        return None

    def states(self, paths: list[str]) -> dict[str, str]:
        """``{absolute path: state}``. Missing paths answer ``"unknown"``."""
        reply = self.request({"op": "state", "v": PROTOCOL_VERSION,
                              "paths": paths})
        if not reply or reply.get("op") != "state":
            return {}
        states = reply.get("states")
        return states if isinstance(states, dict) else {}

    def do(self, action: str, paths: list[str]) -> bool:
        """Ask the engine to perform an action. Fire and forget."""
        reply = self.request({"op": "do", "v": PROTOCOL_VERSION,
                              "action": action, "paths": paths})
        return bool(reply and reply.get("op") == "ok")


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


def _cache_roots() -> dict[str, str]:
    """``{sync root: vfsMeta directory}``, read again only when it changed."""
    global _roots, _roots_stamp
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


def _is_whole(sidecar: str) -> bool | None:
    """Whether the whole file is on this disk. ``None``: cannot be told now."""
    try:
        with open(sidecar, "rb") as handle:
            meta = json.load(handle)
        size, ranges = int(meta.get("Size") or 0), meta.get("Rs") or []
        if meta.get("Dirty") or size == 0:
            return True
        return (len(ranges) == 1 and ranges[0]["Pos"] == 0
                and ranges[0]["Size"] >= size)
    except FileNotFoundError:
        return False
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None                     # rclone is rewriting it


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


def _keep_from_downloading(file: Any, path: str) -> None:
    """Mark an online-only file, or take our mark off one that has arrived.

    Called before Nautilus gets to the file's thumbnail.
    """
    sidecar = _sidecar_for(path)
    if not sidecar or file.is_directory():
        return
    whole = _is_whole(sidecar)
    if whole is None:
        return
    uri = file.get_uri()
    mark = os.path.join(
        FAIL_DIR, hashlib.md5(uri.encode(), usedforsecurity=False).hexdigest() + ".png")
    try:
        with open(mark, "rb") as handle:
            found = handle.read(4096)
    except OSError:
        found = b""
    if whole:
        if MARK_SOFTWARE in found:
            os.unlink(mark)
        return
    wanted = _mark_png(uri, int(os.stat(path).st_mtime))
    if found == wanted:
        return
    os.makedirs(FAIL_DIR, mode=0o700, exist_ok=True)
    partial = f"{mark}.{os.getpid()}"
    with open(partial, "wb") as handle:
        handle.write(wanted)
    os.chmod(partial, 0o600)
    os.replace(partial, mark)


def _client() -> IpcClient:
    """The shared client, created once even across the double import."""
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            _CLIENT = IpcClient()
        return _CLIENT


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


class OneDriveUIProvider(GObject.GObject,
                         Nautilus.InfoProvider,
                         Nautilus.ColumnProvider,
                         Nautilus.MenuProvider):
    """Emblems, the Status column and the context submenu.

    One class implementing three interfaces, because Nautilus instantiates each
    provider separately and three objects would mean three IPC clients and three
    caches of the same data.
    """

    def __init__(self):
        GObject.GObject.__init__(self)
        #: Absolute path -> state, filled by `update_file_info` and read by it.
        #: The only reason a synchronous hook can be fast enough.
        self._cache: dict[str, str] = {}
        #: Absolute path -> when its state stops being believed.
        self._expires: dict[str, float] = {}
        # The client discards `invalidate` pushes unless someone is listening,
        # and this provider owns the cache those pushes are about.
        _client().on_invalidate = self.invalidate

    # ═════════════════════════════════════════════════════════════════════════
    # InfoProvider
    # ═════════════════════════════════════════════════════════════════════════

    def update_file_info(self, file: Any) -> None:
        """Attach an emblem and the Status value. **Synchronous, always.**

        Called on Nautilus's UI thread for every visible file. The asynchronous
        protocol needs a ``Nautilus.OperationHandle``, which cannot be
        constructed from Python, so ``IN_PROGRESS`` is not an option and this
        must answer now.

        It therefore answers from an in-memory dict, and asks the engine only
        for paths it has never seen — with a 200 ms ceiling, after which the
        answer is ``unknown``. A file with no emblem for a moment is a cosmetic
        problem; a file manager that stops scrolling is not.
        """
        path = _path_of(file)
        if not path:
            return

        try:
            _keep_from_downloading(file, path)
        except Exception:  # noqa: BLE001 - Nautilus must never see a traceback
            pass

        state = self._state_of(path)
        emblem = _emblem_for(file, state)
        if emblem:
            # The BARE stem: Nautilus builds a GThemedIcon trying
            # emblem-NAME -> NAME -> emblem-NAME-symbolic -> NAME-symbolic.
            file.add_emblem(emblem)
        file.add_string_attribute(COLUMN_ATTRIBUTE,
                                  LABEL_FOR_STATE.get(state, ""))

    def _state_of(self, path: str) -> str:
        state = self._cache.get(path)
        if state is None or time.monotonic() >= self._expires.get(path, 0.0):
            state = self._fetch(path)
        return state

    def _fetch(self, path: str) -> str:
        """One round trip, cached. ``"unknown"`` when the engine never answered."""
        states = _client().states([path])
        for key, value in states.items():
            self._cache[key] = value
            self._expires[key] = time.monotonic() + STATE_TTL_S
        if not states:
            # Busy or closed. Do not wait for it again on every redraw.
            self._expires[path] = time.monotonic() + STATE_TTL_S
        return self._cache.get(path, "unknown")

    def invalidate(self, paths: list[str]) -> None:
        """Drop cached states, so the next redraw asks again.

        Nautilus keeps what it was last told until an extension calls
        ``invalidate_extension_info()``, so a file that finished uploading keeps
        its syncing emblem forever without this.
        """
        for path in paths:
            self._cache.pop(path, None)
            self._expires.pop(path, None)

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
        """The context submenu for a selection.

        The signature is deliberately ``*args``: Nautilus 4 passes ``(files)``
        and Nautilus 3 passed ``(window, files)``. Declaring the wrong arity
        makes the menu silently not appear, which is indistinguishable from the
        extension not being installed.
        """
        files = [f for f in (args[-1] if args else None) or [] if _path_of(f)]
        paths = [_path_of(f) for f in files]
        if not paths:
            return ()
        freeable = [f for f in files if self._can_free(f)]
        if not freeable:
            return (self._submenu(paths, files),)
        return (self._item(*FREE_ITEM, [_path_of(f) for f in freeable], freeable),
                self._submenu(paths, files))

    def _can_free(self, file: Any) -> bool:
        path = _path_of(file)
        if file.is_directory():
            return bool(_sidecar_for(path))
        return self._state_of(path) in FREEABLE

    def get_background_items(self, *args: Any) -> tuple:
        """The menu for the folder background.

        **Called with an empty list**, not with the folder and not with
        ``None``. Indexing ``files[0]`` here is the single most common way a
        Nautilus Python extension takes the file manager's menu down with it.
        """
        candidates = args[-1] if args else None
        if isinstance(candidates, (list, tuple)):
            # An empty list is the documented, normal case: there is no
            # selection to act on, so there is nothing to offer.
            return ()
        path = _path_of(candidates) if candidates is not None else ""
        if not path:
            return ()
        return (self._submenu([path], [candidates]),)

    def _item(self, action: str, label: str, paths: list[str],
              files: list[Any]) -> Any:
        item = Nautilus.MenuItem(name=f"OneDriveUI::{action}", label=label)
        item.connect("activate", self._on_activate, action, list(paths),
                     list(files))
        return item

    def _submenu(self, paths: list[str], files: list[Any]) -> Any:
        top = Nautilus.MenuItem(name="OneDriveUI::menu", label="OneDrive",
                                tip="OneDrive actions")
        submenu = Nautilus.Menu()
        top.set_submenu(submenu)
        for action, label in MENU_ITEMS:
            submenu.append_item(self._item(action, label, paths, files))
        return top

    def _on_activate(self, _item: Any, action: str, paths: list[str],
                     files: list[Any]) -> None:
        """Hand the action to the engine, which runs it through ``do()``.

        Nothing is performed here. The extension has no guards, no database and
        no knowledge of invariants; it is a menu, and the one place that decides
        whether an action is safe is the Supervisor.
        """
        _client().do(action, paths)
        for delay in REFRESH_AFTER_MS:
            GLib.timeout_add(delay, self._look_again, paths, files)

    def _look_again(self, paths: list[str], files: list[Any]) -> bool:
        """Ask for fresh emblems, for the items and what is inside them."""
        stale = [known for known in self._cache
                 if any(known == path or known.startswith(path + "/")
                        for path in paths)]
        self.invalidate(stale)
        for file in files:
            file.invalidate_extension_info()
        return False                    # once
