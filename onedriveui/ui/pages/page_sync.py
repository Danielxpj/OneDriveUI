""""Sync and back up" — the page where most of the settings live.

Three things here are worth knowing before reading the code.

**Every change applies immediately.** There is no Apply button: a toggle writes
``config.json`` atomically and emits ``config_changed`` with its dotted key, and
the engine reads it on the next tick. A settings window with an Apply button is
one that can be closed with unsaved changes still in it.

**Bandwidth limits are global, and the page says so.** ``core/bwlimit`` is
process-wide, so a limit set "for this account" throttles every account on the
device. Rather than pretend otherwise or quietly apply it,
:data:`~onedriveui.strings.SETTINGS.BANDWIDTH_GLOBAL_NOTE` sits under the
control.

**The Files On-Demand buttons are confirmed.** "Free up space" and "Download all
files" both do something large and slow that is annoying to undo, so each is a
dialog with the size in it rather than a button that starts immediately.

And the rule that governs the whole page: a control that cannot work on Linux is
**disabled with its reason inline**, never hidden. A missing control makes the
user hunt for a feature they know exists; a disabled one with a sentence tells
them what is true.
"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QLabel,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from onedriveui.constants import BANDWIDTH_CEIL_KB, BANDWIDTH_FLOOR_KB
from onedriveui.strings import DIALOG, SETTINGS
from onedriveui.ui.pages.base import SettingsPage
from onedriveui.ui.theme import SPACING
from onedriveui.ui.widgets.containers import SettingsExpander
from onedriveui.ui.widgets.controls import (
    ButtonVariant,
    FluentButton,
    ToggleSwitch,
)

__all__ = ["SyncPage"]

#: How long a bandwidth spinner must rest before its value is saved.
RATE_SETTLE_MS: int = 500


class SyncPage(SettingsPage):
    """Backup, camera and screenshots, autostart, pause policy, Advanced.

    Args:
        account: The account being configured.
        config: The loaded :class:`~onedriveui.config.AppConfig`.
        supervisor: The Supervisor, for the actions.
        services: The engine's services, for the ones with their own object.
        parent: Qt parent.

    Signals:
        changed: The dotted key that was just written.
    """

    HEADING = SETTINGS.NAV_SYNC

    def __init__(self, account: Any, *, config: Any = None,
                 supervisor: Any = None, services: Any = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(account, config=config, supervisor=supervisor,
                         services=services, parent=parent)
        #: Dotted key -> its spinner and the timer that saves it.
        self._rates: dict[str, tuple[QSpinBox, QTimer]] = {}

        column = self._column
        column.addWidget(self._backup_card())
        column.addWidget(self._toggle_card(SETTINGS.START_AT_SIGNIN,
                                           "app.autostart"))
        column.addWidget(self._toggle_card(SETTINGS.PAUSE_METERED,
                                           "pause.on_metered"))
        column.addWidget(self._toggle_card(SETTINGS.PAUSE_BATTERY,
                                           "pause.on_battery_saver"))
        column.addWidget(self._advanced())
        column.addStretch(1)

    # ═════════════════════════════════════════════════════════════════════════
    # Cards
    # ═════════════════════════════════════════════════════════════════════════

    def _backup_card(self) -> QWidget:
        """Says that folder backup is not available. There is nothing to click:
        the feature was removed because moving those folders put files at risk."""
        return self._add_card("backup", SETTINGS.MANAGE_BACKUP,
                              description=SETTINGS.BACKUP_UNAVAILABLE)

    def _toggle_card(self, title: str, key: str,
                     description: str = "") -> QWidget:
        """One switch, wired to one dotted config key.

        The wiring is uniform on purpose: every toggle on this page writes
        through the same :meth:`_write`, so "immediate apply" is a property of
        the page rather than something each control remembers to do.
        """
        return self._add_card(key, title, description=description,
                              content=self._switch(key))

    def _advanced(self) -> QWidget:
        """The Advanced expander: collaboration, bandwidth, FOD, exclusions."""
        expander = SettingsExpander(SETTINGS.ADVANCED, self)
        expander.add_row(self._collaboration())
        expander.add_row(self._bandwidth())
        expander.add_row(self._files_on_demand())
        expander.add_row(self._excluded_extensions())
        self._cards["advanced"] = expander
        return expander

    def _collaboration(self) -> QWidget:
        """Which conflict policy: ask, or always keep both.

        "Newest wins" is not offered, here or anywhere: it is the one resolution
        that silently destroys somebody's work.
        """
        switch = ToggleSwitch(self)
        switch.setChecked(self._read("conflicts.policy", "ask") == "keep_both")
        switch.toggled.connect(
            lambda on: self._write("conflicts.policy",
                                   "keep_both" if on else "ask"))
        return self._add_card("collaboration", SETTINGS.FILE_COLLAB,
                              description=SETTINGS.COLLAB_KEEP_BOTH,
                              content=switch, boxed=False)

    def _bandwidth(self) -> QWidget:
        """Two spinners in KB/s, and the note that they are global.

        The unit is the OneDrive UI's KB/s (1000). The conversion to rclone's
        KiB/s happens in exactly one function, ``units.kb_to_kib()``, and never
        here — one open-coded ratio makes every user's limit 2.4 % wrong forever
        and nobody ever notices.
        """
        holder = QWidget(self)
        column = QVBoxLayout(holder)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(SPACING["s"])

        self._download_kb = self._rate_spinner("bandwidth.download_kb")
        self._upload_kb = self._rate_spinner("bandwidth.upload_kb")
        column.addWidget(self._labelled(SETTINGS.LIMIT_DOWNLOAD,
                                        self._download_kb, holder))
        column.addWidget(self._labelled(SETTINGS.LIMIT_UPLOAD,
                                        self._upload_kb, holder))

        auto = ToggleSwitch(holder)
        auto.setChecked(bool(self._read("bandwidth.upload_mode", "none") == "auto"))
        self._auto_upload = auto
        self._upload_kb.setEnabled(not auto.isChecked())
        auto.toggled.connect(self._on_auto_upload)
        column.addWidget(self._labelled(SETTINGS.ADJUST_AUTO, auto, holder))

        # `core/bwlimit` is process-wide: a limit set "for this account"
        # throttles every account on the device. Saying so is cheaper than the
        # support thread that follows from not saying so.
        note = QLabel(SETTINGS.BANDWIDTH_GLOBAL_NOTE, holder)
        note.setWordWrap(True)
        column.addWidget(note)

        return self._add_card("bandwidth", SETTINGS.BANDWIDTH, content=holder,
                              boxed=False)

    def _rate_spinner(self, key: str) -> QSpinBox:
        spinner = QSpinBox(self)
        # One step below the lowest limit means there is none.
        spinner.setRange(BANDWIDTH_FLOOR_KB - 1, BANDWIDTH_CEIL_KB)
        spinner.setSpecialValueText(SETTINGS.NO_LIMIT)
        spinner.setSuffix(f" {SETTINGS.KB_PER_SEC}")
        limited = (self._read("bandwidth.limit_download", False)
                   if key == "bandwidth.download_kb"
                   else self._read("bandwidth.upload_mode", "none") == "limit")
        spinner.setValue(int((limited and self._read(key, None))
                             or spinner.minimum()))
        # Every save rewrites and fsyncs config.json, so a run of steps is saved
        # once, when it stops. `valueChanged` rather than `editingFinished`,
        # which stays silent for the arrows and the wheel until focus is lost;
        # without keyboard tracking a typed number arrives whole.
        spinner.setKeyboardTracking(False)
        settle = QTimer(spinner)
        settle.setSingleShot(True)
        settle.setInterval(RATE_SETTLE_MS)
        settle.timeout.connect(lambda k=key: self._store_rate(k))
        spinner.valueChanged.connect(lambda _value: settle.start())
        self._rates[key] = (spinner, settle)
        return spinner

    def _store_rate(self, key: str) -> None:
        """Save one limit together with whether it applies.

        The number alone does nothing: the engine reads it only with
        ``limit_download``, or ``upload_mode`` set to "limit".
        """
        spinner = self._rates[key][0]
        limited = spinner.value() > spinner.minimum()
        if limited:
            self._write(key, spinner.value())   # first: a limit needs its number
        if key == "bandwidth.download_kb":
            self._write("bandwidth.limit_download", limited)
        elif not self._auto_upload.isChecked():
            self._write("bandwidth.upload_mode", "limit" if limited else "none")

    def _on_auto_upload(self, on: bool) -> None:
        self._upload_kb.setEnabled(not on)
        if on:
            self._write("bandwidth.upload_mode", "auto")
        else:
            self._store_rate("bandwidth.upload_kb")

    def hideEvent(self, event: Any) -> None:
        """Save a rate that has not settled yet: closing the window, or
        quitting, must not lose it."""
        for key, (spinner, settle) in list(self._rates.items()):
            spinner.interpretText()     # takes in a number still being typed
            if settle.isActive():
                settle.stop()
                self._store_rate(key)
        super().hideEvent(event)

    def _files_on_demand(self) -> QWidget:
        """Two buttons, each behind a confirmation with the size in it."""
        holder = QWidget(self)
        column = QVBoxLayout(holder)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(SPACING["s"])

        self._free_up = FluentButton(SETTINGS.FREE_UP_SPACE, holder,
                                     variant=ButtonVariant.STANDARD)
        self._free_up.clicked.connect(self._on_free_up)
        column.addWidget(self._free_up)

        self._download_all = FluentButton(SETTINGS.DOWNLOAD_ALL, holder,
                                          variant=ButtonVariant.STANDARD)
        self._download_all.clicked.connect(self._on_download_all)
        column.addWidget(self._download_all)

        return self._add_card("fod", SETTINGS.FOD,
                              description=SETTINGS.FOD_DESC, content=holder,
                              boxed=False)

    def _excluded_extensions(self) -> QWidget:
        from PySide6.QtWidgets import QLineEdit

        field = QLineEdit(self)
        field.setText(", ".join(self._read("files.excluded_extensions", []) or []))
        field.editingFinished.connect(
            lambda: self._write("files.excluded_extensions",
                                [x.strip() for x in field.text().split(",")
                                 if x.strip()]))
        return self._add_card("excluded", SETTINGS.EXCLUDED_EXT, content=field,
                              boxed=False)

    # ═════════════════════════════════════════════════════════════════════════
    # Actions
    # ═════════════════════════════════════════════════════════════════════════

    def _on_free_up(self) -> None:
        """Confirm with the size, then go through ``do()``.

        ``confirm()`` answers for a user who approved and asked not to be asked
        again. That is safe here: the files stay in OneDrive, and anything not
        uploaded yet is never evicted.
        """
        from onedriveui.models import RecoveryAction
        from onedriveui.ui.dialogs.file_dialogs import FreeUpSpaceDialog

        dialog = FreeUpSpaceDialog(self._cached_bytes(), self)
        if dialog.confirm() and self._supervisor is not None:
            self._supervisor.do(RecoveryAction.FREE_UP_SPACE)

    def _on_download_all(self) -> None:
        """Confirm with the size. On a 900 GB drive this is a request that
        cannot be granted, and the number is what makes that visible first."""
        from onedriveui.ui.dialogs.file_dialogs import DownloadAllDialog

        dialog = DownloadAllDialog(self._remote_bytes(), self)
        if not dialog.confirm():
            return
        pinner = self._services.get("pinner")
        if pinner is not None:
            pinner.download_all()

    def _cached_bytes(self) -> int:
        """How much the VFS cache is holding on this device.

        From the `vfs/stats` sample the probe already keeps. This used to read
        `filestate.cached_bytes`, an attribute `FileStateService` does not have,
        so `getattr(..., 0)` returned zero every time and "Free up disk space"
        always asked the user to confirm freeing **0 bytes** — which reads as a
        broken button rather than a safe one.

        `diskCache.bytesUsed` is the authoritative figure and is already being
        sampled every couple of seconds, so this costs nothing and never blocks.
        """
        probe = self._services.get("vfs_probe")
        info = getattr(probe, "last", None) if probe is not None else None
        return int(getattr(info, "bytes_used", 0) or 0)

    def _remote_bytes(self) -> int:
        quota = self._services.get("quota")
        return int(getattr(quota.current(), "used", 0)) if quota else 0
