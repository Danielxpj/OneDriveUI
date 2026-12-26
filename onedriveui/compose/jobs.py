"""What the Supervisor's scheduled jobs actually run."""

from __future__ import annotations

import logging
from typing import Any, Final

from PySide6.QtCore import QTimer

from onedriveui.bus import BUS
from onedriveui.data import db
from onedriveui.models import AccountInfo

log = logging.getLogger(__name__)

#: When a scan could not reach the mount: how long to wait, and how many times.
_SCAN_RETRY_MS: Final = 15_000
_SCAN_RETRIES: Final = 4


def _refresh_quota(pool: Any, quota: Any, engine_ref: dict) -> None:
    """Re-read the drive's usage, and report whether the cloud answered.

    Two jobs in one because they share the round trip. `operations/about` is the
    only call this client makes to Microsoft on a schedule, which makes its
    outcome the honest source for the offline rung: `note_network_result()`
    counts consecutive failures, and three of them is what "offline" means when
    the network monitor still claims a connection — a captive portal, a dropped
    VPN, a DNS server that stopped answering.

    It had no caller, so `Facts.network` never left ONLINE and the client could
    not report being offline at all. Wiring it to the mount's loopback rc would
    have been wrong: that failing means the mount died, which the mount health
    already says.
    """
    def report(ok: bool) -> None:
        supervisor = engine_ref.get("supervisor")
        if supervisor is None:
            return
        try:
            supervisor.collector.note_network_result(ok)
        except Exception:  # noqa: BLE001 - observability never breaks a tick
            log.debug("could not record the network result", exc_info=True)

    # Whether the *sample moved*, not whether an exception escaped.
    # `QuotaService.refresh()` catches `RcError`/`DaemonUnavailable`/`OSError`
    # itself and returns the cached value, so `on_error` can never fire and
    # taking `on_done` as proof of a reachable cloud reported every outage as a
    # success — leaving the OFFLINE rung permanently unreachable. `sampled_at`
    # is stamped only on a reply that actually arrived.
    before = getattr(quota.current(), "sampled_at", "")

    def done(_result: Any) -> None:
        after = getattr(quota.current(), "sampled_at", "")
        report(bool(after) and after != before)

    pool.submit(quota.refresh, kind="rc", force=True,
                on_done=done, on_error=lambda _exc: report(False))


def _prune(writer: Any, decisions: Any) -> None:
    """The hourly maintenance of ARCHITECTURE §10.

    Two things, both of which were missing. `decisions.expire_stale()` was the
    only one wired; `db.vacuum_and_prune()` — which caps the activity and issue
    tables and drops old runs — had no caller anywhere, so those tables grew
    for the life of the installation and the 5 000-row cap the schema advertises
    was never applied.

    Submitted to the writer rather than run here: it writes, and every write in
    this application goes through the one thread that owns the connection.
    """
    try:
        decisions.expire_stale()
    except Exception:  # noqa: BLE001 - one half must not stop the other
        log.warning("could not expire stale decisions", exc_info=True)
    if writer is None:
        return
    try:
        # The DELETEs only. `vacuum_and_prune` skips its own checkpoint when it
        # runs as a guest inside the writer's transaction, and that is correct:
        # every op submitted here lands inside `DbWriter`'s `BEGIN IMMEDIATE`,
        # so a `PRAGMA wal_checkpoint` scheduled alongside would be a no-op
        # however it were sequenced. The write-ahead log does not need us —
        # `wal_autocheckpoint` is SQLite's default 1000 pages and is active on
        # this database, and a clean `writer.stop()` truncates it at exit.
        writer.submit(lambda conn: db.vacuum_and_prune(conn),
                      label="vacuum_and_prune")
    except Exception:  # noqa: BLE001 - maintenance is never fatal
        log.warning("could not schedule the database prune", exc_info=True)


def _scan_cache(pool: Any, filestate: Any, ipc: Any,
                retries: int = _SCAN_RETRIES) -> None:
    """Walk the VFS cache into ``cache_index``, then repaint the file manager.

    `FileStateService.rebuild()` is what fills the table every emblem is read
    from, and nothing called it: the ``cache_scan`` job had no runner, so the
    Supervisor skipped it with a debug line and the table stayed empty. An
    empty table answers ``unknown`` for every path — deliberately, so a badge
    is never invented — and the extension draws nothing for ``unknown``. The
    whole Nautilus integration was therefore loading correctly and showing
    nothing.

    The walk is IOPool work (``cache_scan`` is a single-slot kind, because two
    rewrites of the same table would race). When it lands, every connected
    extension is told the root changed, which is the only way Nautilus re-asks.
    """
    def done(rows: Any) -> None:
        if getattr(filestate, "unreachable", False) and retries > 0:
            # A mount that is busy at start-up, and the next scan is hours away.
            QTimer.singleShot(_SCAN_RETRY_MS, lambda: _scan_cache(
                pool, filestate, ipc, retries - 1))
            return
        if ipc is None or not rows:
            return
        try:
            ipc.broadcast_invalidate([filestate.account.sync_root])
        except Exception:  # noqa: BLE001 - a repaint hint must not kill the job
            log.debug("could not broadcast the cache scan", exc_info=True)

    pool.submit(filestate.rebuild, kind="cache_scan", on_done=done)


def _scan_cache_once_mounted(account: AccountInfo, run: Any) -> None:
    """Run the first cache scan as soon as this account's mount is healthy.

    The scheduled ``cache_scan`` is seeded as "just ran", so left alone the
    first walk would happen six hours after start-up — six hours without an
    emblem. Scanning at start-up instead is not enough either: the walk needs
    the mount's rc, which is not up yet when the engine is built.
    """
    from onedriveui.models import MountHealth

    fired = False

    def on_health(acc_id: str, health: Any) -> None:
        nonlocal fired
        if fired or acc_id != account.id or health is not MountHealth.UP:
            return
        fired = True
        run()

    BUS.mount_health.connect(on_health)
