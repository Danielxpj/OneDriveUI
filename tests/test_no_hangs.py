"""Nothing that waits may do it on the thread that draws the windows.

Each test here is a way the client used to stand still, or keep the machine busy
while doing nothing.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEventLoop, QTimer

from onedriveui.data import db, repo_files
from onedriveui.data.writer import DbWriter
from onedriveui.models import (
    AccountInfo, DaemonHealth, MountHealth, PauseReason, QueueItem, RcEndpoint,
    SyncState,
)
from onedriveui.platform import bounded, iopool
from onedriveui.sync.facts import FactCollector
from onedriveui.sync.pinner import Pinner
from onedriveui.sync.supervisor import Supervisor

ACCOUNT = AccountInfo(id="onedrive", remote="onedrive", sync_root="/nowhere/OneDrive")


def spin(until, timeout_s: float = 5.0) -> bool:
    """Run the event loop until `until()` holds."""
    deadline = time.monotonic() + timeout_s
    while not until():
        if time.monotonic() > deadline:
            return False
        loop = QEventLoop()
        QTimer.singleShot(5, loop.quit)
        loop.exec()
    return True


class Later:
    """A worker that finishes when the test says so."""

    def __init__(self) -> None:
        self.waiting: list = []

    def __call__(self, work, done) -> None:
        self.waiting.append((work, done))

    def finish(self) -> None:
        work, done = self.waiting.pop(0)
        done(work())


@pytest.fixture
def store(_isolate_home, qapp):
    from onedriveui import paths

    writer = DbWriter(paths.db_file())
    assert writer.start_writer()
    writer.submit_sync(lambda conn: db.ensure_account(conn, ACCOUNT))
    yield writer
    writer.stop()
    db.close_all()


# ── one question at a time, and not for ever ─────────────────────────────────

class TestBounded:
    def test_an_answer_in_time_is_the_answer(self):
        assert bounded.ask("a", lambda: 7, timeout_s=2, default=0) == 7

    def test_an_error_is_raised_where_it_was_asked(self):
        def fail():
            raise OSError("no")

        with pytest.raises(OSError, match="no"):
            bounded.ask("b", fail, timeout_s=2, default=0)

    def test_a_stuck_question_is_waited_for_once(self):
        release, calls = threading.Event(), []

        def stuck():
            calls.append(1)
            release.wait(10)
            return 7

        started = time.monotonic()
        for _ in range(50):
            assert bounded.ask("c", stuck, timeout_s=0.1, default=0) == 0
        assert time.monotonic() - started < 1
        assert calls == [1]
        assert bounded.unanswered("c") > 0

        release.set()
        while bounded.unanswered("c"):
            time.sleep(0.005)
        assert bounded.ask("c", lambda: 8, timeout_s=2, default=0) == 8


# ── the worker pool ──────────────────────────────────────────────────────────

#: Kept, as the client keeps its only one: a pool that dies while its last replies
#: are being deleted takes the process with it.
_POOLS: list[iopool.IOPool] = []


@pytest.fixture
def new_pool(qapp):
    def make() -> iopool.IOPool:
        _POOLS.append(iopool.IOPool())
        return _POOLS[-1]

    return make


class TestPool:
    def test_a_mount_that_hangs_does_not_stop_the_rest(self, new_pool):
        pool, release, done = new_pool(), threading.Event(), []
        try:
            for kind in ("hydrate",) * 6 + ("mount",) * 6:
                pool.submit(lambda: release.wait(20), kind=kind)
            for kind in ("rc", "health", "evict", "cache_scan"):
                pool.submit(lambda k=kind: k, kind=kind, on_done=done.append)
            assert spin(lambda: len(done) == 4)
        finally:
            release.set()
            pool.shutdown()

    def test_the_way_out_says_that_something_is_stuck(self, new_pool):
        pool, release = new_pool(), threading.Event()
        started = threading.Event()
        try:
            pool.submit(lambda: (started.set(), release.wait(20)), kind="mount")
            assert started.wait(5)
            assert pool.shutdown(100) is False
        finally:
            release.set()
        assert pool.wait_for_done(5000) is True

    def test_cancelling_reaches_what_runs_and_what_waits(self, new_pool):
        pool, seen, running = new_pool(), [], threading.Event()

        def work(token):
            running.set()
            seen.append(token.wait(10))

        tokens = [pool.submit(work, kind="evict") for _ in range(3)]
        assert running.wait(5)
        assert pool.shutdown(5000)
        assert all(token.cancelled for token in tokens)
        assert seen == [True]


def test_the_writer_sleeps_when_there_is_nothing_to_write(store):
    """It looked 20 times a second whether it had to stop."""
    reads = []
    real = store._queue.get
    store._queue.get = lambda *a, **kw: (reads.append(kw or a), real(*a, **kw))[1]
    store.flush()               # the writer now waits through the wrapper
    before = len(reads)
    time.sleep(0.4)
    assert len(reads) == before
    assert store.stop(2000)


# ── the tick ─────────────────────────────────────────────────────────────────

class Rcd:
    def __init__(self) -> None:
        self.answer, self.asked_on = DaemonHealth.UP, []

    def health(self):
        self.asked_on.append(threading.current_thread())
        return self.answer

    def endpoint(self):
        return RcEndpoint(kind="rcd", port=17800, execute_id="x")


class Mountd:
    ENDPOINT = RcEndpoint(kind="mount", port=17801)

    def __init__(self) -> None:
        self.restarts: list[dict] = []

    def endpoint(self, _account):
        return self.ENDPOINT

    def health(self, _account):
        return MountHealth.UP

    def is_serving(self, _account):
        return True

    def restarts_this_hour(self, _account):
        return 0

    def uploads_in_progress(self, _account):
        pytest.fail("asked rclone on the GUI thread")

    def restart(self, _account, _reason, **kw):
        self.restarts.append(kw)
        return True


class TestTick:
    def test_it_does_not_wait_for_the_daemons(self, store):
        later, rcd = Later(), Rcd()
        collector = FactCollector(ACCOUNT, rcd=rcd, mountd=Mountd(), run=later)
        facts = collector.tick()
        assert rcd.asked_on == []
        # Not DOWN: that would raise an alarm at every start.
        assert facts.daemon_rcd is DaemonHealth.STARTING
        later.finish()
        collector._last_read.clear()
        assert collector.tick().daemon_rcd is DaemonHealth.UP

    def test_one_question_at_a_time_however_slow(self, store):
        later = Later()
        collector = FactCollector(ACCOUNT, rcd=Rcd(), mountd=Mountd(), run=later)
        for _ in range(5):
            collector._last_read.clear()
            collector.tick()
        assert len(later.waiting) == 1

    def test_news_is_not_left_for_the_next_tick(self, store):
        later = Later()
        collector = FactCollector(ACCOUNT, rcd=Rcd(), mountd=Mountd(), run=later)
        seen = []
        collector.collected.connect(lambda facts: seen.append(facts.daemon_rcd))
        collector.start()
        try:
            later.finish()
            assert seen == [DaemonHealth.STARTING, DaemonHealth.UP]
            later.finish()              # the same answer again is no news
            assert len(seen) == 2
        finally:
            collector.stop()


# ── pausing ──────────────────────────────────────────────────────────────────

class TestPause:
    @pytest.fixture
    def paused(self, store):
        calls: list[str] = []
        pause = SimpleNamespace(
            enforce=lambda _ep, *, reason: calls.append(reason.value) or 1,
            release=lambda _ep: calls.append("release") or 1)
        later = Later()
        sup = Supervisor(ACCOUNT, mountd=Mountd(), pause=pause, writer=store,
                         run=later)
        sup._state = SyncState.PAUSED_MANUAL
        return SimpleNamespace(sup=sup, later=later, calls=calls)

    def test_the_queue_is_held_on_a_worker(self, paused):
        paused.sup._enforce_pause()
        assert paused.calls == []
        paused.later.finish()
        assert paused.calls == [PauseReason.MANUAL.value]

    def test_a_release_comes_after_the_hold_it_undoes(self, paused):
        """Overlapping, the hold would catch again what was just released."""
        for _ in range(5):
            paused.sup._enforce_pause()
        paused.sup._effect_pause_release(None)
        assert len(paused.later.waiting) == 1
        paused.later.finish()
        paused.later.finish()
        assert paused.later.waiting == []
        assert paused.calls == [PauseReason.MANUAL.value, "release"]

    def test_new_uploads_are_held_before_rclone_starts_them(self):
        from onedriveui.rc.mountd import DEFAULT_MOUNT_OPTIONS
        from onedriveui.sync.supervisor import HOLD_EVERY_MS

        assert HOLD_EVERY_MS < DEFAULT_MOUNT_OPTIONS["write_back_s"] * 1000

    def test_what_is_held_already_costs_nothing(self, monkeypatch):
        from onedriveui.rc import vfs

        sent: list[int] = []
        monkeypatch.setattr(vfs, "queue", lambda ep, **kw: [
            QueueItem(name="old", id=1, expiry=800.0),
            QueueItem(name="new", id=2, expiry=5.0)])
        monkeypatch.setattr(vfs, "call_blocking",
                            lambda ep, cmd, args, **kw: sent.append(args["id"]))
        assert vfs.defer_uploads(Mountd.ENDPOINT, 900, renew_below=450) == 1
        assert sent == [2]


def test_pausing_and_resuming_do_not_take_ten_seconds(store, monkeypatch):
    """The first tick that saw the pause put off the one that confirmed it."""
    from onedriveui.sync.pause import PauseManager

    pause = PauseManager(ACCOUNT, writer=store)
    rcd, mountd = Rcd(), Mountd()
    monkeypatch.setattr(mountd, "endpoint", lambda _account: None)
    sup = Supervisor(ACCOUNT, rcd=rcd, mountd=mountd, pause=pause, writer=store)
    sup.start()
    try:
        assert spin(lambda: sup.state() is SyncState.UP_TO_DATE, 9)
        sup.request_pause(PauseReason.MANUAL, None)
        assert spin(lambda: sup.state() is SyncState.PAUSED_MANUAL, 1.5)
        sup.request_resume()
        assert spin(lambda: sup.state() is SyncState.UP_TO_DATE, 3)
    finally:
        sup.stop()


def test_a_restart_asks_nothing_on_this_thread(store):
    mountd = Mountd()
    sup = Supervisor(ACCOUNT, mountd=mountd, writer=store, run=Later())
    assert sup.restart_mount("the user asked")
    assert mountd.restarts == [{"wait_for_uploads": True}]


# ── downloading ──────────────────────────────────────────────────────────────

class TestPinner:
    def test_a_cancelled_download_keeps_its_place_until_it_stops(self, store):
        """It gave it up at once, so more than three ran."""
        started: list = []
        pinner = Pinner(ACCOUNT, writer=store, submit=started.append)
        for name in "abcd":
            pinner.download(name)
        assert len(started) == 3
        pinner.cancel("a")
        assert pinner.active() == 2
        assert len(started) == 3
        pinner._on_ended("a", False)
        assert len(started) == 4
        assert pinner._cancelled == set()

    def test_asking_again_for_a_cancelled_one_downloads_it(self, store):
        started: list = []
        pinner = Pinner(ACCOUNT, writer=store, submit=started.append)
        pinner.download("a")
        pinner.cancel("a")
        pinner.download("a")
        assert len(started) == 1
        pinner._on_ended("a", False)
        assert len(started) == 2
        assert pinner.active() == 1

    def test_a_whole_drive_is_recorded_in_one_go(self, store, tmp_path):
        for folder in ("", "x", "x/y"):
            (tmp_path / folder).mkdir(exist_ok=True)
            for i in range(50):
                (tmp_path / folder / f"{i}.txt").write_bytes(b"1")
        account = AccountInfo(id="onedrive", remote="onedrive",
                              sync_root=str(tmp_path))
        batches = store.batches
        Pinner(account, writer=store, submit=lambda _work: None).download_all()
        assert store.batches - batches <= 2
        assert len(repo_files.pins("onedrive")) == 150
        repo_files.clear_pins("onedrive", [f"x/{i}.txt" for i in range(50)],
                              writer=store)
        store.flush()
        assert len(repo_files.pins("onedrive")) == 100

    def test_a_folder_that_cannot_be_listed_is_not_an_empty_one(self, store, tmp_path,
                                                                monkeypatch):
        """An empty one is finished; its pin would never be tried again."""
        account = AccountInfo(id="onedrive", remote="onedrive",
                              sync_root=str(tmp_path))
        (tmp_path / "x").mkdir()

        def refuse(_path):
            raise OSError("not connected")

        monkeypatch.setattr("os.scandir", refuse)
        with pytest.raises(OSError):
            Pinner(account, writer=store)._expand("x", True)


# ── the file manager ─────────────────────────────────────────────────────────

def test_a_big_selection_lets_the_window_breathe(qapp, monkeypatch):
    from onedriveui.compose import ipc_bridge
    from onedriveui.models import RecoveryAction

    done: list[str] = []
    supervisor = SimpleNamespace(do=lambda _action, rel_path: done.append(rel_path))
    monkeypatch.setattr(ipc_bridge, "_IPC_ACCOUNTS",
                        {"onedrive": ("/od", None, supervisor)})
    names = [str(i) for i in range(100)]
    ipc_bridge._run_command(RecoveryAction.UNPIN.value, [f"/od/{n}" for n in names])
    assert len(done) == ipc_bridge._AT_ONCE
    assert spin(lambda: len(done) == 100)
    assert done == names


def test_a_peer_that_does_not_read_is_dropped(qapp, tmp_path, monkeypatch):
    import socket

    from onedriveui.platform import ipc

    monkeypatch.setattr(ipc, "MAX_UNREAD_BYTES", 1 << 16)
    monkeypatch.chdir(tmp_path)
    server = ipc.IpcServer(socket_path=str(tmp_path / "s"), mirror_to_bus=False)
    assert server.start()
    peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        peer.connect("s")
        peer.sendall(b'{"op": "hello"}\n')
        assert spin(lambda: server.stats()["subscribers"] == 1)
        for _ in range(200):
            server.broadcast_invalidate(["/" + "x" * 10_000])
        assert server.peer_count == 0
    finally:
        peer.close()
        server.stop()


# ── starting ─────────────────────────────────────────────────────────────────

def test_starting_the_daemon_waits_on_a_worker(new_pool, _isolate_home, monkeypatch):
    from onedriveui.rc import daemon

    here, waited_on = threading.current_thread(), []
    verbs: list[tuple[str, bool]] = []

    class Systemd:
        def __getattr__(self, verb):
            return lambda *a, **kw: verbs.append(
                (verb, threading.current_thread() is here))

    supervisor = daemon.RcdSupervisor(Systemd())
    monkeypatch.setattr(supervisor, "_wait_alive", lambda _ep: (
        waited_on.append(threading.current_thread()), True)[1])
    monkeypatch.setattr(supervisor, "verify_ownership", lambda _ep: True)
    monkeypatch.setattr(supervisor, "_identify", lambda ep: ep)
    pool, results = new_pool(), []

    def run(work, done):
        pool.submit(work, kind="rc", on_done=done)

    try:
        supervisor.ensure_running_in_background(run, results.append)
        assert spin(lambda: results)
        assert results == [None]
        assert waited_on and waited_on[0] is not here
        assert [verb for verb, _ in verbs] == ["write_unit", "daemon_reload",
                                               "enable", "restart"]
        assert all(on_this_thread for _, on_this_thread in verbs)
    finally:
        pool.shutdown()


# ── the desktop's theme ──────────────────────────────────────────────────────

def test_a_theme_change_does_not_wait_for_the_portal(qapp, monkeypatch):
    from onedriveui.ui import theme

    if not theme._HAVE_GIO:
        pytest.skip("no Gio")
    calls: list[tuple] = []

    class Bus:
        def call(self, *args):
            calls.append(args)

        def call_finish(self, result):
            return SimpleNamespace(unpack=lambda: (result,))

    monkeypatch.setattr(theme, "_read_portal", lambda _key: 1)
    manager = theme.ThemeManager()
    manager.start()
    try:
        assert manager.is_dark()
        monkeypatch.setattr(theme, "_read_portal",
                            lambda _key: pytest.fail("waited for the portal"))
        monkeypatch.setattr(theme._Gio, "bus_get_sync", lambda *a: Bus())
        for _ in range(2):              # the portal announces every change twice
            manager._onSettingChanged(theme.PORTAL_NS, "color-scheme", None)
        first, second = (args[-1] for args in calls)
        second(Bus(), {theme.PORTAL_NS: {"color-scheme": 2}})
        assert not manager.is_dark()
        first(Bus(), {theme.PORTAL_NS: {"color-scheme": 1}})    # late, and old
        assert not manager.is_dark()
    finally:
        manager.stop()


# ── what the file manager is told ────────────────────────────────────────────

def test_an_uploaded_file_stops_waiting_before_the_next_scan(store, tmp_path):
    """A scan during a pause found 359 files waiting, and they still were for the
    file manager after OneDrive had them all: the next scan was hours away."""
    import json

    from onedriveui.models import CacheEntry, FileState
    from onedriveui.sync.filestate import FileStateService

    sidecar = {"Size": 3, "Rs": [{"Pos": 0, "Size": 3}], "Fingerprint": "x"}
    (tmp_path / "a").write_text(json.dumps({**sidecar, "Dirty": True}))
    repo_files.upsert_cache_rows("onedrive", [
        CacheEntry(rel_path="a", size=3, dirty=True, state=FileState.DIRTY)], 1,
        writer=store)
    store.flush()
    states = FileStateService(ACCOUNT, writer=store)
    states._cache_info = SimpleNamespace(path_meta=tmp_path, path=tmp_path)
    states.refresh_overlays()
    assert states.status("a").state is FileState.DIRTY
    (tmp_path / "a").write_text(json.dumps({**sidecar, "Dirty": False}))
    assert states.status("a").state is FileState.LOCAL
