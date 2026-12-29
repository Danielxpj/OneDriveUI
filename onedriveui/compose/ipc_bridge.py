"""The process-wide Nautilus server, and which account answers for a path.

``_IPC`` is rebound by :func:`_shared_ipc`, so it must never be imported by
name: the importer would keep the ``None`` it saw first.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from PySide6.QtCore import QTimer

from onedriveui.models import AccountInfo, PauseReason, RecoveryAction

log = logging.getLogger(__name__)


def _wire_ipc(ipc: Any, account: AccountInfo, filestate: Any,
              supervisor: Any) -> None:
    """Register one account with the Nautilus server, and start it.

    `IpcServer` was constructed and then abandoned: `start()` was never called,
    no state provider was ever set, and nothing subscribed to the actions it
    emits — despite its own docstring saying the Supervisor listens. The whole
    file-manager integration was inert: no emblems, a context menu whose verbs
    reached nothing, and no push invalidation.

    The state provider is the adapter between two different vocabularies. The
    extension asks about **absolute** paths, because that is what Nautilus hands
    it; `FileStateService` answers about paths **relative to the sync root**,
    because that is what the VFS cache is indexed by. Anything outside the root
    is dropped rather than guessed at — a file on another filesystem has no
    sync state, and inventing one would draw a badge that means nothing.

    Args:
        ipc: The server.
        account: Whose sync root the paths are relative to.
        filestate: The `FileStateService` answering the lookups.
        supervisor: Where verbs go. `do()` is the only way to change anything.
    """
    # One server, many accounts: registered by root, so a path is answered by
    # the account that owns it rather than by whichever engine was wired last.
    _IPC_ACCOUNTS[account.id] = (Path(account.sync_root), filestate, supervisor)
    ipc.set_account(account.id, str(account.sync_root))
    if not ipc.start():
        log.warning("the Nautilus IPC server did not start; the file manager "
                    "will show no emblems and its menu will do nothing")


#: account id -> its `ChangeWatcher`.
_WATCHERS: dict[str, Any] = {}


def watch_visited(account_id: str, watcher: Any) -> None:
    """Have `watcher` follow the folders the file manager shows."""
    _WATCHERS[account_id] = watcher


def _visited(account_id: str, rel_paths: Any) -> None:
    watcher = _WATCHERS.get(account_id)
    if watcher is not None:
        for folder in {path.rpartition("/")[0] for path in rel_paths}:
            watcher.look_at(folder)


def _states(paths: Any) -> dict[str, str]:
    """Resolve each path through whichever account's root contains it."""
    out: dict[str, str] = {}
    for acc_id, (acc_root, acc_filestate, _supervisor) in list(
            _IPC_ACCOUNTS.items()):
        rel_for: dict[str, str] = {}
        for absolute in paths:
            if absolute in out:
                continue
            try:
                rel_for[str(Path(absolute).relative_to(acc_root))] = absolute
            except ValueError:
                continue              # not this account's; try the next
        if not rel_for:
            continue
        _visited(acc_id, rel_for)
        try:
            found = acc_filestate.statuses(list(rel_for))
        except Exception:  # noqa: BLE001 - one account must not blank the rest
            log.debug("could not read states under %s", acc_root,
                      exc_info=True)
            continue
        for rel, status in found.items():
            if rel in rel_for:
                out[rel_for[rel]] = str(status.state)
    return out


def _owned(paths: Any) -> list[tuple[Any, str]]:
    """``(supervisor, path relative to its root)`` for each path with an owner."""
    out: list[tuple[Any, str]] = []
    for absolute in paths or []:
        for root, _filestate, supervisor in _IPC_ACCOUNTS.values():
            try:
                rel = str(Path(absolute).relative_to(root))
            except ValueError:
                continue
            out.append((supervisor, rel))
            break
        else:
            log.warning("%s is outside every account's folder; ignoring", absolute)
    return out


def _run_command(verb: str, paths: Any, request: Any = None) -> None:
    """Carry out one command from the socket, on the account that owns it.

    Connected once for the process, by :func:`_shared_ipc`.
    """
    # Pause and resume are not recovery actions: they take a duration rather
    # than a path, and the Supervisor exposes them directly. The launcher's
    # "Pause syncing" arrives here, without paths: it means the whole client,
    # so every account. With paths, only their owners; `--account` names one.
    if verb in ("pause", "resume"):
        only = str((request or {}).get("account") or "")
        if only and only not in _IPC_ACCOUNTS:
            log.warning("%s asked for the unknown account %r; ignoring", verb, only)
            return
        supervisors = [entry[2] for acc_id, entry in _IPC_ACCOUNTS.items()
                       if not only or acc_id == only]
        if paths:
            owners = [supervisor for supervisor, _rel in _owned(paths)]
            supervisors = [s for s in supervisors if any(s is o for o in owners)]
        hours = (request or {}).get("hours")
        for supervisor in supervisors:
            try:
                if verb == "resume":
                    supervisor.request_resume()
                else:
                    supervisor.request_pause(PauseReason.MANUAL,
                                             int(hours) if hours else None)
            except Exception:  # noqa: BLE001 - one account must not stop the rest
                log.exception("%s failed", verb)
        return
    try:
        action = RecoveryAction(verb)
    except ValueError:
        log.warning("file manager asked for unknown verb %r", verb)
        return
    _carry_out(action, _owned(paths))


#: Items of one command carried out before the event loop gets its turn. Each can
#: wait for a database commit, and a selection can be thousands of files.
_AT_ONCE = 16


def _carry_out(action: RecoveryAction, items: list[tuple[Any, str]]) -> None:
    for supervisor, rel in items[:_AT_ONCE]:
        try:
            supervisor.do(action, rel_path=rel)
        except Exception:  # noqa: BLE001 - one bad path must not kill the rest
            log.exception("%s failed for %s", action.value, rel)
    rest = items[_AT_ONCE:]
    if rest:
        QTimer.singleShot(0, lambda: _carry_out(action, rest) if _IPC_ACCOUNTS
                          else None)


#: The one Nautilus server for this process. Created on first use.
_IPC: Any = None

#: account id -> (sync root, FileStateService, Supervisor). One server
#: serves every account, so a request is routed by which root contains
#: the path rather than by whichever engine was wired last.
_IPC_ACCOUNTS: dict[str, tuple] = {}


def _shared_ipc() -> Any:
    """The process-wide `IpcServer`.

    A singleton because its socket is: `paths.ipc_socket()` has no account in
    it, and two servers cannot listen on one path. Each account registers its
    own root and services through `_wire_ipc`.
    """
    global _IPC
    if _IPC is None:
        from onedriveui.platform.ipc import IpcServer

        _IPC = IpcServer()
        _IPC.set_state_provider(_states)
        # The full-payload signal: `action_requested` carries no arguments, and
        # a pause without its duration is a pause that cannot be honoured.
        _IPC.command_requested.connect(_run_command)
    return _IPC


def stop_ipc() -> None:
    """Stop the server and remove its socket, if this process made one.

    A headless command never makes one, so it can never take away the socket of
    the client that is running. Idempotent.
    """
    global _IPC
    ipc, _IPC = _IPC, None
    _IPC_ACCOUNTS.clear()
    _WATCHERS.clear()
    if ipc is not None:
        ipc.stop()
