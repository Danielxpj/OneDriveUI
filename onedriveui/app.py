"""The composition root: where every object is made, in the one order that works.

Start-up order is not a style question here. Six of the steps below fail — some
loudly, some silently — if they happen in the wrong place, and every one of them
was found the hard way:

1. **``QApplication`` before anything Qt.** ``QSystemTrayIcon.isSystemTrayAvailable()``
   *segfaults* without one, and it is exactly the sort of question start-up code
   asks early.
2. **Logging before anything that can fail.** A crash during step 3 with no
   handler installed produces a traceback on a stderr nobody is reading, from a
   process launched by systemd.
3. **The GLib pump before D-Bus.** Notifications, the network monitor and the
   power monitor all ride ``GLib.MainContext.iteration()`` driven by a
   ``QTimer``. Without the pump they connect, report nothing, and never error.
4. **Config before the database.** The database's location comes from config,
   and a default-constructed one would put it somewhere the user did not choose.
5. **The database writer before any repository call.** Every repository submits
   to it; called first, they start one of their own on the wrong thread and the
   thread-affinity guard refuses every later write.
6. **The supervisor last.** It ticks immediately on ``start()``, and a tick that
   reaches a half-built service is the one class of bug that only appears on a
   slow machine.

:data:`STARTUP_ORDER` states that order and a test asserts the code follows it,
because a comment describing an ordering constraint is a comment that will be
violated within a month.

The headless path matters as much as the GUI one. ``onedriveui --state`` builds
everything down to the supervisor, prints one ``SyncState``, and exits — no
window, no tray, no notifier. That is milestone M1, and it is also the only way
to ask what the engine thinks from a script or a bug report.

The wiring of one account's engine, and first-run setup, live in
:mod:`onedriveui.compose`. This module owns the application's lifetime and its
windows.
"""

from __future__ import annotations

import logging
import signal
import sys
import traceback
from typing import Any, Final

from onedriveui import applog, config, paths
from onedriveui.bus import BUS
from onedriveui.compose.build import build_engine
from onedriveui.compose.engine import LIVE_POLLERS, Engine
from onedriveui.compose.ipc_bridge import stop_ipc
from onedriveui.compose.projections import _bandwidth_state
from onedriveui.compose.service_manager import SystemdAdapter  # noqa: F401 - re-exported
from onedriveui.data import db
from onedriveui.data.writer import WRITER
from onedriveui.models import PAUSED_STATES, AccountInfo

log = logging.getLogger(__name__)

__all__ = ["Application", "STARTUP_ORDER", "install_crash_handler", "build_engine"]

#: The order the constructor must follow. Asserted by
#: `tests/test_app.py::test_startup_order_matches_the_code`, because an ordering
#: constraint that lives only in a comment is one that gets violated.
STARTUP_ORDER: Final[tuple[str, ...]] = (
    "qt",           # QApplication: isSystemTrayAvailable() segfaults without one
    "logging",      # before anything that can fail
    "glib_pump",    # before any D-Bus consumer
    "config",       # the database's location comes from it
    "theme",        # the stylesheet, before any widget is built
    "database",     # the writer, before any repository call
    "platform",     # power, notifier, IPC
    "rc",           # daemon supervisor, mount controller
    "services",     # pause, quota, issues, activity, pinner, …
    "supervisor",   # last: it ticks immediately
    "ui",           # tray and windows, only in GUI mode
)


def install_crash_handler() -> None:
    """Route uncaught exceptions into the log before they reach stderr.

    Under systemd stderr goes to the journal in a form nobody correlates with
    the application's own log, and in a GUI session it goes nowhere at all. A
    crash that leaves no diagnosable trace is a crash that gets reported as
    "it just stopped working".

    Qt's own slot exceptions are included: PySide6 prints them and *continues*,
    so a broken signal handler otherwise degrades the application silently for
    the rest of the session.
    """
    previous = sys.excepthook

    def handler(kind, value, tb):  # pragma: no cover - only on a real crash
        log.critical("uncaught %s: %s\n%s", kind.__name__, value,
                     "".join(traceback.format_exception(kind, value, tb)))
        previous(kind, value, tb)

    sys.excepthook = handler


#: `Notice.severity` is a plain string; the InfoBar wants its own enum.
_BANNER_SEVERITY: dict[str, str] = {
    "error": "ERROR", "warning": "WARNING", "info": "INFORMATIONAL",
}


#: Where `ui.window_geometry` keeps the Activity Center's width and height.
_ACTIVITY_GEOMETRY = "activity_center"


def _show_banner(window: Any, notice: Any) -> None:
    """Render one `Notice` in the Activity Center, or clear the banner.

    The two sides were built to fit and never joined: `Notice` carries
    `(action, label)` pairs whose `action` is a `RecoveryAction` value, and
    `ActivityCenter.set_banner(actions=…)` emits exactly that back on
    `BUS.notification_action`, where `NoticeCenter._on_toast_action` turns it
    into `do()`. The whole loop existed except for this connection.
    """
    from onedriveui.ui.widgets.containers import InfoBarSeverity

    if notice is None:
        window.clear_banner()
        return
    severity = getattr(InfoBarSeverity,
                       _BANNER_SEVERITY.get(str(notice.severity), "INFORMATIONAL"))
    window.set_banner(notice.title, notice.detail, severity=severity,
                      actions=tuple(notice.actions),
                      key=str(getattr(notice.code, "value", notice.code)),
                      closable=bool(notice.dismissible))


class Application:
    """The GUI application: engine, tray, windows.

    Args:
        argv: Command-line arguments, for ``QApplication``.
        headless: Build the engine and no UI at all.
    """

    NAME: Final = "OneDriveUI"

    def __init__(self, argv: list[str] | None = None, *,
                 headless: bool = False) -> None:
        self.headless = headless
        self._engines: dict[str, Engine] = {}
        self._tray: dict[str, Any] = {}
        self._windows: dict[str, Any] = {}
        self._pump: Any = None
        #: `start()` may run twice — once for the wizard, once for real.
        self._bus_connected = False
        self.theme: Any = None
        self.qt: Any = None

        # 1. Qt, before anything that touches it.
        self._start_qt(argv or [])
        # 2. Logging, before anything that can fail.
        self._start_logging()
        # 3. The GLib pump, before any D-Bus consumer.
        self._start_pump()
        # 4. Config — the theme's accent source and the database's location
        #    both come from it.
        self.config = config.load()
        # 5. The theme, before any widget is built.
        self._start_theme()
        # 6. The database writer, before any repository call.
        # `integrity_check` says "Run once at startup, before DbWriter opens its
        # connection" and had no caller anywhere. A `state.db` damaged by a
        # power cut therefore made every future launch fail on the first query,
        # permanently, with no way out but deleting the file by hand — while the
        # repair that renames it aside and recreates it sat right there.
        try:
            if not db.integrity_check(paths.db_file()):
                log.warning("state.db was corrupt; it has been set aside and a "
                            "fresh one created")
        except Exception:  # noqa: BLE001 - a failed check must not block start-up
            log.warning("could not verify state.db", exc_info=True)
        # `WRITER`, not a second `DbWriter`. The data layer's `_w(None)` falls
        # back to that module singleton, and it was never started — so every
        # repository call made without an explicit writer raised SafetyRefusal
        # into a swallowing `except`. "Don't show this again" was the visible
        # casualty: the tick was recorded nowhere and the dialog came back every
        # time. Two writer threads on one SQLite file was the other half of it.
        self.writer = WRITER
        self.writer.start_writer()

    # ═════════════════════════════════════════════════════════════════════════
    # Start-up steps
    # ═════════════════════════════════════════════════════════════════════════

    def _start_qt(self, argv: list[str]) -> None:
        """A ``QApplication`` — or ``QCoreApplication`` when headless.

        First, unconditionally. ``QSystemTrayIcon.isSystemTrayAvailable()``
        segfaults without one, and ``QTimer`` (which the GLib pump is) needs an
        event loop to attach to.
        """
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtWidgets import QApplication

        existing = QCoreApplication.instance()
        # Adopt an existing instance rather than failing — `_run_gui` creates
        # one before us so the single-instance guard can run before any database
        # is opened — but still apply our identity to it. Returning early here
        # skipped `setDesktopFileName`, which is what links our windows to the
        # .desktop entry: without it the shell shows "python3".
        self.qt = existing if existing is not None else (
            QCoreApplication(argv) if self.headless else QApplication(argv))
        self.qt.setApplicationName(self.NAME)
        if not self.headless and hasattr(self.qt, "setDesktopFileName"):
            # `setDesktopFileName` is a QGuiApplication method: it is what links
            # a window to its .desktop entry, so GNOME shows our name and icon
            # rather than "python3". A QCoreApplication has no windows and no
            # such attribute.
            self.qt.setDesktopFileName("onedriveui")
            # Closing the last window must not quit: this application lives in
            # the tray, and a user who closes the Activity Center has not asked
            # to stop syncing.
            self.qt.setQuitOnLastWindowClosed(False)

    def _start_theme(self) -> None:
        """Install the Fluent style, the stylesheet and the focus-ring proxy.

        **Before any widget is built**, which is why it sits ahead of every
        service. Qt applies a stylesheet to widgets as they are polished, so a
        window constructed before the sheet is installed keeps Fusion's defaults
        for the rest of its life — and the symptom is a half-styled window (dark
        cards on a light background) rather than an error anyone would notice in
        a log.

        It sits *after* config because the accent source is a setting.

        Two things go in, in this order:

        * ``FocusRingStyle``, a proxy style that replaces Qt's dotted focus
          rectangle with the Fluent two-tone ring. It has to be installed before
          ``ThemeManager.apply()``, because that calls ``setStyle("Fusion")``
          and would otherwise throw the proxy away.
        * The ``ThemeManager``, which owns light/dark, the accent, and the
          portal subscription that notices the user changing either.

        Headless mode skips it: there are no widgets, and ``QCoreApplication``
        has no ``setStyle``.
        """
        if self.headless:
            return
        try:
            from onedriveui.ui import qss
            from onedriveui.ui.theme import ThemeManager
            from onedriveui.ui.widgets.controls import FocusRingStyle

            qss.ensure_fusion(self.qt)
            self.qt.setStyle(FocusRingStyle(self.qt.style()))

            self.theme = ThemeManager(self.qt)
            self.theme.set_use_system_accent(
                self.config.get("app.accent_source", "onedrive") == "system")
            self.theme.start()
            # Not `ThemeManager.apply()`: it calls `setStyle("Fusion")`, which
            # would replace the proxy installed two lines up and silently take
            # the focus ring with it.
            qss.apply(self.qt, dark=self.theme.is_dark())
        except Exception:  # noqa: BLE001 - an unstyled window beats no window
            log.warning("could not install the theme; the UI will use Qt's "
                        "defaults", exc_info=True)

    def _start_logging(self) -> None:
        install_crash_handler()
        try:
            applog.install()
        except Exception:  # noqa: BLE001 - never fail to start over logging
            logging.basicConfig(level=logging.INFO)
            log.warning("could not install the application log", exc_info=True)

    def _start_pump(self) -> None:
        """The timer that drives ``GLib.MainContext.iteration()`` if Qt does not.

        **Load-bearing, not an optimisation.** PySide6's ``QDBusArgument``
        cannot marshal the ``uint32`` that
        ``org.freedesktop.Notifications.Notify`` requires, so QtDBus cannot send
        a notification at all and everything D-Bus goes through Gio instead.
        Gio needs a GLib main context to be iterated, and Qt owns the loop —
        hence the pump. Without it, notifications, the network monitor and the
        power monitor all connect, report nothing, and never raise.
        """
        try:
            from onedriveui.platform import glibpump

            self._pump = glibpump.ensure_started()
        except Exception:  # noqa: BLE001
            log.warning("the GLib pump did not start; notifications and the "
                        "network/power monitors will be inert", exc_info=True)

    # ═════════════════════════════════════════════════════════════════════════
    # Accounts
    # ═════════════════════════════════════════════════════════════════════════

    def accounts(self) -> list[AccountInfo]:
        """Every configured account that is **enabled**.

        `enabled` is not decoration: `start()` builds an engine, a tray icon and
        a mount unit for everything this returns. An account switched off in
        Settings that still came back from here would put a second icon in the
        tray and a second FUSE mount on the disk — which is exactly what a
        left-over entry did, with the mount pointed at a live remote somebody
        else was already mounting.
        """
        out: list[AccountInfo] = []
        for entry in getattr(self.config, "accounts", []) or []:
            to_info = getattr(entry, "to_account_info", None)
            if not callable(to_info):
                continue
            info = to_info()
            if not getattr(info, "enabled", True):
                log.info("account %s is disabled; no engine, tray or mount",
                         info.id)
                continue
            out.append(info)
        return out

    def engine_for(self, account: AccountInfo) -> Engine:
        """Build (or fetch) the engine for one account."""
        engine = self._engines.get(account.id)
        if engine is None:
            engine = build_engine(account, cfg=self.config, writer=self.writer,
                                  headless=self.headless)
            self._engines[account.id] = engine
        return engine

    # ═════════════════════════════════════════════════════════════════════════
    # Running
    # ═════════════════════════════════════════════════════════════════════════

    def start(self) -> None:
        """Start every account's engine, and the UI unless headless.

        The order per account is: build the UI, bring the daemon and mount up,
        then start ticking. The supervisor goes **last** because it ticks
        immediately — a tick that reaches a half-built service is the class of
        bug that only shows up on a slow machine, or on somebody else's — and
        the bring-up goes before it so the first tick sees a daemon that is at
        least trying, rather than one nothing ever started.
        """
        self._sync_autostart()
        # Guarded: `start()` runs a second time when first-run setup finishes,
        # and a duplicate connection would deliver every config change twice.
        if not self._bus_connected:
            BUS.config_changed.connect(self._on_config_changed)
            self._bus_connected = True

        # A first run has no account, and therefore nothing to start. The setup
        # wizard exists for exactly this and was constructed by no production
        # code path at all, so a fresh install showed no window, no tray icon
        # and no way to sign in — it simply did nothing and exited. Headless
        # commands are exempt: `--state` answers a question, and popping a
        # seven-page dialog in front of someone who asked one is not an answer.
        if not self.headless and not self.accounts():
            self._run_wizard()
            return

        for account in self.accounts():
            engine = self.engine_for(account)
            if not self.headless:
                self._build_ui(account, engine)
            # Re-point the live view whenever the mount comes back. A mount
            # restart keeps the unit and therefore the port, but a re-provision
            # (`ensure_mounted`, which the wizard can reach after engines
            # exist) picks a fresh one — and pollers left aiming at the old port
            # would report a healthy mount as silent forever. `attach_live()`
            # is idempotent, so re-running it costs a re-point and nothing else.
            BUS.mount_health.connect(
                lambda acc_id, health, e=engine: self._on_mount_health(
                    acc_id, health, e))
            # Slow the pollers while sync is paused. Both accept `set_paused`
            # and neither was ever told, so `TICK_PAUSED_MS` was dead and a
            # paused account kept polling the mount two or three times a second
            # to watch a queue that is deliberately not moving.
            BUS.state_changed.connect(
                lambda _old, new, facts, e=engine: self._on_state_paused(
                    new, facts, e))
            if self.headless:
                self._came_up(engine, engine.bring_up())
            else:
                engine.bring_up_in_background(
                    lambda problems, e=engine: self._came_up(e, problems))

    def _came_up(self, engine: Engine, problems: list[str]) -> None:
        """Start ticking, now that everything is up or is known not to be."""
        for problem in problems:
            log.warning("%s did not come up — %s", engine.account.id, problem)
        if engine.mount_problem is not None:
            # Its Reconnect button is the only thing that tries again.
            engine.supervisor.report_mount_problem(
                getattr(engine.mount_problem, "invariant", ""),
                str(engine.mount_problem))
        engine.supervisor.start()

    def _run_wizard(self) -> None:
        """Show first-run setup, and start for real once it finishes.

        The wizard writes the account into `config.json`; when it reports back,
        the config is re-read and `start()` runs again — this time with an
        account to build an engine for.
        """
        from onedriveui.compose.first_run import run_first_run

        run_first_run(self)

    def _on_state_paused(self, state: Any, facts: Any, engine: Any) -> None:
        """Tell this account's pollers whether sync is paused."""
        if facts.account_id and facts.account_id != engine.account.id:
            return
        paused = state in PAUSED_STATES
        for name in LIVE_POLLERS:
            poller = engine.services.get(name)
            if poller is None:
                continue
            try:
                poller.set_paused(paused)
            except Exception:  # noqa: BLE001 - cadence is not worth a crash
                log.debug("could not set the %s cadence", name, exc_info=True)

    def _on_mount_health(self, account_id: str, health: Any, engine: Any) -> None:
        """Re-attach the pollers when this account's mount is serving again."""
        from onedriveui.models import MountHealth

        if account_id != engine.account.id or health is not MountHealth.UP:
            return
        engine.attach_live()

    def _on_config_changed(self, key: str) -> None:
        """Config keys whose effect lives outside the config file."""
        if key in ("app.autostart", "app.autostart_method"):
            self._sync_autostart()
        elif key.startswith("bandwidth."):
            self._apply_bandwidth()

    def _apply_bandwidth(self) -> None:
        """Push the configured limit to every daemon, now.

        The limit was computed once when the engine was built and applied once
        when the mount came up, so moving the spinner wrote `config.json` and
        changed nothing until the next launch. `core/bwlimit` takes effect
        immediately, which is the whole reason it exists.
        """
        state = _bandwidth_state(self.config)
        for engine in self._engines.values():
            engine.desired_bandwidth = state
            # A user change always applies, whatever the launch already sent.
            engine._bandwidth_applied = True
            bandwidth = engine.services.get("bandwidth")
            pool = engine.services.get("pool")
            if bandwidth is None:
                continue
            if pool is not None:
                pool.submit(bandwidth.apply, state, kind="rc")
            else:
                bandwidth.apply(state)

    def _sync_autostart(self) -> None:
        """Make the disk agree with ``app.autostart``.

        The *Start OneDrive when I sign in* switch writes its dotted key and
        nothing else — every control on that Settings page goes through one
        uniform ``_write``, which is what keeps "immediate apply" a property of
        the page rather than something each toggle remembers. Turning that key
        into a systemd unit or an XDG entry is the composition root's job, and
        it belongs here for two reasons: the toggle has no business knowing what
        a unit file is, and only a reconcile at start-up can fix a machine whose
        config says ``true`` while the disk holds neither mechanism — the state
        a restored backup, or a config written by a script, leaves behind.

        Never raises. An autostart entry that could not be written is worth a
        log line and nothing more; refusing to start the client over it would
        trade a missing convenience for a missing client.
        """
        if self.headless:
            # `--state` and friends answer a question and exit. Installing a
            # login unit as a side effect of one is not what was asked for.
            return
        from onedriveui.platform import autostart

        want = bool(self.config.get("app.autostart", False))
        wanted_method = str(self.config.get("app.autostart_method",
                                            autostart.METHOD_SYSTEMD))
        try:
            installed = autostart.method()
            target = wanted_method if want else autostart.METHOD_NONE
            if installed == target:
                return
            now = autostart.set_enabled(want, wanted_method)
            log.info("autostart reconciled: %s -> %s", installed, now)
        except Exception:  # noqa: BLE001 - never fail to start over autostart
            log.warning("could not apply app.autostart=%s (%s)", want,
                        wanted_method, exc_info=True)

    def _build_ui(self, account: AccountInfo, engine: Engine) -> None:
        from onedriveui.ui.notices import NoticeCenter
        from onedriveui.ui.tray import TrayItem, available

        notices = NoticeCenter(
            account, notifier=engine.services.get("notifier"),
            supervisor=engine.supervisor,
            config_get=lambda key, default=None: self.config.get(key, default))
        notices.connect_bus()
        engine.services["notices"] = notices

        if not available():
            # No tray means the only affordance would be invisible. The Activity
            # Center window is opened instead, so the application is reachable.
            log.warning("no system tray on this session; opening the Activity "
                        "Center instead")
            self.open_activity(account.id)
            return

        tray = TrayItem(account, supervisor=engine.supervisor)
        tray.activity_requested.connect(self.open_activity)
        tray.settings_requested.connect(self.open_settings)
        tray.quit_requested.connect(self.quit)
        tray.show()
        self._tray[account.id] = tray

    def open_activity(self, account_id: str) -> Any:
        """Show the Activity Center for an account.

        Through :meth:`ActivityCenter.open_`, never a bare ``show()``. The
        window is a flyout, and everything that makes it one lives in `open_`:
        it re-reads the supervisor, re-measures its own height, and moves itself
        to the bottom right of the work area. A ``show()`` skips all three, so
        the flyout appears wherever the compositor last left it, carrying the
        state it was built with — and asking for it a second time while it is
        already up does nothing at all, because ``show()`` on a visible window
        is a no-op and Mutter is free to ignore ``raise_()`` on a ``Qt.Tool``
        surface. Re-opening an open flyout re-places and refreshes it.
        """
        from onedriveui.ui.activity_center import ActivityCenter

        engine = self._engines.get(account_id)
        if engine is None:
            return None
        window = self._windows.get(account_id)
        if window is None:
            window = ActivityCenter(engine.account, supervisor=engine.supervisor,
                                    quota=engine.services.get("quota"),
                                    activity=engine.services.get("activity"),
                                    uploads=engine.services.get("uploads"),
                                    size=self._activity_size(account_id))
            window.size_chosen.connect(
                lambda w, h, a=account_id: self._keep_activity_size(a, w, h))
            # Without these the header gear and the footer's Settings and Help
            # buttons emit into nothing — they look like dead controls, because
            # that is exactly what they are. The window declares the signals;
            # only the composition root knows what a window is.
            window.settings_requested.connect(
                lambda _=None, a=account_id: self.open_settings(a))
            window.help_requested.connect(self._open_help)

            # The recovery banner. `NoticeCenter.set_banner()` emits
            # `banner_changed` on every state change and nothing was listening,
            # so the flyout offered no way out of ERROR or NEEDS_ATTENTION: the
            # notice router knew the fix, computed the buttons, and published
            # them into a signal with no subscriber.
            notices = engine.services.get("notices")
            if notices is not None:
                notices.banner_changed.connect(
                    lambda notice, w=window: _show_banner(w, notice))
                _show_banner(window, notices.banner())

            self._windows[account_id] = window
        window.open_()
        return window

    def _activity_size(self, account_id: str) -> tuple[int, int]:
        """The size the user gave the Activity Center, 0 for a side they did not."""
        stored = self.config.get("ui.window_geometry", {}, account_id=account_id)
        size = stored.get(_ACTIVITY_GEOMETRY) if isinstance(stored, dict) else None
        try:
            width, height = (max(0, int(side)) for side in size)
        except (TypeError, ValueError):
            return 0, 0
        return width, height

    def _keep_activity_size(self, account_id: str, width: int, height: int) -> None:
        """Store it. A size that cannot be saved is only lost at the next start."""
        from onedriveui import config

        stored = self.config.get("ui.window_geometry", {}, account_id=account_id)
        geometry = {**(stored or {}), _ACTIVITY_GEOMETRY: [width, height]}
        try:
            if self.config.set("ui.window_geometry", geometry,
                               account_id=account_id):
                config.save(self.config, emit=False)
        except Exception:  # noqa: BLE001 - never lose the window over its size
            log.warning("could not save the Activity Center's size", exc_info=True)

    def _open_help(self) -> None:
        """Help & Settings — the web documentation, in a browser."""
        from onedriveui.constants import WEB_ROOT
        from onedriveui.platform import desktop

        desktop.open_url(WEB_ROOT)

    def open_settings(self, account_id: str) -> Any:
        """Show the Settings window for an account."""
        from onedriveui.ui.settings_window import SettingsWindow

        engine = self._engines.get(account_id)
        if engine is None:
            return None
        key = f"settings:{account_id}"
        window = self._windows.get(key)
        if window is None:
            window = SettingsWindow(engine.account, config=self.config,
                                    supervisor=engine.supervisor,
                                    services=engine.services)
            self._windows[key] = window
        window.show()
        window.raise_()
        return window

    #: `quit()` left a worker behind that is waiting for a mount which does not
    #: answer. Qt would wait for it too, so leave with ``os._exit()``.
    stuck: bool = False

    def exec(self) -> int:
        """Run the event loop until something calls :meth:`quit`."""
        self._install_signals()
        return int(self.qt.exec())

    def _install_signals(self) -> None:
        """SIGTERM and SIGINT stop the engine before Qt tears the process down.

        systemd sends SIGTERM on logout. Without this the process dies with the
        mount still up and in-flight activity rows still marked ``inflight`` —
        which the next start-up correctly reports as ``interrupted``, but which
        is avoidable and looks alarming.
        """
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, lambda *_: self.quit())
            except (ValueError, OSError):
                pass          # not the main thread; the caller handles it

    def quit(self) -> None:
        """Stop every engine and leave the loop."""
        log.info("shutting down")
        # ARCHITECTURE §7.5, in order. The Nautilus socket first: a command that
        # arrived later would reach an engine already taken apart.
        try:
            stop_ipc()
        except Exception:  # noqa: BLE001 - we are exiting either way
            log.debug("could not stop the IPC server", exc_info=True)

        # Step 1: `engine.stop()` rather than
        # `engine.supervisor.stop()`: the engine also stops the transfer poller
        # and the VFS probe, each of which owns a QTimer and may have a request
        # in flight. Stopping only the supervisor left both polling the mount
        # while the rest of the application was being torn down around them, and
        # a reply landing in a half-dismantled engine is the classic
        # shutdown crash.
        for engine in self._engines.values():
            try:
                engine.stop()
            except Exception:  # noqa: BLE001 - we are exiting either way
                log.debug("could not stop the engine for %s",
                          engine.account.id, exc_info=True)

        # Step 2: cancel every IOPool token and wait for the workers. Without
        # this a hydration or a cache walk keeps reading through the FUSE mount
        # while the process is closing its database behind it.
        try:
            from onedriveui.platform import iopool

            self.stuck = not iopool.instance().shutdown()
        except Exception:  # noqa: BLE001
            log.debug("could not stop the IO pool", exc_info=True)

        for tray in self._tray.values():
            tray.hide()
        if self._pump is not None:
            from onedriveui.platform import glibpump

            glibpump.shutdown()
        if self.writer is not None:
            self.writer.stop()
        BUS.log_line.emit("shutdown")
        self.qt.quit()
