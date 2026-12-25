"""What every Settings section shares: the scaffold and the config binding.

A page is a padded column under one heading, a set of cards that deep links can
name, and controls that write through :meth:`SettingsPage._write` — so
"immediate apply" is a property of the pages rather than something each control
remembers to do.
"""

from __future__ import annotations

import logging
from typing import Any, Final

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from onedriveui.ui.theme import SPACING
from onedriveui.ui.widgets.containers import SectionHeading, SettingsCard
from onedriveui.ui.widgets.controls import ToggleSwitch

__all__ = ["RESTART_REQUIRED_KEYS", "SettingsPage"]

#: Config keys the rclone page offers that `MountController.build_argv()` turns
#: into mount arguments, which a running mount cannot pick up.
#:
#: `mount.allow_other` and `mount.links` are not here: `build_argv()` never
#: passes either, so restarting the mount would not apply them.
#:
#: `options/set` on the `vfs` block is accepted, returns `{}`, and changes
#: nothing about the live VFS — so a client that applied one of these and said
#: nothing would leave the user watching a setting that is saved, displayed, and
#: not in effect. These say so before they apply.
RESTART_REQUIRED_KEYS: Final[frozenset[str]] = frozenset({
    "mount.vfs_cache_max_size_gb", "mount.vfs_cache_max_age_hours",
    "mount.vfs_cache_min_free_space_gb", "mount.cache_dir",
    "mount.write_back_s", "mount.fast_fingerprint",
    "mount.dir_cache_time_s", "mount.poll_interval_s",
    "mount.attr_timeout_ms",
    "mount.read_chunk_size_mb", "mount.read_chunk_size_limit_mb",
    "mount.transfers", "mount.checkers",
    "mount.tpslimit", "mount.tpslimit_burst",
    "mount.retries", "mount.low_level_retries",
    "mount.file_perms", "mount.dir_perms", "mount.umask",
    "mount.extra_args",
})


class SettingsPage(QWidget):
    """One Settings section: a heading, a column of cards, and the config.

    Args:
        account: The account being configured.
        config: The loaded :class:`~onedriveui.config.AppConfig`.
        supervisor: The Supervisor, for the actions.
        services: The engine's services.
        parent: Qt parent.

    Signals:
        changed: The dotted key that was just written.
    """

    #: The section's title, from ``strings.SETTINGS``.
    HEADING: str = ""

    changed = Signal(str)

    def __init__(self, account: Any, *, config: Any = None,
                 supervisor: Any = None, services: Any = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.account = account
        self._config = config
        self._supervisor = supervisor
        self._services = dict(services or {})
        self._cards: dict[str, QWidget] = {}

        column = QVBoxLayout(self)
        column.setContentsMargins(SPACING["l"], SPACING["l"],
                                  SPACING["l"], SPACING["l"])
        column.setSpacing(SPACING["m"])
        column.addWidget(SectionHeading(self.HEADING, self))
        self._column = column

    # ═════════════════════════════════════════════════════════════════════════
    # Builders
    # ═════════════════════════════════════════════════════════════════════════

    def _add_card(self, key: str, title: str, *, description: str = "",
                  content: QWidget | None = None,
                  boxed: bool = True) -> SettingsCard:
        """A card without an action icon, registered under ``key``.

        ``key`` is what ``SettingsWindow.navigate`` deep-links to.
        """
        card = SettingsCard(title, self, description=description,
                            content=content, action_icon=False, boxed=boxed)
        self._cards[key] = card
        return card

    def _switch(self, key: str, default: bool = False) -> ToggleSwitch:
        """One switch, wired to one dotted boolean key."""
        switch = ToggleSwitch(self)
        switch.setChecked(bool(self._read(key, default)))
        switch.toggled.connect(lambda on, k=key: self._write(k, on))
        return switch

    def _labelled(self, text: str, control: QWidget,
                  parent: QWidget | None = None) -> QWidget:
        """A control under its label. ``parent`` defaults to the page."""
        holder = QWidget(self if parent is None else parent)
        column = QVBoxLayout(holder)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(SPACING["xs"])
        column.addWidget(QLabel(text, holder))
        column.addWidget(control)
        return holder

    # ═════════════════════════════════════════════════════════════════════════
    # Config
    # ═════════════════════════════════════════════════════════════════════════

    def _read(self, key: str, default: Any) -> Any:
        if self._config is None:
            return default
        # Scoped to THIS page's account. `Config.get`/`set` otherwise resolve
        # every account key against the *active* account, so a Settings window
        # opened on the second account silently read and edited the first one's.
        return self._config.get(
            key, default, account_id=getattr(self.account, "id", None))

    def _set_value(self, key: str, value: Any) -> bool:
        """Set one key for this account. False when nothing changed."""
        return self._config.set(
            key, value, account_id=getattr(self.account, "id", None))

    def _write(self, key: str, value: Any) -> bool:
        """Write one dotted key, atomically, and announce it.

        Immediate apply: there is no Save button on any page, so the write and
        the signal happen on the toggle. The engine picks the change up on its
        next tick, which is at most two seconds away.

        Returns:
            True when the key changed and was saved.
        """
        if self._config is None:
            return False
        from onedriveui import config as config_module
        from onedriveui.bus import BUS

        before = self._read(key, None)
        if not self._set_value(key, value):
            return False                # unchanged, or an unknown key
        try:
            config_module.save(self._config)
        except Exception:  # noqa: BLE001 - a failed save must not lose the window
            # Under the page's own logger name, so the log says which page.
            logging.getLogger(type(self).__module__).error(
                "could not save %s", key, exc_info=True)
            # `save()` validates the whole config, so a refused value left in
            # memory would make every later save fail too.
            self._set_value(key, before)
            return False
        BUS.config_changed.emit(key)
        self.changed.emit(key)
        return True

    def card(self, key: str) -> QWidget | None:
        """One card by key, for tests and for deep-link navigation."""
        return self._cards.get(key)
