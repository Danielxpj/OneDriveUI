"""The Nautilus extension must never hold the window.

It runs with a stand-in for `gi`: neither the typelib nor a file manager is
needed, and the timers only fire when a test says so.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import socket
import sys
import time
import types

import pytest

EXT_PATH = (pathlib.Path(__file__).resolve().parent.parent
            / "onedriveui" / "ext" / "nautilus_onedriveui.py")


class FakeGLib(types.SimpleNamespace):
    """Timers and watches that wait to be told."""

    def __init__(self, cache: pathlib.Path) -> None:
        super().__init__(PRIORITY_DEFAULT_IDLE=200, IO_IN=1, IO_OUT=4, IO_HUP=16,
                         IO_ERR=8)
        self._cache, self._next, self.timers, self.watches = str(cache), 0, {}, {}

    def get_user_cache_dir(self) -> str:
        return self._cache

    def timeout_add(self, _ms, call, *args) -> int:
        self._next += 1
        self.timers[self._next] = (call, args)
        return self._next

    timeout_add_seconds = timeout_add

    def io_add_watch(self, _fd, _priority, _condition, call) -> int:
        self._next += 1
        self.watches[self._next] = call
        return self._next

    def source_remove(self, source) -> None:
        self.watches.pop(source, None)

    def fire(self) -> None:
        """Run the timers set so far, once each."""
        due, self.timers = self.timers, {}
        for call, args in due.values():
            call(*args)


class FakeFile:
    known: dict = {}

    def __init__(self, path, folder=False) -> None:
        self.path, self.folder = str(path), folder
        self.emblems, self.redraws = [], 0
        FakeFile.known[self.get_uri()] = self

    def get_uri(self):
        return pathlib.Path(self.path).as_uri()

    def get_uri_scheme(self):
        return "file"

    def get_location(self):
        return types.SimpleNamespace(get_path=lambda: self.path)

    def is_directory(self):
        return self.folder

    def add_emblem(self, name):
        self.emblems.append(name)

    def add_string_attribute(self, _name, value):
        self.status = value

    def invalidate_extension_info(self):
        self.redraws += 1


class FakeMenuItem:
    def __init__(self, name="", label="", tip="", sensitive=True) -> None:
        self.name, self.label, self.sensitive, self.menu = name, label, sensitive, None

    def connect(self, _signal, call, *args):
        self.activate = lambda: call(self, *args)

    def set_submenu(self, menu):
        self.menu = menu


class FakeMenu(list):
    append_item = list.append


@pytest.fixture
def env(tmp_path, monkeypatch):
    """The extension, a OneDrive folder, and an engine that answers on demand."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "r"))
    runtime = tmp_path / "r" / "onedriveui"
    runtime.mkdir(parents=True)
    root, meta = tmp_path / "od", tmp_path / "meta"
    root.mkdir()
    meta.mkdir()
    (runtime / "cache-roots.json").write_text(json.dumps({str(root): str(meta)}))

    FakeFile.known = {}
    glib = FakeGLib(tmp_path / "cache")
    interface = type("Interface", (), {})
    nautilus = types.SimpleNamespace(
        InfoProvider=interface,
        ColumnProvider=type("Columns", (), {}), MenuProvider=type("Menus", (), {}),
        Column=lambda **kw: kw, MenuItem=FakeMenuItem, Menu=FakeMenu,
        FileInfo=types.SimpleNamespace(lookup_for_uri=FakeFile.known.get))
    gobject = types.SimpleNamespace(GObject=type("GObject", (), {}))
    repository = types.ModuleType("gi.repository")
    repository.GLib, repository.GObject, repository.Nautilus = glib, gobject, nautilus
    gi = types.ModuleType("gi")
    gi.require_version, gi.repository = lambda *_a: None, repository
    monkeypatch.setitem(sys.modules, "gi", gi)
    monkeypatch.setitem(sys.modules, "gi.repository", repository)

    spec = importlib.util.spec_from_file_location("ext_under_test", EXT_PATH)
    ext = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ext)

    # A short relative name: a socket path may not exceed 108 bytes.
    monkeypatch.chdir(runtime)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind("ipc.sock")
    server.listen(8)
    server.settimeout(2)
    monkeypatch.setattr(ext, "SOCKET_PATH", "ipc.sock")
    provider = ext.OneDriveUIProvider()
    provider._link.path = "ipc.sock"
    yield types.SimpleNamespace(ext=ext, glib=glib, root=root, meta=meta,
                                server=server, provider=provider)
    server.close()
    if provider._link._sock is not None:
        provider._link._sock.close()


def make(env, name, *, local=False):
    path = env.root / name
    path.write_bytes(b"x" * 10)
    if local:
        (env.meta / name).write_text(json.dumps(
            {"Size": 10, "Rs": [{"Pos": 0, "Size": 10}], "Dirty": False}))
    return FakeFile(path)


def frames(peer) -> list[dict]:
    return [json.loads(line) for line in peer.recv(1 << 20).splitlines()]


def reply(env, peer, frame) -> None:
    peer.sendall(json.dumps(frame).encode() + b"\n")
    env.provider._link._readable()


def test_loading_it_connects_to_nothing(env):
    """Nautilus may import the module twice and create providers it never calls."""
    assert not env.provider._link.is_open
    assert env.glib.timers == env.glib.watches == {}


def test_the_connection_never_blocks(env):
    env.provider.update_file_info(make(env, "f"))
    assert env.provider._link._sock.getblocking() is False


def test_a_silent_engine_does_not_hold_the_window(env):
    """It was up to 200 ms per file: twenty seconds for a hundred of them."""
    files = [make(env, f"f{i}") for i in range(100)]
    started = time.monotonic()
    for file in files:
        env.provider.update_file_info(file)
    assert time.monotonic() - started < 2


def test_the_sidecar_answers_until_the_engine_does(env):
    cloud, local = make(env, "cloud"), make(env, "local", local=True)
    env.provider.update_file_info(cloud)
    env.provider.update_file_info(local)
    assert cloud.emblems == [env.ext.ONLINE_FILE_EMBLEM]
    assert local.emblems == [env.ext.EMBLEM_FOR_STATE["local"]]


def test_a_folder_is_asked_about_in_batches_one_at_a_time(env):
    files = [make(env, f"f{i}") for i in range(40)]
    for file in files:
        env.provider.update_file_info(file)
    peer, _ = env.server.accept()
    env.glib.fire()
    hello, first = frames(peer)
    assert hello["op"] == "hello"
    assert len(first["paths"]) == env.ext.BATCH_MAX
    reply(env, peer, {"op": "state", "states": {}})
    env.glib.fire()
    (second,) = frames(peer)
    assert len(second["paths"]) == 40 - env.ext.BATCH_MAX


def test_only_what_changed_is_redrawn(env):
    kept, same = make(env, "kept", local=True), make(env, "same", local=True)
    for file in (kept, same):
        env.provider.update_file_info(file)
    peer, _ = env.server.accept()
    env.glib.fire()
    reply(env, peer, {"op": "state", "states": {kept.path: "pinned",
                                                same.path: "local"}})
    assert (kept.redraws, same.redraws) == (1, 0)
    env.provider.update_file_info(kept)
    assert kept.emblems[-1] == env.ext.EMBLEM_FOR_STATE["pinned"]


def test_a_push_asks_again(env):
    file = make(env, "f")
    env.provider.update_file_info(file)
    peer, _ = env.server.accept()
    env.glib.fire()
    reply(env, peer, {"op": "state", "states": {file.path: "online_only"}})
    frames(peer)
    reply(env, peer, {"op": "invalidate", "paths": [str(env.root)]})
    env.glib.fire()                     # settle
    env.glib.fire()                     # gather
    assert frames(peer)[-1]["paths"] == [file.path]


def test_files_outside_onedrive_are_left_alone(env, tmp_path):
    other = FakeFile(tmp_path / "other.txt")
    env.provider.update_file_info(other)
    assert other.emblems == []
    assert env.provider._want == {}
    assert env.provider.get_file_items([other]) == ()
    assert env.provider.get_file_items([make(env, "f"), other]) == ()


def test_a_stalled_mount_is_waited_for_once(env, monkeypatch):
    monkeypatch.setattr(env.ext, "TIMEOUT_S", 0.05)
    real, release = os.stat, time.monotonic() + 1

    def stat(path, *args, **kwargs):
        if str(path).startswith(str(env.root)):
            time.sleep(max(0.0, release - time.monotonic()))
        return real(path, *args, **kwargs)

    files = [make(env, f"f{i}") for i in range(30)]
    monkeypatch.setattr(env.ext.os, "stat", stat)
    started = time.monotonic()
    for file in files:
        env.provider.update_file_info(file)
    assert time.monotonic() - started < 0.5
    assert len(env.provider._unmarked) == 30

    time.sleep(1.1)
    monkeypatch.setattr(env.ext, "_stalled_until", 0.0)
    env.provider._mark_missed()
    assert env.provider._unmarked == {}
    assert len(os.listdir(env.ext.FAIL_DIR)) == 30


def test_a_freed_file_is_held_back_at_once(env):
    """The recent check was of a file on this disk; it does not count any more."""
    file = make(env, "f", local=True)
    env.provider.update_file_info(file)
    assert not os.path.isdir(env.ext.FAIL_DIR)
    (env.meta / "f").unlink()
    env.provider.update_file_info(file)
    assert len(os.listdir(env.ext.FAIL_DIR)) == 1


def test_the_menu_says_when_nobody_is_listening(env):
    env.server.close()
    os.unlink("ipc.sock")
    (entry,) = env.provider.get_file_items([make(env, "f")])
    assert (entry.label, entry.sensitive) == (env.ext.NOT_RUNNING_LABEL, False)


def test_the_menu_fits_the_selection(env):
    file = make(env, "f", local=True)
    env.provider.update_file_info(file)
    env.provider._items[file.path].shown = "pinned"
    free, top = env.provider.get_file_items([file])
    assert free.label == env.ext.FREE_ITEM[1]
    assert top.menu[0].label == env.ext.UNPIN_ITEM[1]
    # Nobody may stop syncing the whole of OneDrive from its background.
    _free, top = env.provider.get_background_items(FakeFile(env.root, folder=True))
    assert "Stop syncing this item" not in [entry.label for entry in top.menu]


def test_the_empty_background_list_offers_nothing(env):
    assert env.provider.get_background_items([]) == ()


def test_the_batch_is_what_the_engine_looks_up_on_disk(env):
    from onedriveui.sync.filestate import LIVE_MAX

    assert env.ext.BATCH_MAX == LIVE_MAX


def test_the_unpin_label_matches_the_package(env):
    from onedriveui.models import RecoveryAction
    from onedriveui.strings import ACTION_LABEL

    action, label = env.ext.UNPIN_ITEM
    assert ACTION_LABEL[RecoveryAction(action)] == label
