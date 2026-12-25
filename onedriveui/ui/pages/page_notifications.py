""""Notifications" — Windows' five toggles plus three of ours.

The whole page is switches, and the interesting thing about it is what is *not*
here: there is no toggle for "sign in required", "your OneDrive is full" or "your
files aren't syncing". Those are hazards — nothing syncs until they are dealt
with — and a client that let the user turn off the only signal that sync has
stopped would be quietly useless rather than quietly quiet.

Everything on this page is something a reasonable person might not want to hear
about, and each switch maps to exactly one key in
:data:`~onedriveui.ui.notices.SETTING_FOR_TOAST`. That mapping is read in one
place, so a toggle cannot be honoured by the tray and ignored by the notifier.
"""

from __future__ import annotations

from typing import Any, Final

from PySide6.QtWidgets import QWidget

from onedriveui.strings import SETTINGS
from onedriveui.ui.pages.base import SettingsPage
from onedriveui.ui.widgets.containers import SettingsCard
from onedriveui.ui.widgets.controls import ToggleSwitch

__all__ = ["NotificationsPage", "TOGGLES"]

#: ``(label, dotted config key)``, in the order Windows lists them. Microsoft's
#: five first, then ours.
#:
#: `notifications.memories` is fourth because that is where Windows puts it. It
#: was dropped from this tuple by accident in f58e05a — a single deleted line in
#: a commit whose every intentional removal is named in its message, and this
#: was not among them. Everything downstream kept expecting it: the config field
#: (`NotificationsSection.memories`), the frozen string `SETTINGS.N_MEMORIES`,
#: `SETTING_FOR_TOAST` and the toast policy in `platform/notify.py`. The row's
#: absence left the key unreachable while it still defaults to False, so a
#: memories producer wired later would have been off for ever with no control to
#: turn it on.
#:
#: `notifications.sync_complete` is the one config field with no row here. That
#: is not this list being wrong — there is no `SETTINGS.N_SYNC_COMPLETE` to
#: label it with, and no visible string may be born outside `strings.py`.
TOGGLES: Final[tuple[tuple[str, str], ...]] = (
    (SETTINGS.N_PAUSED, "notifications.paused"),
    (SETTINGS.N_SHARED, "notifications.shared_or_edited"),
    (SETTINGS.N_MASS_DELETE, "notifications.mass_delete"),
    (SETTINGS.N_MEMORIES, "notifications.memories"),
    (SETTINGS.N_OTHER_ACCOUNTS, "notifications.other_accounts"),
    (SETTINGS.N_SYNC_ISSUES, "notifications.sync_issues"),
    (SETTINGS.N_CONFLICTS, "notifications.conflicts"),
)


class NotificationsPage(SettingsPage):
    """One switch per notification kind, applied immediately.

    Args:
        account: The account.
        config: The loaded config.
        supervisor: Unused here; accepted so every page has one signature.
        services: The engine's services.
        parent: Qt parent.

    Signals:
        changed: The dotted key that was just written.
    """

    HEADING = SETTINGS.NAV_NOTIFICATIONS

    def __init__(self, account: Any, *, config: Any = None,
                 supervisor: Any = None, services: Any = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(account, config=config, supervisor=supervisor,
                         services=services, parent=parent)
        self._switches: dict[str, ToggleSwitch] = {}

        column = self._column
        for label, key in TOGGLES:
            column.addWidget(self._toggle(label, key))
        column.addStretch(1)

    def _toggle(self, label: str, key: str) -> QWidget:
        switch = self._switch(key, True)
        self._switches[key] = switch
        return SettingsCard(label, self, content=switch, action_icon=False)

    def switch(self, key: str) -> ToggleSwitch | None:
        """One switch by its dotted key, for tests and deep links."""
        return self._switches.get(key)
