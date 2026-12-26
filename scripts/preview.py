#!/usr/bin/env python3
"""Open — or screenshot — the real windows, with no engine behind them.

`scripts/gallery.py` renders the *widget kit*. This renders the *windows*: the
Settings shell, the Activity Center, the setup wizard and every dialog, built
exactly as the application builds them and driven by stubs instead of a running
engine.

That separation is the point. These windows have to be inspectable without an
rclone daemon, a mount, a network or an account, because otherwise the only way
to look at the mass-delete dialog is to delete four thousand files. Every one of
them takes its services by injection, so a stub is a complete substitute.

Usage::

    python3 scripts/preview.py --list                 # what can be shown
    python3 scripts/preview.py settings               # open it on your display
    python3 scripts/preview.py --all --shot /tmp/ui   # PNG of each, offscreen
    python3 scripts/preview.py mass_delete            # one dialog
    python3 scripts/preview.py activity_problems --theme dark

Nothing here writes outside the directory `--shot` names. The config is built in
memory and never saved, so running this cannot leave a `config.json` behind.
"""

from __future__ import annotations

import argparse
import itertools
import sys
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))


def _stub_services() -> dict[str, Any]:
    """Just enough of an engine for a window to render against.

    Deliberately hand-written rather than imported from `tests.fakes`: this
    script has to keep working if the test fakes are refactored, and what it
    needs is four attributes rather than a faithful simulation.
    """
    from onedriveui.models import QuotaInfo

    class Quota:
        def current(self):
            return QuotaInfo(total=1_104_880_336_896, used=252_544_077_005,
                             free=852_336_259_891)

    class Supervisor:
        def do(self, action, **kw):
            print(f"[preview] do({action}, {kw})")

        def request_pause(self, reason, hours):
            print(f"[preview] pause({reason}, {hours})")

        def request_resume(self):
            print("[preview] resume()")

        def reclaim_orphaned_cache(self):
            return 48_200_000_000

    return {"quota": Quota(), "supervisor": Supervisor()}


def _account():
    from onedriveui.models import AccountInfo

    return AccountInfo(id="onedrive", remote="onedrive",
                       display_name="Daniel Dughman",
                       email="daniel@example.com",
                       sync_root=str(Path.home() / "OneDrive"))


def _config():
    """An in-memory config with one account. Never saved."""
    from onedriveui import config
    from tests.conftest import default_config

    return config.AppConfig.from_dict(default_config())


# ═════════════════════════════════════════════════════════════════════════════
# The windows
# ═════════════════════════════════════════════════════════════════════════════

def _settings() -> Any:
    from onedriveui.ui.settings_window import SettingsWindow

    services = _stub_services()
    return SettingsWindow(_account(), config=_config(),
                          supervisor=services["supervisor"], services=services)


def _history() -> list:
    """A week as it really looks: long runs of downloads, a few edits, errors that
    mostly fixed themselves. Newest first, dated back from now."""
    import datetime as dt

    from onedriveui.models import (
        ActivityEvent, ActivityState, ActivityVerb, IssueCode,
    )

    UP, DOWN = ActivityVerb.UPLOADED, ActivityVerb.DOWNLOADED
    DONE, ERROR = ActivityState.DONE, ActivityState.ERROR
    # Noon, so that "earlier today" is today whatever time this is run at.
    noon = dt.datetime.now().astimezone().replace(
        hour=12, minute=0, second=0, microsecond=0)
    out: list = []

    def add(minutes: float, path: str, verb=DOWN, size: int = 0, state=DONE,
            kind=None) -> None:
        when = (noon - dt.timedelta(minutes=minutes)).isoformat()
        out.append(ActivityEvent(
            id=0, account_id="", rel_path=path, name=path.rsplit("/", 1)[-1],
            verb=verb, state=state, bytes=size, size=size, error_kind=kind,
            started_at=when, completed_at=when, dedupe_key=f"{path}@{when}"))

    add(2, "Work/Clients/Northwind/Quarterly Report 2026.docx", UP, 18_400_000)
    add(6, "Finance/Budget 2026.xlsx", ActivityVerb.MODIFIED, 812_000)
    for n in range(35):
        add(12 + n / 9, f"Pictures/Camera Roll/IMG_{4200 - n}.jpg", UP,
            3_100_000 + n * 41_000)
    add(31, "Work/Contracts/Master Services Agreement - signed.pdf", UP, 2_400_000,
        ERROR, IssueCode.FILE_IN_USE)
    add(44, "Design/logo.svg", DOWN, 96_000)
    add(52, "Archive/2019 taxes.zip", ActivityVerb.FREED, 2_100_000_000)
    add(58, "Notes/old ideas.txt", ActivityVerb.DELETED)
    for n in range(214):
        add(95 + n / 12, f"Projects/atlas/src/module_{n:03}.py", DOWN, 14_000 + n * 97)
    # Failed at first, then came down: not a problem any more.
    add(131, "Videos/Team offsite.mp4", DOWN, 734_000_000)
    add(139, "Videos/Team offsite.mp4", DOWN, 0, ERROR, IssueCode.NETWORK_UNREACHABLE)
    day = 24 * 60
    add(day + 20, "Finance/Invoices/2026-114.pdf", DOWN, 240_000)
    add(day + 45, "Música/Ángel - demo.flac", UP, 31_000_000)
    for n in range(1_240):
        add(day + 90 + n / 40, f"Backup/Photos 2018/DSC_{n:04}.jpg", DOWN,
            4_800_000 + n * 911)
    add(day + 200, "Work/CON.txt", UP, 1_200, ERROR, IssueCode.RESERVED_NAME)
    add(3 * day, "Work/Roadmap.pptx", UP, 6_700_000)
    add(3 * day + 30, "Recipes/Pan de jamón.md", ActivityVerb.CREATED, 4_100)
    for n in range(12):
        add(3 * day + 60 + n, f"Books/Chapter {n + 1}.epub", DOWN, 1_900_000)
    return _numbered(out)


def _burst_history() -> list:
    """What a big copy leaves: the newest page of history is all one group."""
    events = _history()
    first = next(at for at, event in enumerate(events)
                 if event.rel_path.startswith("Backup/"))
    return events[first:]


def _long_history(count: int = 5_000) -> list:
    """As many rows as the table holds, and none of it in runs."""
    from dataclasses import replace

    once = _history()
    out = [replace(event, rel_path=f"Mixed/{at}/{event.name}",
                   dedupe_key=f"{at}")
           for at, event in enumerate(once * (count // len(once) + 1))][:count]
    return _numbered(sorted(out, key=lambda event: event.started_at, reverse=True))


def _numbered(events: list) -> list:
    from dataclasses import replace

    return [replace(event, id=len(events) - at) for at, event in enumerate(events)]


def _batches() -> tuple:
    from onedriveui.models import UploadBatch

    return (UploadBatch("Books", total=142, done=96, size=259_504_000,
                        bytes=181_200_000),
            UploadBatch("Work/Quarterly reports", total=38, done=38,
                        size=84_000_000, bytes=84_000_000))


def _moved_history() -> list:
    """Moves, renames and deletions on top of the usual history."""
    from dataclasses import replace

    from onedriveui.models import ActivityVerb

    old = _history()
    done = replace(old[0], error=None, error_kind=None, size=0, is_dir=False)

    def event(at: int, verb: ActivityVerb, path: str, source: str = "",
              is_dir: bool = False) -> Any:
        return replace(done, rel_path=path, name=path.rpartition("/")[2],
                       verb=verb, from_path=source, is_dir=is_dir,
                       dedupe_key=f"change-{at}")

    new = [event(0, ActivityVerb.MOVED, "Archive/Report.pdf", "Work/Report.pdf"),
           event(1, ActivityVerb.RENAMED, "Work/Budget final.xlsx",
                 "Work/Budget.xlsx"),
           event(2, ActivityVerb.MOVED, "Archive/2024", "2024", True),
           event(3, ActivityVerb.DELETED, "Work/Old notes.txt")]
    new += [event(at, ActivityVerb.MOVED, f"Photos/Trip/{at}.jpg", f"Inbox/{at}.jpg")
            for at in range(4, 16)]
    return _numbered(new + old)


class _Feed:
    """Stored history in a list, answering the way `ActivityFeed` does."""

    def __init__(self, events: list) -> None:
        self._events = events
        newest: dict[str, Any] = {}
        for event in events:
            if event.settles:
                newest.setdefault(event.rel_path, event)
        self._problems = [event for event in newest.values()
                          if str(event.state) == "error"]

    def problems(self) -> list:
        return self._problems

    def page(self, query: Any) -> Any:
        from onedriveui.models import ActivityFilter, ActivityPage, search_key

        events = (self._problems if query.filter is ActivityFilter.PROBLEMS
                  else self._events)
        verb, needle = query.filter.verb, search_key(query.search)
        found = [event for event in events
                 if (query.before_id is None or event.id < query.before_id)
                 and (verb is None or event.verb is verb)
                 and needle in search_key(event.rel_path)]
        return ActivityPage(events=tuple(found[:query.limit]),
                            has_more=len(found) > query.limit)


def _transfers() -> list:
    from onedriveui.models import TransferInfo

    home, cloud = "/home/u/OneDrive", "onedrive:"
    return [
        TransferInfo(name="Videos/Holiday/Lisbon by night - final cut.mp4",
                     size=1_840_000_000, bytes=791_000_000, percentage=43,
                     speed=11_200_000.0, eta=94, group="job/1",
                     src_fs=home, dst_fs=cloud),
        TransferInfo(name="Datasets/census-2025.csv", size=62_000_000,
                     bytes=5_500_000, percentage=8, speed=2_300_000.0, eta=25,
                     group="job/2", src_fs=cloud, dst_fs=home),
    ]


def _activity(*, events: Callable[[], list] = _history, moving: bool = True,
              state: str = "SYNCING", kind: str = "all", search: str = "",
              expand: str = "", scroll: int = 0, issues: int | None = None,
              uploads: tuple = ()) -> Any:
    """The flyout, with stored history behind it and transfers in flight.

    Args:
        state: The `SyncState` to show, by name.
        kind: The `ActivityFilter` to choose.
        search: What is typed in the search box.
        expand: Open the first group whose folder ends with this, and select it.
        scroll: How far down to scroll, in px.
        issues: How many sync issues are open. By default, in the WARNING state,
            as many as there are problems in the history.
        uploads: The `UploadBatch`es of folders on their way up.
    """
    from dataclasses import replace

    from onedriveui.models import RowKind, SyncState, utcnow_iso
    from onedriveui.ui.activity_center import ActivityCenter
    from tests.fakes.fake_services import FakeSupervisor, facts_for

    # The bus is shared by every window `--all` opens, and it filters by account.
    account = replace(_account(), id=f"preview-{next(_WINDOW_IDS)}",
                      last_ok_at=utcnow_iso())
    supervisor = FakeSupervisor(account)
    window = ActivityCenter(account, supervisor=supervisor,
                            quota=_stub_services()["quota"], activity=_Feed(events()))
    model = window.model()
    if moving:
        model.set_live(_transfers())
    facts: dict[str, Any] = {}
    if moving:
        facts = {"transfers_active": 2, "uploads_in_progress": 0, "uploads_queued": 5}
    if issues is None and state == "WARNING":
        issues = model.problem_count()
    if issues is not None:
        facts["issues_error"] = issues
    window.set_state(SyncState[state], facts_for(
        SyncState[state], account_id=account.id, **facts))

    feed = window.feed()
    feed.filter_bar().set_value(kind)
    if search:
        feed.search_box().setText(search)
    if expand:
        row = next(at for at in range(model.rowCount())
                   if model.kind_at(at) is RowKind.GROUP
                   and model.path_at(at).endswith(expand))
        model.toggle(row)
        feed.list_view().setCurrentIndex(model.index(row, 0))
    window.upload_panel().set_batches(uploads)
    window.adjust_height()
    if scroll:
        from PySide6.QtCore import QTimer

        QTimer.singleShot(200, lambda: feed.list_view().verticalScrollBar()
                          .setValue(scroll))
    return window


_WINDOW_IDS = itertools.count(1)
#: The windows the menus below belong to, which would otherwise be collected.
_OWNERS: list[Any] = []


def _row_menu(name: str) -> Any:
    """The menu of the first row whose name contains `name`."""
    window = _activity()
    _OWNERS.append(window)
    model = window.model()
    return window.feed().menu_for(next(
        at for at in range(model.rowCount()) if name in model.row_at(at).name))


def _pause_menu() -> Any:
    window = _activity()
    _OWNERS.append(window)
    return window.pause_menu()


def _wizard(page: str = "welcome") -> Any:
    """The setup wizard, opened on `page`.

    The welcome screen is the one the user sees first and the least
    interesting to look at: it is a title and an email box. The folder and
    tutorial pages are where the wizard actually says something, so they are
    reachable by name rather than by clicking Next four times.
    """
    from onedriveui.ui.wizard import PAGES, SetupWizard

    wizard = SetupWizard(_account(), config=_config(),
                         services=_stub_services())
    while wizard.current_key != page and wizard.current_key != PAGES[-1]:
        wizard.next_page()
    return wizard


WINDOWS: dict[str, Callable[[], Any]] = {
    "settings": _settings,
    "activity": _activity,
    "activity_idle": lambda: _activity(moving=False, state="UP_TO_DATE"),
    "activity_expanded": lambda: _activity(expand="Camera Roll"),
    "activity_scrolled": lambda: _activity(moving=False, state="UP_TO_DATE",
                                           scroll=430),
    "activity_uploads": lambda: _activity(kind="uploads"),
    "activity_problems": lambda: _activity(kind="problems", state="WARNING"),
    "activity_issues": lambda: _activity(issues=2),
    "activity_other_issue": lambda: _activity(
        events=list, moving=False, kind="problems", state="WARNING", issues=1),
    "activity_burst": lambda: _activity(events=_burst_history, moving=False,
                                        state="UP_TO_DATE"),
    "activity_no_problems": lambda: _activity(
        events=list, moving=False, kind="problems", state="UP_TO_DATE"),
    "activity_search": lambda: _activity(search="angel"),
    "activity_no_match": lambda: _activity(search="invoice 2031"),
    "activity_empty": lambda: _activity(events=list, moving=False,
                                        state="UP_TO_DATE"),
    "activity_paused": lambda: _activity(moving=False, state="PAUSED_MANUAL"),
    "activity_metered": lambda: _activity(moving=False, state="PAUSED_METERED"),
    "activity_folders": lambda: _activity(uploads=_batches()),
    "activity_moves": lambda: _activity(
        events=_moved_history, moving=False, state="UP_TO_DATE",
        uploads=_batches()[1:]),
    "activity_long": lambda: _activity(events=_long_history),
    "activity_menu": lambda: _row_menu("Quarterly"),
    "activity_group_menu": lambda: _row_menu("35 files"),
    "activity_pause_menu": _pause_menu,
    "wizard": _wizard,
    "wizard_folder": lambda: _wizard("folder"),
    "wizard_tutorial": lambda: _wizard("tutorial"),
    "wizard_done": lambda: _wizard("done"),
}


# ═════════════════════════════════════════════════════════════════════════════
# The dialogs
# ═════════════════════════════════════════════════════════════════════════════

def _dialogs() -> dict[str, Callable[[], Any]]:
    from onedriveui.ui.dialogs.file_dialogs import (
        ConflictDialog,
        DownloadAllDialog,
        FreeUpSpaceDialog,
        ShareDialog,
        VersionHistoryDialog,
    )
    from onedriveui.ui.dialogs.misc_dialogs import (
        ChooseFoldersDialog,
        DiskUsageNoteDialog,
        QuitDialog,
        VaultDialog,
    )
    from onedriveui.ui.dialogs.sync_dialogs import (
        FirstDeleteDialog,
        MassDeleteDialog,
        ResetDialog,
        ResyncDialog,
        StopBackupDialog,
        UnlinkDialog,
    )

    return {
        # The one worth looking at first: its PRIMARY button is "Restore files".
        "mass_delete": lambda: MassDeleteDialog(4231),
        "first_delete": lambda: FirstDeleteDialog("holiday.jpg"),
        "resync": ResyncDialog,
        "unlink": UnlinkDialog,
        "reset": ResetDialog,
        "stop_backup": lambda: StopBackupDialog("Desktop",
                                                offer_this_computer_only=True),
        "free_up": lambda: FreeUpSpaceDialog(48_200_000_000),
        "download_all": lambda: DownloadAllDialog(252_544_077_005),
        # "Remove link" is present and DISABLED, with its reason.
        "share": lambda: ShareDialog("Documents/Quarterly Report.docx"),
        "versions": lambda: VersionHistoryDialog("Documents/Report.docx"),
        "conflict": lambda: ConflictDialog("Budget.xlsx", "Budget-laptop.xlsx"),
        "quit": QuitDialog,
        "choose_folders": ChooseFoldersDialog,
        "vault": VaultDialog,
        "disk_usage": DiskUsageNoteDialog,
    }


def apply_theme(app: Any, *, dark: bool) -> None:
    """Install the stylesheet exactly as `app.py` does.

    Not optional decoration. Qt applies a stylesheet to widgets as they are
    polished, so a window built before the sheet is installed keeps Fusion's
    defaults for the rest of its life — the visible symptom is a half-styled
    window, dark cards on a light background, which looks like a design bug in
    the window rather than a missing call in the harness.

    `ThemeManager.apply()` is deliberately not used: it calls
    `setStyle("Fusion")`, which would replace the `FocusRingStyle` proxy and
    take the two-tone focus ring with it.
    """
    from onedriveui.models import ThemeMode
    from onedriveui.ui import icons, qss, theme
    from onedriveui.ui.widgets.controls import FocusRingStyle

    qss.ensure_fusion(app)
    app.setStyle(FocusRingStyle(app.style()))

    manager = theme.ThemeManager(app)
    manager.set_mode(ThemeMode.DARK if dark else ThemeMode.LIGHT)
    manager.start()
    # The palette, which `apply()` would have set and which the sheet does not
    # replace: QSS never paints a QScrollArea's viewport or a QStackedWidget's
    # backdrop, so without this a dark shot comes out with dark cards floating
    # on Fusion's light `Window` — the harness looking like a theme bug.
    manager.apply_palette(app)
    theme.invalidate_detection()
    qss.invalidate()
    icons.clear_cache()
    qss.apply(app, dark=dark)
    globals()["_MANAGER"] = manager        # keep it alive for the session


_MANAGER: Any = None


def settle(app: Any, ms: int) -> None:
    """Pump the event loop for `ms`, then let the widgets repaint.

    A screenshot taken the instant a window is shown catches its animations
    mid-flight: `ToggleSwitch` slides its knob over 150 ms, so a switch that is
    ON renders as OFF and the shot documents a state the application never had.
    Waiting is not politeness, it is correctness.
    """
    from PySide6.QtCore import QElapsedTimer
    from PySide6.QtWidgets import QApplication

    clock = QElapsedTimer()
    clock.start()
    while clock.elapsed() < ms:
        app.processEvents()
    # Qt hands the keyboard to the first focusable widget when a window is
    # shown, so without this every shot carries a focus ring on whatever
    # happens to be first in the tab order.
    focused = QApplication.focusWidget()
    if focused is not None:
        focused.clearFocus()
        app.processEvents()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Open or screenshot OneDriveUI's windows, with no engine.")
    parser.add_argument("name", nargs="?", help="which window or dialog")
    parser.add_argument("--list", action="store_true", help="list them all")
    parser.add_argument("--all", action="store_true", help="every one of them")
    parser.add_argument("--shot", metavar="DIR",
                        help="render to PNG instead of opening (implies offscreen)")
    parser.add_argument("--theme", choices=("light", "dark"), default="light")
    parser.add_argument("--dpr", type=float, default=1.0,
                        help="render shots at this device pixel ratio (2 = HiDPI)")
    parser.add_argument("--settle", type=int, default=600, metavar="MS",
                        help="pump the event loop this long before grabbing")
    args = parser.parse_args(argv)

    if args.shot:
        import os

        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        # HiDPI the way a HiDPI screen does it: the window keeps its logical
        # size and every primitive — text, the SVG glyphs, the toggle tracks —
        # is painted at `dpr` times the resolution, which is what makes a
        # screenshot legible on a retina display. It must be set before
        # QApplication exists, because that is when Qt reads it.
        if args.dpr and args.dpr != 1.0:
            os.environ["QT_SCALE_FACTOR"] = str(args.dpr)

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    apply_theme(app, dark=args.theme == "dark")

    everything = {**WINDOWS, **_dialogs()}

    if args.list or (not args.name and not args.all):
        print("windows:", " ".join(sorted(WINDOWS)))
        print("dialogs:", " ".join(sorted(_dialogs())))
        return 0

    names = sorted(everything) if args.all else [args.name]
    unknown = [n for n in names if n not in everything]
    if unknown:
        print(f"unknown: {', '.join(unknown)}", file=sys.stderr)
        return 2

    built = []
    for name in names:
        widget = everything[name]()
        widget.setWindowTitle(f"OneDriveUI — {name}")
        widget.show()
        built.append((name, widget))

    if not args.shot:
        return int(app.exec())

    out = Path(args.shot)
    out.mkdir(parents=True, exist_ok=True)
    settle(app, args.settle)
    for name, widget in built:
        settle(app, 120)
        path = out / f"{name}-{args.theme}.png"
        shot = widget.grab()
        shot.setDevicePixelRatio(1.0)
        shot.save(str(path), "PNG")
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
