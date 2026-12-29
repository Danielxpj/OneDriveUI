"""One account's engine: its services, brought up and torn down together."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Final

from onedriveui.models import AccountInfo, SyncSnapshot, SyncState

log = logging.getLogger(__name__)

#: The services that poll the mount, in the order they are started and stopped.
LIVE_POLLERS: Final[tuple[str, ...]] = ("stats", "vfs_probe")
#: What stops with them.
_FOLLOWERS: Final[tuple[str, ...]] = ("uploads", "changes")


@dataclass(slots=True)
class Engine:
    """Everything below the UI, for one account.

    Built by :func:`build_engine` and usable with no display at all — which is
    what ``--state`` uses, and what makes the whole engine testable without a
    compositor.
    """

    account: AccountInfo
    writer: Any = None
    supervisor: Any = None
    services: dict[str, Any] = field(default_factory=dict)
    #: The limit from config, applied by `attach_live()` once a daemon exists.
    desired_bandwidth: Any = None
    #: Whether `attach_live()` has already pushed that limit to the daemons.
    _bandwidth_applied: bool = False
    #: Called once, the first time the mount is there to talk to.
    on_first_attach: Any = None
    #: Why `bring_up()` could not mount, for `Application.start()` to report.
    mount_problem: Exception | None = None
    #: `stop()` was called: nothing that was still on its way may start anything.
    stopped: bool = False

    def state(self) -> SyncState:
        if self.supervisor is None:
            return SyncState.NOT_RUNNING
        return self.supervisor.state()

    def snapshot(self) -> SyncSnapshot:
        return self.supervisor.snapshot()

    def bring_up(self) -> list[str]:
        """Start the control daemon and the mount this account needs.

        Returns:
            What went wrong, empty when everything came up.

        **This is what makes the difference between a client that works and one
        that correctly reports being broken.** ARCHITECTURE §5.2 says the
        control plane is "always up, starts before any account exists" — and
        nothing else in the running application starts it. Without this call the
        engine observes ``daemon_rcd = DOWN``, rung 5 fires, and the tray sits in
        ERROR forever: an honest report about a daemon we were supposed to have
        started ourselves.

        Not called by the headless one-shot commands. ``--state`` asks what is
        happening; installing a systemd unit as a side effect of asking a
        question would be a surprise.

        Blocking: ``ensure_running()`` waits for the daemon to answer
        ``rc/noop``. :meth:`bring_up_in_background` does not.
        """
        problem: Exception | None = None
        rcd = self.services.get("rcd")
        if rcd is not None:
            try:
                rcd.ensure_running()
            except Exception as exc:  # noqa: BLE001 - a dead daemon is a state,
                problem = exc         # not a crash
        return self._bring_up_mount(problem)

    def bring_up_in_background(self, done: Any) -> None:
        """:meth:`bring_up` without freezing the UI while the daemon starts.

        Args:
            done: Called with what went wrong, on this thread, once everything was
                tried. Not called if the engine is stopped first.
        """
        pool = self.services["pool"]

        def run(work: Any, then: Any) -> None:
            pool.submit(work, kind="rc", on_done=then,
                        on_error=lambda _exc: then(None))

        def daemon_tried(problem: Exception | None) -> None:
            if not self.stopped:
                done(self._bring_up_mount(problem))

        self.services["rcd"].ensure_running_in_background(run, daemon_tried)

    def _bring_up_mount(self, daemon_problem: Exception | None) -> list[str]:
        """The second half of :meth:`bring_up`, given how the first one went."""
        errors: list[str] = []
        self.mount_problem = None
        if daemon_problem is not None:
            errors.append(f"control daemon: {daemon_problem}")
            log.error("could not start the control daemon", exc_info=daemon_problem)

        mountd = self.services.get("mountd")
        if mountd is not None:
            try:
                mountd.ensure_mounted(self.account)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"mount: {exc}")
                self.mount_problem = exc
                log.error("could not mount %s", self.account.id, exc_info=True)

        self.attach_live()
        return errors

    def attach_live(self) -> None:
        """Point the pollers at the mount and start them.

        Separate from construction because the mount's rc port does not exist
        until `ensure_mounted()` has run — `build_engine` can only hand the
        client a placeholder, and this is where it learns the real address.

        Idempotent, so a mount restart can call it again to re-point the same
        client rather than building a second one.
        """
        client = self.services.get("mount_client")
        mountd = self.services.get("mountd")
        if client is None or mountd is None:
            return
        endpoint = mountd.endpoint(self.account)
        if endpoint is None or not getattr(endpoint, "port", 0):
            log.warning("no mount rc endpoint for %s; transfer progress and the "
                        "upload queue will be blank", self.account.id)
            return
        client.set_endpoint(endpoint)

        # The control-plane client, for sign-in.
        rcd = self.services.get("rcd")
        rcd_client = self.services.get("rcd_client")
        if rcd is not None and rcd_client is not None:
            control = rcd.endpoint()
            if control is not None and getattr(control, "port", 0):
                rcd_client.set_endpoint(control)

        for name in LIVE_POLLERS:
            poller = self.services.get(name)
            if poller is not None and not poller.running:
                poller.start()
        changes = self.services.get("changes")
        if changes is not None:
            changes.start()

        first, self.on_first_attach = self.on_first_attach, None
        if first is not None:
            try:
                first()
            except Exception:  # noqa: BLE001 - catching up can wait
                log.error("could not resume unfinished work", exc_info=True)

        # The limit the user configured, applied the moment there is something
        # to apply it to. On the pool: `ops.set_bwlimit` is a blocking rc call.
        #
        # Once per attach that actually changed something. `attach_live()` runs
        # from `bring_up()` and again whenever the mount reports UP, so applying
        # unconditionally sent two identical `core/bwlimit` round trips to two
        # daemons at every launch.
        bandwidth = self.services.get("bandwidth")
        pool = self.services.get("pool")
        if self._bandwidth_applied:
            return
        if bandwidth is not None and self.desired_bandwidth is not None:
            self._bandwidth_applied = True
            if pool is not None:
                pool.submit(bandwidth.apply, self.desired_bandwidth, kind="rc")
            else:
                bandwidth.apply(self.desired_bandwidth)

    def stop(self) -> None:
        self.stopped = True
        # Pollers first: each holds a QTimer and an in-flight request, and a
        # reply arriving after the supervisor is gone would be delivered into a
        # half-torn-down engine.
        for name in (*LIVE_POLLERS, *_FOLLOWERS):
            poller = self.services.get(name)
            if poller is not None:
                try:
                    poller.stop()
                except Exception:  # noqa: BLE001 - shutdown never raises
                    log.debug("could not stop %s", name, exc_info=True)
        # Then the clients. Each owns a QNetworkAccessManager and may still
        # hold replies; `close()` aborts them, which is what stops a reply
        # landing in a torn-down engine after the event loop has gone.
        for name in ("mount_client", "rcd_client"):
            client = self.services.get(name)
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001 - shutdown never raises
                    log.debug("could not close %s", name, exc_info=True)
        if self.supervisor is not None:
            self.supervisor.stop()
        # The writer is deliberately NOT stopped here. It is the process-wide
        # `WRITER` singleton shared by every account, so the first engine to
        # stop would close the connection the others are still writing through.
        # Its lifecycle belongs to whoever started it — `Application.quit()`,
        # after the last engine has gone.
