""""Choose folders": what to sync, and what happens to what you deselect.

Two things make this harder than it looks, and both are safety properties rather
than features.

**A filters change without an immediate ``--resync`` locks the account out of
syncing.** bisync compares the current filters against the digest recorded with
the last listing; if they differ it aborts as critical and refuses to run until a
resync happens. So the write and the resync are one transaction (invariant I11),
and :class:`~onedriveui.rc.filters.FiltersTransaction` makes forgetting the
second half undo the first — a crash between them restores the previous file and
digest, leaving the account exactly as syncable as it was.

**Deselecting a folder must never delete it before the resync has succeeded.**
The order is: write filters, resync, *then* prune. Doing it the other way round
means a failed resync has already destroyed the local copies of files that are
still perfectly fine in the cloud — and the user's next action is usually to
re-tick the folder and re-download 40 GB they already had.

And the prune itself goes to the **freedesktop trash**, never to ``unlink()``
(invariant I10). Unticking a folder in a settings dialog is not a delete
confirmation, and a user who did it by accident has to be able to get their
files back without a round trip through the cloud.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Final

from PySide6.QtCore import QObject, QTimer, Signal

from onedriveui import paths
from onedriveui.constants import MANDATORY_EXCLUDES
from onedriveui.data import repo_files
from onedriveui.errors import SafetyRefusal
from onedriveui.models import AccountInfo, RunVerdict
from onedriveui.platform import trash
from onedriveui.rc import filters

log = logging.getLogger(__name__)

__all__ = ["SelectiveSync", "PruneResult"]


class PruneResult:
    """What a prune actually did, for the confirmation the user sees.

    Attributes:
        trashed: Paths moved to the freedesktop trash.
        skipped: Paths left alone, with the reason.
        bytes_freed: How much space came back.
        changed: Whether the exclusions differ from the ones applied before.
    """

    __slots__ = ("trashed", "skipped", "bytes_freed", "changed")

    def __init__(self) -> None:
        self.trashed: list[str] = []
        self.skipped: list[tuple[str, str]] = []
        self.bytes_freed = 0
        self.changed = False

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return (f"PruneResult(trashed={len(self.trashed)}, "
                f"skipped={len(self.skipped)}, bytes={self.bytes_freed})")


class SelectiveSync(QObject):
    """Reads and writes the folder selection, safely.

    Args:
        account: The account.
        writer: The database writer.
        resync: ``(account) -> RunVerdict`` performing the mandatory resync.
            Injected because it needs an answered decision (invariant I15) and
            that gate belongs to the Supervisor, not here.
        parent: Qt parent.

    Signals:
        applied: The new set of excluded paths.
        pruned: The :class:`PruneResult`.
    """

    applied = Signal(list)
    pruned = Signal(object)

    def __init__(
        self,
        account: AccountInfo,
        *,
        writer: Any = None,
        resync: Any = None,
        evict: Any = None,
        remount: Any = None,
        remount_soon: Any = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.account = account
        self._writer = writer
        self._resync = resync
        #: ``(rel_path) -> bytes freed``, evicting a folder from the VFS cache.
        #: Injected: this module must not depend on the rc layer.
        self._evict = evict
        #: ``() -> bool | None``, restarting the mount so a new selection
        #: actually reaches rclone; see `apply_to_mount()` for the answers.
        #: Injected for the same reason as `evict`. Without it `apply()` changes
        #: the database and the cache and leaves the running mount showing every
        #: folder just unticked.
        self._remount = remount
        #: The last restart was refused, so the mount still has older rules and
        #: saving the same selection again has to ask for it again.
        self._unapplied = False
        #: Like `remount`, for `exclude()`: the same answers, but the restart
        #: waits a while so that a series of clicks shares it.
        self._remount_soon = remount_soon
        #: Zero delay: one request per selection, not one per selected file.
        self._exclude_timer = QTimer(self)
        self._exclude_timer.setSingleShot(True)
        self._exclude_timer.setInterval(0)
        self._exclude_timer.timeout.connect(self._apply_exclusions)

    # ═════════════════════════════════════════════════════════════════════════
    # Reads
    # ═════════════════════════════════════════════════════════════════════════

    def selection(self) -> dict[str, bool]:
        """``{rel_path: selected}`` for the folder picker's tri-state tree."""
        return repo_files.selection(self.account.id)

    def excluded(self) -> list[str]:
        """The folders currently excluded from sync."""
        return repo_files.excluded_paths(self.account.id)

    def preview(self, excluded: list[str]) -> PruneResult:
        """What :meth:`apply` would remove, without removing anything.

        The dialog has to be able to say "this will move 4 231 files (12.4 GB)
        to the trash" *before* the user commits, because "Choose folders" looks
        like a filter and behaves like a delete.
        """
        result = PruneResult()
        root = Path(self.account.sync_root).expanduser()
        if paths.is_under_fuse_mount(root):
            # Nothing is trashed through a mount, and walking one costs a cloud
            # request per folder, on the GUI thread.
            return result
        for rel_path in excluded:
            target = root / rel_path
            if not target.exists():
                continue
            for path in sorted(target.rglob("*")):
                if path.is_file():
                    result.trashed.append(str(path.relative_to(root)))
                    try:
                        result.bytes_freed += path.stat().st_size
                    except OSError:
                        pass
        return result

    # ═════════════════════════════════════════════════════════════════════════
    # Writing
    # ═════════════════════════════════════════════════════════════════════════

    def apply(self, excluded: list[str], *, prune: bool = True,
              remount: bool = True) -> PruneResult:
        """Change the selection: filters, persist, prune, then the mount.

        Blocking: ``IOPool`` only when there is a UI to freeze.

        Args:
            excluded: Folders to stop syncing, relative to the sync root.
            prune: Whether to reclaim the local copies afterwards. ``False``
                leaves them on disk, which is what a user who unticked a folder
                only to stop *uploading* it wants.
            remount: Whether to restart the mount afterwards. A caller running
                this on a worker passes ``False`` and calls
                :meth:`apply_to_mount` itself, on the GUI thread, when
                ``changed`` is set.

        Returns:
            A :class:`PruneResult` describing what was reclaimed.

        Raises:
            SafetyRefusal: The filters file could not be written. The previous
                file and digest are restored *before* this propagates, so the
                account is left exactly as syncable as it was — and, because the
                prune is below the rewrite and not above it, **nothing local has
                been touched**.

        The exclusions are command-line arguments, so a running mount cannot be
        told about a new one: it is restarted through the injected `remount`.
        That comes after the prune, which has to find the folders still there.
        """
        # Compared as rules, not only as file bytes: the first save ever creates
        # the file, and an update can reword it, without any folder changing.
        # Every item has a directory rule, and files written before there were
        # file rules have nothing else, so those alone identify the selection.
        applied = {rule for rule
                   in filters.read_rules(paths.filters_file(self.account.id))
                   if rule.endswith("/")} - set(MANDATORY_EXCLUDES)
        wanted = {filters.exclude_rule(p) for p in excluded if p.strip("/")}
        # The mount's rules come from the database, which can disagree with the
        # file: a write that timed out may still have landed, and `exclude()`
        # never touches the file, because its restart can still be lost if the
        # app quits first. So "unchanged" needs both to agree; the cost is one
        # restart that may not be needed.
        stored = {filters.exclude_rule(p) for p in self.excluded() if p.strip("/")}

        with filters.rewrite(self.account.id, excluded) as txn:
            # Inside the transaction, so a database that refuses the selection
            # also puts the filters file back.
            self._persist(excluded)

            # No resync. Invariant I11 — "a filters change obliges a
            # --resync" — is a *bisync* rule: rclone stores an MD5 of the
            # filters file beside its listings and aborts every later run when
            # it changes. This client has no bisync any more. The filters file
            # now feeds one thing, the mount's `--filter` rules, and the
            # mount is restarted below so that it reads them.
            #
            # Leaving the gate in place would have made every real selection
            # change fail: `_run_resync()` finds no runner, returns UNKNOWN, and
            # the transaction rolls back with a SafetyRefusal — so "Choose
            # folders" would refuse any change the user actually made.
            txn.resynced()

        if applied == wanted == stored and not self._unapplied:
            log.info("the folder selection is unchanged; nothing to do")
            return PruneResult()

        self.applied.emit(list(excluded))
        result = PruneResult()
        if prune:
            try:
                result = self.prune_local(excluded)
            except Exception:  # noqa: BLE001 - the selection still has to apply
                log.error("could not reclaim the deselected folders",
                          exc_info=True)
        result.changed = True
        if remount:
            self.apply_to_mount()
        return result

    def apply_to_mount(self) -> bool | None:
        """Restart the mount, so the change is real. GUI thread only.

        Returns:
            True when a restart is scheduled or waiting for uploads to finish,
            False when it was refused or failed, None when there is no running
            mount to restart.

        A failure here must not undo the selection: it is already persisted and
        correct, and the mount picks it up on its next start either way. So this
        logs and reports rather than raising into a dialog the user has already
        confirmed.
        """
        return self._request_remount(self._remount)

    def _request_remount(self, remount: Any) -> bool | None:
        """Call an injected remount, and remember whether it was refused."""
        if remount is None:
            log.warning("no remount wired; the folder selection will not reach "
                        "the mount until it is next restarted")
            return False
        try:
            outcome = remount()
        except Exception:  # noqa: BLE001 - the selection is saved regardless
            log.error("could not restart the mount for the new selection",
                      exc_info=True)
            outcome = False
        self._unapplied = outcome is False
        return outcome

    def _run_resync(self) -> RunVerdict:
        if self._resync is None:
            log.error("no resync runner wired; a filters change cannot be "
                      "committed without one (invariant I11)")
            return RunVerdict.UNKNOWN
        try:
            return self._resync(self.account)
        except SafetyRefusal:
            raise
        except Exception:  # noqa: BLE001
            log.error("the resync failed", exc_info=True)
            return RunVerdict.UNKNOWN

    def _persist(self, excluded: list[str]) -> None:
        """Record the new selection — **both** directions.

        Unchecking a folder was written; re-checking one was not, because this
        only ever wrote `selected=False` for the paths in `excluded`. A folder
        the user brought back therefore stayed marked deselected in the database
        forever, while the filters file said the opposite — and the picker,
        which reads the database, kept showing it unchecked no matter how many
        times it was ticked.

        One write for the whole selection, so a failure cannot leave half of it.
        """
        repo_files.replace_excluded(self.account.id, excluded,
                                    writer=self._writer)

    # ═════════════════════════════════════════════════════════════════════════
    # Pruning
    # ═════════════════════════════════════════════════════════════════════════

    def prune_local(self, excluded: list[str]) -> PruneResult:
        """Move deselected folders to the trash. **Never ``unlink()``.**

        Args:
            excluded: The folders to reclaim.

        Returns:
            What was moved and what was skipped.

        Invariant I10: this goes to the freedesktop trash. Unticking a folder in
        a settings dialog is not a delete confirmation, and a user who did it by
        accident must be able to get their files back from the trash rather than
        by re-downloading 40 GB from the cloud.

        A path that is not actually under the sync root is skipped rather than
        trashed. `assert_trashable` is the second half of that check; the first
        is here, because a bug that fed this an absolute path from elsewhere
        would otherwise trash the wrong tree.
        """
        result = PruneResult()
        root = Path(self.account.sync_root).expanduser().resolve()

        # In the mount topology — the one this client actually runs — the sync
        # root IS the FUSE mountpoint, and there are no local files to trash:
        # the bytes live in the VFS cache. `assert_trashable` refuses every path
        # inside a mount, so every prune here was skipped and unticking a folder
        # reclaimed nothing at all.
        #
        # That refusal is right, and load-bearing: moving a path inside the
        # mount to the local trash is a *delete through the mount*, which rclone
        # propagates to the cloud. Unticking a folder in a settings dialog must
        # never delete it from OneDrive. Evicting its cached copies is the
        # operation that actually frees the disk and touches nothing remote.
        if self._evict is not None and paths.is_under_fuse_mount(root):
            for rel_path in excluded:
                try:
                    result.bytes_freed += int(self._evict(rel_path) or 0)
                    result.trashed.append(rel_path)
                except Exception as exc:  # noqa: BLE001 - one folder, not all
                    result.skipped.append((rel_path, str(exc)))
                    log.warning("could not evict %s", rel_path, exc_info=True)
            return result

        for rel_path in excluded:
            target = (root / rel_path).resolve()
            if not target.exists():
                continue
            if root not in target.parents and target != root:
                result.skipped.append((rel_path, "outside the sync root"))
                log.error("refusing to prune %s: it is not under %s",
                          target, root)
                continue
            try:
                size = sum(p.stat().st_size for p in target.rglob("*")
                           if p.is_file())
                trash.assert_trashable(target)
                trash.trash_tree(target)
            except (SafetyRefusal, OSError) as exc:
                result.skipped.append((rel_path, str(exc)))
                log.warning("could not trash %s", target, exc_info=True)
                continue
            result.trashed.append(rel_path)
            result.bytes_freed += size
            log.info("moved %s to the trash (%d bytes)", target, size)

        self.pruned.emit(result)
        return result

    # ═════════════════════════════════════════════════════════════════════════
    # The mount's own view
    # ═════════════════════════════════════════════════════════════════════════

    def as_mount_excludes(self, excluded: list[str] | None = None) -> list[str]:
        """The same selection, as ``--filter`` arguments for the mount.

        Each rule carries the leading ``- `` that :func:`filters.exclude_rules`
        renders, and rclone reads that prefix only under ``--filter``. Handing
        these to ``--exclude`` would match a file literally named ``- /Photos/``
        and so exclude nothing at all.

        Args:
            excluded: The items, or ``None`` to read them from the database.

        Returns:
            The rclone filter rules of every excluded file and folder.

        The mount needs the exclusions too, and it needs them on the command
        line rather than in the filters file: a folder that is filtered out of
        bisync but still visible through the mount is a folder the user can
        open, edit and expect to sync. Two views of one selection is exactly the
        kind of disagreement this codebase is arranged to prevent.
        """
        paths = self.excluded() if excluded is None else excluded
        return [rule for rel_path in paths
                for rule in filters.exclude_rules(rel_path)]

    def exclude(self, rel_path: str) -> None:
        """Stop syncing one item, from a context menu or an issue.

        GUI thread only. Records the exclusion and asks for a restart of the
        mount, which is the only way rclone learns of it. Nothing is deleted.
        The restart is shared by every item excluded within the next minute and
        waits for uploads: see ``settle_s`` in ``MountController.restart()``.
        """
        if (rel_path or "").strip("/") in ("", "."):   # "." is the sync root
            return
        repo_files.set_selection(self.account.id, rel_path, False,
                                 writer=self._writer)
        log.info("marked %s excluded", rel_path)
        if self._remount_soon is not None:
            self._exclude_timer.start()

    def reapply(self) -> None:
        """The running mount has older rules than the selection: ask again."""
        log.warning("the running mount does not have the current folder "
                    "selection; restarting it")
        self._request_remount(self._remount_soon)

    def _apply_exclusions(self) -> None:
        """Hand what :meth:`exclude` recorded to the mount."""
        self._request_remount(self._remount_soon)
