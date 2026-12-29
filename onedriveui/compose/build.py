"""Making one account's services, in the one order that works.

The order is stated by :data:`onedriveui.app.STARTUP_ORDER`.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Final

from onedriveui import config
from onedriveui.compose.engine import Engine
from onedriveui.compose.ipc_bridge import _shared_ipc, _wire_ipc, watch_visited
from onedriveui.compose.jobs import (
    _prune,
    _refresh_quota,
    _scan_cache,
    _scan_cache_once_mounted,
)
from onedriveui.compose.projections import _bandwidth_state, _mount_options
from onedriveui.compose.service_manager import SystemdAdapter
from onedriveui.data import db
from onedriveui.data.writer import WRITER
from onedriveui.models import AccountInfo, PauseReason, RcEndpoint

log = logging.getLogger(__name__)


#: How long "Stop syncing this item" waits for more items before the restart.
_EXCLUDE_SETTLE_S: Final[int] = 60


def _remount_for_selection(mountd: Any, account: AccountInfo, *,
                           settle_s: int = 0) -> bool | None:
    """Restart a running mount so it reads the new exclusion rules.

    Args:
        mountd: The mount controller.
        account: Whose mount.
        settle_s: How long to wait for more changes to share the restart.

    Returns:
        True when the restart is scheduled or waiting for uploads, False when it
        was refused, None when nothing is mounted — which must stay that way.
    """
    from onedriveui.models import MountHealth

    try:
        # Now as well as at the restart: if this client quits while waiting for
        # an upload, systemd still starts the next mount with the new rules.
        mountd.rewrite_unit(account)
    except Exception:  # noqa: BLE001 - the restart renders it again
        log.warning("could not re-render the mount unit for %s", account.id,
                    exc_info=True)
    if not mountd.options_for(account).get("enabled", True):
        return None
    if mountd.health(account) is MountHealth.DOWN:
        return None
    return bool(mountd.restart(account, "the folder selection changed",
                               wait_for_uploads=True, settle_s=settle_s))


def build_engine(account: AccountInfo, *, cfg: Any = None,
                 writer: Any = None, headless: bool = False) -> Engine:
    """Wire the engine for one account, in :data:`STARTUP_ORDER`.

    Args:
        account: The account to drive.
        cfg: A loaded config, or ``None`` to load one.
        writer: A started :class:`~onedriveui.data.writer.DbWriter`, or ``None``
            to start one.
        headless: Skip the notifier and the IPC server. ``--state`` uses this;
            so does a test that does not want a D-Bus connection.

    Returns:
        The :class:`Engine`, not yet started.

    Imports are deferred into the function body on purpose. Importing the whole
    service layer at module scope would make ``onedriveui --version`` pay for
    ``rclone``'s transport, the database and Qt's widget set, and would make an
    import cycle out of the fact that the Supervisor knows about the services
    and the services are handed the Supervisor.
    """
    from onedriveui.platform.iopool import instance as io_pool
    from onedriveui.platform.power import PowerPolicy
    from onedriveui.rc import RCLONE_DEFAULT
    from onedriveui.rc.auth import AuthFlow
    from onedriveui.rc.client import RcClient
    from onedriveui.rc.daemon import RcdSupervisor
    from onedriveui.rc.mountd import MountController
    from onedriveui.rc.stats import StatsPoller, VfsStatsPoller
    from onedriveui.sync.bandwidth import BandwidthController
    from onedriveui.sync.changes import ChangeWatcher
    from onedriveui.sync.activity import ActivityFeed
    from onedriveui.sync.decisions import DecisionCenter
    from onedriveui.sync.filestate import FileStateService
    from onedriveui.sync.issues import IssueEngine
    from onedriveui.sync.pause import PauseManager
    from onedriveui.sync.pinner import Pinner
    from onedriveui.sync.accounts import AccountManager
    from onedriveui.sync.browse import RemoteBrowser
    from onedriveui.sync.quota import QuotaService
    from onedriveui.sync.selective import SelectiveSync
    from onedriveui.sync.supervisor import Supervisor
    from onedriveui.sync.uploads import UploadTracker

    cfg = cfg if cfg is not None else config.load()
    if writer is None:
        writer = WRITER
        writer.start_writer()

    pool = io_pool()

    def on(kind: str) -> Any:
        """``(work, done)``: ``work`` on a worker, ``done(None)`` if it failed."""
        def run(work: Any, done: Any) -> None:
            pool.submit(work, kind=kind, on_done=done,
                        on_error=lambda _exc: done(None))
        return run

    # Asking rclone, and reading through the mount: different threads, because the
    # second can take for ever. See `iopool.MOUNT_KINDS`.
    on_pool, on_mount = on("rc"), on("mount")

    systemd = SystemdAdapter()
    rcd = RcdSupervisor(systemd,
                        rclone_path=cfg.get("advanced.rclone_path",
                                            RCLONE_DEFAULT))
    # `rclone_path` as well: it was passed to the daemon and not to the mount,
    # so the "Which rclone" setting moved the control plane onto a different
    # binary while every mount kept running the default one.
    mountd = MountController(systemd,
                             options=lambda acc: _mount_options(cfg, acc),
                             rclone_path=cfg.get("advanced.rclone_path",
                                                 RCLONE_DEFAULT))
    power = PowerPolicy()

    def rc_endpoint() -> Any:
        return rcd.endpoint()

    def mount_endpoint() -> Any:
        return mountd.endpoint(account)

    # The live view of what rclone is doing comes from the MOUNT's own rc, not
    # from the control plane. A file written into the mount is uploaded by the
    # mount process itself, so that process is the only one that can see the
    # transfer while it is happening or the queue behind it — the control daemon
    # knows nothing about either.
    #
    # Port 0 until `bring_up()` learns the real one from `mountd`. Nothing polls
    # before then: `attach_live()` is what starts these.
    mount_client = RcClient(RcEndpoint(kind="mount", host="127.0.0.1", port=0,
                                       account_id=account.id))
    # A second client for the control plane. Sign-in runs `config/create` there,
    # not against the mount, and it must not block the GUI thread while the user
    # is away in a browser.
    rcd_client = RcClient(RcEndpoint(kind="rcd", host="127.0.0.1", port=0))
    # `group=None` on purpose, against `StatsPoller`'s own advice. That warning
    # is about the control plane, where a global `core/stats` sums every
    # operation the client ever ran and no progress bar can ever complete. The
    # mount is the opposite case: its uploads belong to no named group, so a
    # group filter would match nothing at all. Both consumers here read
    # `transferring[]`, which is the live in-flight list and is per-transfer
    # accurate either way; the cumulative aggregates are not used for state.
    stats = StatsPoller(mount_client, account_id=account.id, group=None,
                        writer=writer, moves=headless)
    vfs_probe = VfsStatsPoller(mount_client)

    # Re-authorisation. Without this the token simply expires and the client is
    # stuck: the tray goes to "Sign in required", the Activity Center shows a
    # correctly-worded Sign in button and the toast carries the same action —
    # and all three reached `_do_sign_in`, which logged one warning and
    # returned. There was no way to sign in again from the application at all.
    auth = AuthFlow(rcd_client)

    quota = QuotaService(account, endpoint=rc_endpoint)
    # Both daemons: `core/bwlimit` is per-process, so throttling only the
    # control plane would leave the mount — which does the actual uploading —
    # running flat out. A callable because the mount's port changes on restart.
    def live_endpoints() -> list[Any]:
        found = []
        for ep in (rcd.endpoint(), mountd.endpoint(account)):
            if ep is not None and getattr(ep, "port", 0):
                found.append(ep)
        return found

    bandwidth = BandwidthController(endpoints=live_endpoints, writer=writer)
    pause = PauseManager(account, writer=writer,
                         config_get=lambda key, default=None: cfg.get(key, default))
    # Before any other write. See `db.ensure_account`: without this row every
    # write below it is refused by the foreign key, silently.
    try:
        writer.submit_sync(lambda conn: db.ensure_account(conn, account),
                           label="ensure_account")
    except Exception:  # noqa: BLE001 - reported; the services still build
        log.error("could not record account %s in the database", account.id,
                  exc_info=True)
    issues = IssueEngine(account, writer=writer)
    activity = ActivityFeed(account, writer=writer, issues=issues)
    # The poller stores finished transfers itself; this only tells the UI.
    stats.activity.connect(activity.publish)
    stats.transfers_updated.connect(activity.transfers_updated)
    decisions = DecisionCenter(account, writer=writer)
    # `submit` is how hydration leaves the GUI thread. Without it the Pinner
    # ran a 4 MiB-at-a-time read of every pinned file — and the whole-drive walk
    # behind "Always keep on this device" — inline on the thread painting the
    # UI, which is the freeze §7.3 exists to prevent.
    pinner = Pinner(account, endpoint=mount_endpoint, writer=writer,
                    issues=issues, activity=activity,
                    submit=lambda fn: pool.submit(fn, kind="hydrate"),
                    run=lambda work, done: pool.submit(
                        work, kind="evict", on_done=done),
                    walk=lambda work, done: pool.submit(
                        work, kind="mount", on_done=done))
    filestate = FileStateService(account, endpoint=mount_endpoint, writer=writer)

    # The two Settings actions that confirmed and then did nothing. `services`
    # never carried either key, so `page_account` looked them up, got `None`,
    # and returned — "Choose folders" discarded the user's selection and
    # "Unlink this PC" showed its confirmation and unlinked nothing.
    selective = SelectiveSync(account, writer=writer,
                              evict=lambda rel: pinner.free_up_space(rel),
                              remount=lambda: _remount_for_selection(mountd, account),
                              remount_soon=lambda: _remount_for_selection(
                                  mountd, account, settle_s=_EXCLUDE_SETTLE_S))
    # Both halves of "Choose folders", which reached rclone through neither
    # until now. `as_mount_excludes()` had no caller in the product at all, and
    # `build_argv()` took no rules, so unticking a folder evicted its cache and
    # recorded the exclusion while the mount carried on serving it — and
    # anything that walked the tree downloaded it straight back.
    #
    # The provider is attached here rather than passed to the constructor
    # because the controller is built above, before the pinner the selection
    # service's evictor needs.
    mountd.set_excludes_provider(lambda _acc: selective.as_mount_excludes())
    accounts_mgr = AccountManager(endpoint=rc_endpoint, writer=writer,
                                  stop_mount=mountd.unmount)
    browser = RemoteBrowser(account, endpoint=rc_endpoint)

    notifier = None
    ipc = None
    if not headless:
        from onedriveui.platform.notify import Notifier

        notifier = Notifier()
        # One server for the process. The socket path is process-wide, so a
        # second account building its own would find the path taken and fail to
        # listen — silently taking the file manager integration down for both.
        ipc = _shared_ipc()

    #: Filled in immediately below; the quota job needs the Supervisor that is
    #: being constructed with it.
    engine_ref: dict[str, Any] = {}

    supervisor = Supervisor(
        account, rcd=rcd, mountd=mountd, pause=pause, quota=quota,
        power=power, issues=issues, pinner=pinner, notifier=notifier,
        ipc=ipc, writer=writer,
        # `--state` takes one observation and prints it, so it has to wait.
        run=None if headless else on_pool,
        look=None if headless else on_mount,
        ask=None if headless else on("health"),
        # Four inputs the collector has always declared and never been given.
        # Without them `FactCollector` sees no transfers, an upload queue of
        # zero and no hydration jobs, so the ladder can only ever decide
        # "up to date" — the client was structurally incapable of reporting
        # that it was syncing.
        stats=stats,
        vfs_stats=lambda: vfs_probe.last,
        pin_jobs=pinner.active,
        auth=auth,
        # `QuotaService.refresh` documents itself as "Blocking, and therefore
        # for an IOPool worker: the GUI thread reads current() instead" — and
        # was being called straight off the tick, which IS the GUI thread. It is
        # a round trip to Microsoft, so a slow network froze the tray for as
        # long as the cloud took to answer. ARCHITECTURE §7.6 bans exactly this.
        jobs_runner={"quota": lambda: _refresh_quota(pool, quota, engine_ref),
                     "cache_scan": lambda: _scan_cache(pool, filestate, ipc),
                     "prune": lambda: _prune(writer, decisions)})
    # The first walk, so the emblems appear at start-up rather than at the
    # first six-hourly scan. See `_scan_cache` for why there were none at all.
    if not headless:
        _scan_cache_once_mounted(account, lambda: _scan_cache(pool, filestate, ipc))

    # The engine is handed to the services that need to act through it, after
    # the Supervisor exists. `do()` is the single entry point, so this back
    # reference is how a fix offered by an issue reaches the same guards as the
    # identical menu item.
    issues._supervisor = supervisor
    # Without this "Stop syncing this item" was handed back and forth between
    # `IssueEngine` and `do()`, and recorded nothing.
    issues._selective = selective
    engine_ref["supervisor"] = supervisor

    def on_restart_refused(acc_id: str, invariant: str, detail: str) -> None:
        if acc_id == account.id:
            supervisor.report_mount_problem(invariant, detail)

    mountd.restart_refused.connect(on_restart_refused)

    # Whether this account is meant to have a mount at all. Without it an
    # account whose mount is deliberately off reports the mount as DOWN for
    # ever, and the ladder shows a permanent error for a state the user chose.
    # `FactCollector.set_mount_enabled` existed and had no caller.
    supervisor.collector.set_mount_enabled(
        bool(cfg.get("mount.enabled", True, account_id=account.id)))

    def retry_uploads(rel_path: str, report: Any) -> None:
        if pause.active() is not PauseReason.NONE:
            log.info("uploads are paused; %s was not tried again",
                     rel_path or "nothing")
            report(False)
            return

        def work() -> bool:
            from onedriveui.rc import vfs

            endpoint = mount_endpoint()
            if endpoint is None:
                return False
            log.info("tried %d waiting uploads again",
                     vfs.retry_uploads(endpoint, rel_path))
            return True

        on_pool(work, report)

    issues._retry = retry_uploads
    issues._run = on_mount
    issues._pinner = pinner

    def on_first_attach() -> None:
        """What an earlier run left unfinished, now that the mount answers."""
        on_pool(lambda: mountd.filters_outdated(account),
                lambda outdated: selective.reapply() if outdated else None)
        issues.recheck()
        pinner.resume()

    uploads = UploadTracker(endpoint=mount_endpoint, run=on_pool)
    vfs_probe.vfs_updated.connect(uploads.on_vfs)
    stats.transfers_updated.connect(uploads.on_transfers)
    changes = ChangeWatcher(account, report=activity.record_change, run=on_mount)

    # The file-manager integration, which was built and then never switched on.
    if ipc is not None:
        _wire_ipc(ipc, account, filestate, supervisor)
        watch_visited(account.id, changes)
        # It asks again about a waiting file only a few times, and a pause or a
        # long queue outlasts that.
        uploads.arrived.connect(lambda names: ipc.broadcast_invalidate(
            [str(Path(account.sync_root).expanduser() / name) for name in names]))

    return Engine(account=account, writer=writer, supervisor=supervisor,
                  desired_bandwidth=_bandwidth_state(cfg),
                  on_first_attach=on_first_attach,
                  services={"rcd": rcd, "mountd": mountd, "power": power,
                            "quota": quota, "pause": pause, "issues": issues,
                            "activity": activity, "decisions": decisions,
                            "pinner": pinner, "filestate": filestate,
                            "selective": selective, "accounts": accounts_mgr,
                            "browse": browser,
                            "notifier": notifier, "ipc": ipc,
                            "mount_client": mount_client,
                            "rcd_client": rcd_client, "auth": auth,
                            "stats": stats,
                            "vfs_probe": vfs_probe, "bandwidth": bandwidth,
                            "uploads": uploads, "changes": changes,
                            "pool": pool})
