""""About" — versions, diagnostics, and the two things that are wrong on this machine.

Most of the page is what an About page always is. Two parts are not:

**The orphaned-cache reclaim.** rclone hashes the set of *command-line* backend
overrides into the filesystem's canonical name, so one ``--onedrive-chunk-size``
on a mount command line turns ``onedrive:`` into ``onedrive{MxOuf}:`` — a
different VFS cache directory. Every previously materialised file instantly
becomes online-only and the old tree is stranded on disk forever. **This machine
is carrying two such orphans right now**, from exactly that mistake, which is
why invariant I1 exists and why this page offers to reclaim the damage already
done rather than only preventing more.

**The disk-usage note.** Every tool on the system reports the *apparent* size of
an online-only file, because the cache file is preallocated to the object's full
remote size on first open. ``du``, ``ls -l`` and the file manager's properties
pane all say 50 MB for a file holding 192 KiB. Ours come from
``SEEK_DATA``/``SEEK_HOLE`` and are the real ones — and a user who has just seen
two different numbers deserves to be told which is which.

The diagnostics button produces a **redacted** bundle. Tokens, passwords and the
rc credentials are stripped before anything is written, because the whole point
of a bundle is that it can be attached to a public issue.
"""

from __future__ import annotations

import logging
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from onedriveui import APP_NAME, __version__
from onedriveui.strings import DIALOG, SETTINGS, t
from onedriveui.ui.pages.base import SettingsPage
from onedriveui.ui.widgets.controls import ButtonVariant, FluentButton
from onedriveui.units import human_bytes

log = logging.getLogger(__name__)

__all__ = ["AboutPage"]


class AboutPage(SettingsPage):
    """Versions, the orphaned-cache reclaim, the disk-usage note, diagnostics.

    Args:
        account: The account.
        config: The loaded config.
        supervisor: The Supervisor, for the reclaim.
        services: The engine's services.
        parent: Qt parent.

    Signals:
        reclaimed: Bytes freed by the orphaned-cache reclaim.
    """

    HEADING = SETTINGS.NAV_ABOUT

    reclaimed = Signal(int)

    def __init__(self, account: Any, *, config: Any = None,
                 supervisor: Any = None, services: Any = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(account, config=config, supervisor=supervisor,
                         services=services, parent=parent)

        column = self._column
        column.addWidget(self._versions())
        column.addWidget(self._orphaned_cache())
        column.addWidget(self._disk_usage_note())
        column.addWidget(self._diagnostics())
        column.addStretch(1)

    # ═════════════════════════════════════════════════════════════════════════
    # Cards
    # ═════════════════════════════════════════════════════════════════════════

    def _versions(self) -> QWidget:
        card = self._add_card("versions", f"{APP_NAME} {__version__}")
        self._ask_rclone_version()
        return card

    def _ask_rclone_version(self) -> None:
        """Fill in rclone's version, asking the daemon **off** the GUI thread.

        Worth showing because almost every behaviour this client depends on was
        verified against one specific build, and a user on a much older rclone
        will see things this codebase says are impossible. The line stays empty
        when the daemon is not running or does not answer.
        """
        rcd = self._services.get("rcd")
        card = self._cards["versions"]
        if rcd is None:
            return

        def ask() -> str:
            from onedriveui.rc import ops

            endpoint = rcd.endpoint()
            return "" if endpoint is None else ops.core_version(ep=endpoint).version

        def show(version: Any) -> None:
            if not version:
                return
            try:
                card.set_description(t(SETTINGS.RCLONE_VERSION, version=version))
            except RuntimeError:        # Settings was closed while we asked
                log.debug("the rclone version outlived its card")

        def failed(exc: BaseException) -> None:
            log.debug("could not read the rclone version: %s", exc)

        from onedriveui.platform.iopool import instance as io_pool

        token = io_pool().submit(ask, kind="rc", on_done=show, on_error=failed)
        self.destroyed.connect(lambda *_, t=token: t.cancel())

    def _orphaned_cache(self) -> QWidget:
        """The reclaim button, with the size it would free.

        The orphans exist because a ``--onedrive-*`` flag on a mount command
        line renames the filesystem and therefore its cache directory. Invariant
        I1 stops this client creating any more; this reclaims what is already
        stranded, which on this machine is two whole trees.
        """
        button = FluentButton(SETTINGS.FREE_UP_SPACE, self,
                              variant=ButtonVariant.STANDARD)
        button.clicked.connect(self._on_reclaim)
        card = self._add_card("orphaned_cache", SETTINGS.FREE_UP_SPACE,
                              content=button)
        # Filled in when the measurement comes back; see the method's docstring
        # for why it must not happen on this thread.
        self._measure_orphans_async()
        return card

    def _measure_orphans_async(self) -> None:
        """Measure the abandoned cache trees **off** the GUI thread.

        This used to run inline while the Settings window was being built, and
        it is two expensive things at once: a blocking `vfs/stats` round trip
        with a four-second timeout, and then a full recursive walk of the VFS
        cache — tens of thousands of small files on a drive of any size. Opening
        Settings froze the whole UI for as long as both took, which ARCHITECTURE
        §7.6 bans outright.

        The card is built immediately with no size and fills itself in when the
        answer arrives, so the window opens at once either way.
        """
        mountd = self._services.get("mountd")
        card = self._cards.get("orphaned_cache")
        if mountd is None or card is None:
            return

        def measure() -> int:
            from onedriveui.rc import vfs

            endpoint = mountd.endpoint(self.account)
            if endpoint is None:
                return 0
            info = vfs.disk_cache_info(endpoint)
            return sum(size for _path, size in vfs.orphaned_cache_trees(info))

        def show(freed: Any) -> None:
            if not freed:
                return
            try:
                card.set_description(human_bytes(freed))
            except RuntimeError:
                # The Settings window was closed while the walk was running.
                # The answer arrives on the GUI thread either way, and by then
                # the card's C++ side is gone; there is simply nothing left to
                # tell.
                log.debug("the orphan measurement outlived its card")

        def failed(exc: BaseException) -> None:
            log.debug("could not measure the orphaned cache: %s", exc)

        from onedriveui.platform.iopool import instance as io_pool

        token = io_pool().submit(measure, kind="cache_scan",
                                 on_done=show, on_error=failed)
        # Cancel the walk if the page goes away first — it can take a while over
        # a large cache, and nobody is waiting for it any more. The handler
        # closes over the token only: a `destroyed` callback that reached back
        # through `self` would touch an object Qt has already deleted.
        self.destroyed.connect(lambda *_, t=token: t.cancel())

    def _disk_usage_note(self) -> QWidget:
        """Why `du` disagrees with us.

        Not a footnote: it is the single most reported "bug" in a
        files-on-demand client, and it is not a bug at all.
        """
        note = QLabel(DIALOG.DU_ON_MOUNT_NOTE, self)
        note.setWordWrap(True)
        return self._add_card("disk_usage", DIALOG.WHERE_ARE_MY_FILES,
                              content=note)

    def _diagnostics(self) -> QWidget:
        button = FluentButton(SETTINGS.DIAGNOSTICS_SAVE, self,
                              variant=ButtonVariant.STANDARD)
        button.clicked.connect(self._on_diagnostics)
        self._diagnostics_button = button
        self._diagnostics_note = QLabel("", self)
        self._diagnostics_note.setWordWrap(True)
        self._diagnostics_note.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self._diagnostics_note.hide()
        holder = QWidget(self)
        column = QVBoxLayout(holder)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(button)
        column.addWidget(self._diagnostics_note)
        return self._add_card("diagnostics", SETTINGS.DIAGNOSTICS,
                              description=SETTINGS.DIAGNOSTICS_DESC,
                              content=holder)

    # ═════════════════════════════════════════════════════════════════════════
    # Actions
    # ═════════════════════════════════════════════════════════════════════════

    def _on_reclaim(self) -> None:
        if self._supervisor is None:
            return
        from onedriveui.platform.iopool import instance as io_pool

        def done(freed: int) -> None:
            log.info("reclaimed %s of orphaned cache", human_bytes(freed))
            try:
                self.reclaimed.emit(freed)
            except RuntimeError:
                return                  # the window was closed meanwhile

        # Tens of gigabytes can be a lot of files to delete.
        io_pool().submit(self._supervisor.reclaim_orphaned_cache, kind="evict",
                         on_done=done)

    def _on_diagnostics(self) -> None:
        """Build the bundle. **Redacted before anything is written.**

        Tokens, passwords and the rc credentials are stripped by
        ``applog.redact()`` on the way in, because the entire purpose of a
        bundle is that it can be attached to a public issue without a second
        thought. On a worker, because it runs rclone and reads the logs.
        """
        from onedriveui import applog
        from onedriveui.platform import desktop
        from onedriveui.platform.iopool import instance as io_pool

        def say(text: str, *, busy: bool = False) -> None:
            try:
                self._diagnostics_note.setText(text)
                self._diagnostics_note.show()
                self._diagnostics_button.setEnabled(not busy)
            except RuntimeError:
                return                  # the window was closed meanwhile

        def done(bundle: Any) -> None:
            log.info("diagnostics bundle written to %s", bundle)
            say(t(SETTINGS.DIAGNOSTICS_DONE, path=bundle))
            desktop.show_in_folder(bundle)

        def failed(exc: BaseException) -> None:
            log.error("could not build the diagnostics bundle: %s", exc)
            say(SETTINGS.DIAGNOSTICS_FAIL)

        say(SETTINGS.DIAGNOSTICS_BUSY, busy=True)
        io_pool().submit(applog.build_diagnostics_bundle, kind="diagnostics",
                         on_done=done, on_error=failed)
