"""What `build_engine()` connects, and what the first attach catches up with.

Services that were built and never connected have been this client's most common
fault: each one worked in its own tests and did nothing in the application.
"""

from __future__ import annotations

import shlex
from pathlib import Path

import pytest

from onedriveui import config, paths
from onedriveui.compose import build, ipc_bridge
from onedriveui.compose.engine import Engine
from onedriveui.compose.projections import _bandwidth_state
from onedriveui.data import db, repo_files
from onedriveui.data.writer import DbWriter
from onedriveui.models import (
    AccountInfo, ActivityEvent, ActivityState, ActivityVerb, IssueCode,
    PauseReason, QueueItem, RcEndpoint, RecoveryAction,
)
from onedriveui.rc import mountd as mountd_module
from onedriveui.rc import vfs
from onedriveui.rc.daemon import unit_quote
from onedriveui.rc.mountd import DEFAULT_MOUNT_OPTIONS, MountController
from onedriveui.sync import issues as issues_module
from onedriveui.sync.changes import Change


class InlinePool:
    """The worker pool, minus the workers."""

    def __init__(self):
        self.kinds: list[str] = []

    def submit(self, fn, *args, kind="rc", on_done=None, on_error=None, **_kw):
        self.kinds.append(kind)
        try:
            result = fn(*args)
        except Exception as exc:  # noqa: BLE001 - what the real pool does
            if on_error is not None:
                on_error(exc)
            return
        if on_done is not None:
            on_done(result)


@pytest.fixture
def pool(monkeypatch):
    inline = InlinePool()
    monkeypatch.setattr("onedriveui.platform.iopool.instance", lambda: inline)
    return inline


@pytest.fixture
def engine(qapp, _isolate_home, pool, monkeypatch):
    writer = DbWriter(paths.db_file())
    writer.start_writer()
    root = paths.data_dir() / "OneDrive"
    root.mkdir(parents=True)
    account = AccountInfo(id="onedrive", remote="onedrive", sync_root=str(root))
    made = build.build_engine(account, cfg=config.defaults(), writer=writer,
                              headless=True)
    monkeypatch.setattr(made.services["mountd"], "endpoint",
                        lambda _acc: RcEndpoint(kind="mount", host="127.0.0.1",
                                                port=17899))
    try:
        yield made
    finally:
        writer.stop()
        db.close_all()


def upload(name="a.txt", error="", direction="up", at="2026-01-01T00:00:00Z"):
    return ActivityEvent(
        account_id="onedrive", rel_path=name, name=name,
        verb=ActivityVerb.UPLOADED if direction == "up" else ActivityVerb.DOWNLOADED,
        direction=direction, error=error, completed_at=at,
        state=ActivityState.ERROR if error else ActivityState.DONE,
        dedupe_key=f"{name}{at}{error}{direction}")


def let_grace_pass(engine, monkeypatch):
    monkeypatch.setattr(issues_module, "TRANSFER_GRACE_S", 0)
    engine.services["issues"]._raise_standing()


def open_codes(engine):
    return [i.code for i in engine.services["issues"].open_issues()]


class TestFailedTransfers:

    def test_one_that_stays_failed_becomes_an_issue(self, engine, monkeypatch):
        engine.services["stats"].activity.emit([upload(error="boom")])
        assert open_codes(engine) == []             # rclone tries again by itself
        let_grace_pass(engine, monkeypatch)
        assert open_codes(engine) == [IssueCode.UPLOAD_FAILED]

    def test_one_that_goes_through_in_time_never_does(self, engine, monkeypatch):
        stats = engine.services["stats"]
        stats.activity.emit([upload(error="boom")])
        stats.activity.emit([upload(at="2026-01-01T00:00:09Z")])
        let_grace_pass(engine, monkeypatch)
        assert open_codes(engine) == []

    def test_a_later_upload_closes_it_and_a_download_does_not(
            self, engine, monkeypatch):
        stats = engine.services["stats"]
        stats.activity.emit([upload(error="boom")])
        let_grace_pass(engine, monkeypatch)
        stats.activity.emit([upload(direction="down", at="2026-01-01T00:01:00Z")])
        assert open_codes(engine) == [IssueCode.UPLOAD_FAILED]
        stats.activity.emit([upload(at="2026-01-01T00:02:00Z")])
        assert open_codes(engine) == []

    def test_deleting_the_folder_closes_it(self, engine):
        engine.services["issues"].raise_issue(IssueCode.UPLOAD_FAILED,
                                              rel_path="Work/a.txt")
        engine.services["activity"].record_change(
            Change(ActivityVerb.DELETED, "Work", is_dir=True))
        assert open_codes(engine) == []

    def test_a_cancelled_read_is_not_a_failure(self, engine, monkeypatch):
        from dataclasses import replace

        event = replace(upload(direction="down", error="context canceled"),
                        state=ActivityState.CANCELLED)
        engine.services["stats"].activity.emit([event])
        let_grace_pass(engine, monkeypatch)
        assert open_codes(engine) == []


class TestTryAgain:

    @pytest.fixture
    def pushed(self, monkeypatch):
        ids: list[int] = []
        monkeypatch.setattr(vfs, "queue", lambda ep, **kw: [
            QueueItem(name="a.txt", id=1), QueueItem(name="b.txt", id=2),
            QueueItem(name="c.txt", id=3, uploading=True)])
        monkeypatch.setattr(vfs, "force_upload_now",
                            lambda ep, item_id, **kw: ids.append(item_id))
        return ids

    def test_it_uploads_that_file_now(self, engine, pushed):
        engine.services["issues"].raise_issue(IssueCode.UPLOAD_FAILED,
                                              rel_path="a.txt")
        engine.supervisor.do(RecoveryAction.RETRY, rel_path="a.txt")
        assert pushed == [1]
        assert open_codes(engine) == []

    def test_without_a_file_it_uploads_everything_waiting(self, engine, pushed):
        engine.supervisor.do(RecoveryAction.RETRY)
        assert pushed == [1, 2]

    def test_it_does_not_get_round_a_pause(self, engine, pushed):
        engine.services["issues"].raise_issue(IssueCode.UPLOAD_FAILED,
                                              rel_path="a.txt")
        engine.supervisor.request_pause(PauseReason.MANUAL, 2)
        engine.supervisor.do(RecoveryAction.RETRY, rel_path="a.txt")
        assert pushed == []
        assert open_codes(engine) == [IssueCode.UPLOAD_FAILED]

    def test_a_failed_download_is_downloaded(self, engine, monkeypatch):
        fetched: list[str] = []
        monkeypatch.setattr(engine.services["pinner"], "download", fetched.append)
        engine.supervisor.do(RecoveryAction.RETRY, rel_path="a.txt", download=True)
        assert fetched == ["a.txt"]


class TestStopSyncing:

    def test_the_menu_item_records_the_exclusion(self, engine):
        engine.supervisor.do(RecoveryAction.STOP_SYNCING_ITEM, rel_path="Old/x.txt")
        assert engine.services["selective"].excluded() == ["Old/x.txt"]


class TestFirstAttach:

    def attach(self, engine, monkeypatch, outdated):
        asked: list[bool] = []
        monkeypatch.setattr(engine.services["mountd"], "filters_outdated",
                            lambda _acc: outdated)
        monkeypatch.setattr(engine.services["selective"], "reapply",
                            lambda: asked.append(True))
        engine.on_first_attach()
        return asked

    def test_a_mount_with_older_rules_is_restarted(self, engine, monkeypatch):
        assert self.attach(engine, monkeypatch, True) == [True]

    def test_a_current_one_is_left_alone(self, engine, monkeypatch):
        assert self.attach(engine, monkeypatch, False) == []

    def test_unfinished_pins_go_on(self, engine, monkeypatch):
        root = Path(engine.account.sync_root)
        (root / "Trip").mkdir()
        for n in range(5):
            (root / "Trip" / f"{n}.jpg").write_text("x")
        repo_files.set_pin("onedrive", "Trip", mode="pinned", writer=engine.writer)
        self.attach(engine, monkeypatch, False)
        engine.writer.flush()
        assert repo_files.unsatisfied_pins("onedrive") == []

    def test_it_happens_once(self, qapp):
        calls: list[int] = []
        ready = type("M", (), {"endpoint": lambda self, _a: RcEndpoint(
            kind="mount", host="127.0.0.1", port=17899)})()
        client = type("C", (), {"set_endpoint": lambda self, _e: None})()
        engine = Engine(account=AccountInfo(id="a", remote="a"),
                        services={"mountd": ready, "mount_client": client},
                        on_first_attach=lambda: calls.append(1))
        engine.attach_live()
        engine.attach_live()
        assert calls == [1]


class TestWholeDrive:

    def test_download_all_goes_past_the_first_three(self, engine, monkeypatch):
        root = Path(engine.account.sync_root)
        for n in range(8):
            (root / f"{n}.txt").write_text("x")
        read: list[str] = []
        monkeypatch.setattr("onedriveui.sync.pinner.hydrate_file",
                            lambda path, **kw: read.append(path.name))
        engine.services["pinner"].download_all()
        assert len(read) == 8

    def test_neither_runs_on_the_gui_thread(self, engine, pool, monkeypatch):
        monkeypatch.setattr(vfs, "disk_cache_info", lambda ep: 1 / 0)
        pool.kinds.clear()
        engine.services["pinner"].download_all()
        engine.services["pinner"].free_up_all()
        # Listing the drive goes through the mount, which can hang.
        assert pool.kinds.count("mount") == 1
        assert pool.kinds.count("evict") == 1


class TestMountRules:

    @pytest.fixture
    def controller(self, monkeypatch):
        account = AccountInfo(id="a", remote="a", sync_root="/tmp/a")
        ctl = MountController(object(), excludes=lambda _a: ["- /Old stuff/**"])
        monkeypatch.setattr(ctl, "endpoint", lambda _a: RcEndpoint(
            kind="mount", host="127.0.0.1", port=17899))
        monkeypatch.setattr(mountd_module, "call_blocking",
                            lambda *a, **kw: {"pid": 4242})
        return ctl, account

    @pytest.mark.parametrize("running,outdated", [
        (["rclone", "mount", "--filter", "- /Old stuff/**"], False),
        (["rclone", "mount"], True),
        (["rclone", "mount", "--filter", "- /Other/**"], True),
        (["something", "else"], False),
    ])
    def test_the_running_process_is_what_is_compared(
            self, controller, monkeypatch, running, outdated):
        ctl, account = controller
        monkeypatch.setattr(Path, "read_bytes",
                            lambda self: "\0".join(running).encode() + b"\0")
        assert ctl.filters_outdated(account) is outdated

    def test_unreadable_is_not_outdated(self, controller, monkeypatch):
        ctl, account = controller

        def gone(self):
            raise FileNotFoundError

        monkeypatch.setattr(Path, "read_bytes", gone)
        assert ctl.filters_outdated(account) is False

    @pytest.mark.parametrize("conf,passed", [
        ("#user_allow_other\n", False), ("user_allow_other\n", True)])
    def test_allow_other_only_where_root_allows_it(
            self, tmp_path, monkeypatch, conf, passed):
        (tmp_path / "fuse.conf").write_text(conf)
        monkeypatch.setattr(mountd_module, "FUSE_CONF", tmp_path / "fuse.conf")
        options = dict(DEFAULT_MOUNT_OPTIONS, allow_other=True, links=True)
        argv = MountController(object(), options=lambda _a: options).build_argv(
            AccountInfo(id="a", remote="a", sync_root="/tmp/a"), 17899, ("u", "p"))
        assert ("--allow-other" in argv) is passed
        assert "--links" in argv

    @pytest.mark.parametrize("extra,expected", [
        ("--bwlimit 1M", ["--bwlimit", "1M"]),
        ("--log-file '/tmp/a b.log'", ["--log-file", "/tmp/a b.log"]),
    ])
    def test_an_extra_argument_line_is_split_like_a_shell(self, extra, expected):
        options = dict(DEFAULT_MOUNT_OPTIONS, extra_args=[extra])
        argv = MountController(object(), options=lambda _a: options).build_argv(
            AccountInfo(id="a", remote="a", sync_root="/tmp/a"), 17899, ("u", "p"))
        assert argv[-2:] == expected

    @pytest.mark.parametrize("name", [
        "plain", "two words", 'a "quoted" one', "100% sure", "$HOME", "[2024] {a}*",
        "it's", "back\\slash", "ñandú"])
    def test_awkward_names_survive_the_unit_file(self, name):
        """What systemd does to the line, undone: quotes, then `%%` and `$$`."""
        quoted = unit_quote(f"- /{name}/**")
        assert "\n" not in quoted
        words = shlex.split(quoted)
        assert [w.replace("%%", "%").replace("$$", "$") for w in words] == \
            [f"- /{name}/**"]


class TestPauseOneAccount:

    @pytest.fixture
    def asked(self, monkeypatch):
        calls: list[str] = []

        def supervisor(name):
            return type("S", (), {
                "request_pause": lambda self, reason, hours: calls.append(name)})()

        monkeypatch.setattr(ipc_bridge, "_IPC_ACCOUNTS", {
            "one": ("/tmp/one", None, supervisor("one")),
            "two": ("/tmp/two", None, supervisor("two"))})
        return calls

    @pytest.mark.parametrize("request_,expected", [
        ({}, ["one", "two"]), ({"account": "two"}, ["two"]),
        ({"account": "nobody"}, [])])
    def test_account_narrows_the_pause(self, asked, request_, expected):
        ipc_bridge._run_command("pause", [], request_)
        assert asked == expected


class TestSettingsReachTheEngine:

    @pytest.fixture
    def page(self, qapp, _isolate_home, monkeypatch):
        from onedriveui.ui.pages.page_sync import SyncPage

        cfg = config.defaults(with_account=True)
        account = AccountInfo(id=cfg.accounts[0].id, remote="onedrive")
        monkeypatch.setattr(config, "save", lambda _cfg: None)
        return SyncPage(account, config=cfg), cfg

    def test_a_number_is_a_limit_and_the_lowest_step_is_none(self, page):
        widget, cfg = page
        assert widget._download_kb.text() == "No limit"
        widget._download_kb.setValue(500)
        widget._upload_kb.setValue(200)
        widget._store_rate("bandwidth.download_kb")
        widget._store_rate("bandwidth.upload_kb")
        state = _bandwidth_state(cfg)
        assert (state.download_kb, state.upload_kb) == (500, 200)
        widget._download_kb.setValue(widget._download_kb.minimum())
        widget._store_rate("bandwidth.download_kb")
        assert _bandwidth_state(cfg).download_kb is None

    def test_automatic_gives_the_number_back_when_it_is_turned_off(self, page):
        widget, cfg = page
        widget._upload_kb.setValue(200)
        widget._auto_upload.setChecked(True)
        assert _bandwidth_state(cfg).upload_auto is True
        assert not widget._upload_kb.isEnabled()
        widget._auto_upload.setChecked(False)
        assert _bandwidth_state(cfg).upload_kb == 200


class TestChooseFolders:

    def dialog_for(self, qapp, monkeypatch, pool, browser, excluded):
        from onedriveui.ui.dialogs.misc_dialogs import ChooseFoldersDialog
        from onedriveui.ui.pages.page_account import AccountPage

        selective = type("S", (), {"excluded": lambda self: excluded})()
        page = AccountPage(AccountInfo(id="a", remote="a"), config=None,
                           services={"browse": browser, "selective": selective})
        dialog = ChooseFoldersDialog(parent=page)
        dialog.page = page                  # or it is collected with its parent
        before = dialog.loaded
        page._fill_folder_tree(dialog, selective)
        return dialog, before

    def browser(self, names):
        from types import SimpleNamespace

        nodes = [SimpleNamespace(name=n, rel_path=n, is_dir=True) for n in names]
        return SimpleNamespace(children=lambda _p: nodes,
                               cached_paths={""} if names else set())

    def test_it_cannot_be_saved_before_the_listing_arrives(
            self, qapp, _isolate_home, monkeypatch, pool):
        dialog, before = self.dialog_for(
            qapp, monkeypatch, pool, self.browser(["Work"]), [])
        assert before is False
        assert dialog.loaded is True

    def test_a_failed_listing_never_becomes_saveable(
            self, qapp, _isolate_home, monkeypatch, pool):
        dialog, _ = self.dialog_for(qapp, monkeypatch, pool, self.browser([]), [])
        assert dialog.loaded is False

    def test_a_nested_exclusion_it_does_not_show_is_kept(
            self, qapp, _isolate_home, monkeypatch, pool):
        stored = ["Work/Archive"]
        dialog, _ = self.dialog_for(
            qapp, monkeypatch, pool, self.browser(["Work", "Home"]), stored)
        assert dialog.tree.excluded(stored) == stored

    def test_an_excluded_file_has_a_row_to_bring_it_back(
            self, qapp, _isolate_home, monkeypatch, pool):
        stored = ["notes.txt"]
        dialog, _ = self.dialog_for(
            qapp, monkeypatch, pool, self.browser(["Work"]), stored)
        assert dialog.tree.excluded(stored) == stored
