"""The process-wide Nautilus server, and which account answers for a path.

``_IPC`` is rebound by :func:`_shared_ipc`, so it must never be imported by
name: the importer would keep the ``None`` it saw first.
"""

from __future__ import annotations

import logging
from typing import Any

from onedriveui.models import AccountInfo

log = logging.getLogger(__name__)


def _wire_ipc(ipc: Any, account: AccountInfo, filestate: Any,
              supervisor: Any) -> None:
    """Start the Nautilus server and give it the providers it needs.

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
    from pathlib import Path as _Path

    from onedriveui.models import RecoveryAction

    root = _Path(account.sync_root)
    # One server, many accounts: registered by root, so a path is answered by
    # the account that owns it rather than by whichever engine was wired last.
    _IPC_ACCOUNTS[account.id] = (root, filestate)

    def states(paths: Any) -> dict[str, str]:
        """Resolve each path through whichever account's root contains it."""
        out: dict[str, str] = {}
        for acc_root, acc_filestate in list(_IPC_ACCOUNTS.values()):
            rel_for: dict[str, str] = {}
            for absolute in paths:
                if absolute in out:
                    continue
                try:
                    rel_for[str(_Path(absolute).relative_to(acc_root))] = absolute
                except ValueError:
                    continue              # not this account's; try the next
            if not rel_for:
                continue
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

    def run(verb: str, paths: Any, request: Any = None) -> None:
        # Pause and resume are not recovery actions: they take a duration
        # rather than a path, and the Supervisor exposes them directly. The
        # launcher's "Pause syncing" arrives here.
        if verb in ("pause", "resume"):
            request = request or {}
            if verb == "resume":
                supervisor.request_resume()
                return
            from onedriveui.models import PauseReason

            hours = request.get("hours")
            supervisor.request_pause(PauseReason.MANUAL,
                                     int(hours) if hours else None)
            return
        try:
            action = RecoveryAction(verb)
        except ValueError:
            log.warning("file manager asked for unknown verb %r", verb)
            return
        for absolute in paths or []:
            try:
                rel = str(_Path(absolute).relative_to(root))
            except ValueError:
                log.warning("%s is outside %s; ignoring", absolute, root)
                continue
            try:
                supervisor.do(action, rel_path=rel)
            except Exception:  # noqa: BLE001 - one bad path must not kill the rest
                log.exception("%s failed for %s", verb, rel)

    ipc.set_state_provider(states)
    ipc.set_account(account.id, str(account.sync_root))
    # The full-payload signal: `action_requested` carries no arguments, and a
    # pause without its duration is a pause that cannot be honoured.
    ipc.command_requested.connect(run)
    if not ipc.start():
        log.warning("the Nautilus IPC server did not start; the file manager "
                    "will show no emblems and its menu will do nothing")


#: The one Nautilus server for this process. Created on first use.
_IPC: Any = None

#: account id -> (sync root, FileStateService). One server
#: serves every account, so a request is routed by which root contains
#: the path rather than by whichever engine was wired last.
_IPC_ACCOUNTS: dict[str, tuple] = {}


def _shared_ipc() -> Any:
    """The process-wide `IpcServer`.

    A singleton because its socket is: `paths.ipc_socket()` has no account in
    it, and two servers cannot listen on one path. Each account registers its
    own root and providers through `_wire_ipc`.
    """
    global _IPC
    if _IPC is None:
        from onedriveui.platform.ipc import IpcServer

        _IPC = IpcServer()
    return _IPC
