"""First-run setup: the wizard, sign-in, and the account it records."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Final

from onedriveui import config, paths
from onedriveui.bus import BUS
from onedriveui.compose.projections import _mount_options
from onedriveui.compose.service_manager import SystemdAdapter

if TYPE_CHECKING:
    from onedriveui.app import Application

log = logging.getLogger(__name__)

#: The rclone remote name first-run setup creates. One name, because the
#: wizard configures exactly one account and every later account is added
#: through Settings.
WIZARD_REMOTE: Final[str] = "onedrive"


def run_first_run(app: Application) -> None:
    """Show the setup wizard for `app`, and start it for real once it finishes.

    `app.config` is read and assigned on `app` itself, never through a local:
    `Application.start()` runs again at the end and must see the new account.
    """
    from onedriveui.rc import RCLONE_DEFAULT
    from onedriveui.rc.daemon import RcdSupervisor
    from onedriveui.rc.mountd import MountController
    from onedriveui.ui.wizard import SetupWizard

    # The wizard's finalize step starts the control daemon and the mount; it
    # reads both out of `services` and does nothing without them, so a
    # wizard built with none would walk the user through seven pages and
    # then set nothing up. There is no account yet, so these are built here
    # rather than taken from an engine that cannot exist.
    systemd = SystemdAdapter()
    rclone = app.config.get("advanced.rclone_path", RCLONE_DEFAULT)
    services = {
        "rcd": RcdSupervisor(systemd, rclone_path=rclone),
        "mountd": MountController(
            systemd, rclone_path=rclone,
            options=lambda acc: _mount_options(app.config, acc)),
    }
    wizard = SetupWizard(None, config=app.config, services=services)
    app._windows["__wizard__"] = wizard

    # Sign-in. `sign_in_requested` was emitted by the wizard's own button
    # and connected by nothing, and no production code anywhere wrote an
    # account into `config.json` — so the wizard could not produce the one
    # thing it exists to produce. These two halves are that path.
    from onedriveui.models import RcEndpoint
    from onedriveui.rc.auth import AuthFlow
    from onedriveui.rc.client import RcClient

    rcd = services["rcd"]
    rcd_client = RcClient(RcEndpoint(kind="rcd", host="127.0.0.1", port=0),
                          parent=wizard)
    auth = AuthFlow(rcd_client, parent=wizard)
    # Parented to the wizard on purpose: `AuthFlow` polls every 250 ms and
    # `RcClient` owns a QNetworkAccessManager, and a bare QObject dropped
    # mid-flight is the lifetime bug this rewire has already hit twice.
    services["auth"] = auth

    def sign_in() -> None:
        from onedriveui.platform.iopool import instance as io_pool

        def run(work, done) -> None:
            io_pool().submit(work, kind="rc", on_done=done,
                             on_error=lambda _exc: done(None))

        def daemon_tried(problem: Exception | None) -> None:
            try:
                if problem is not None:
                    raise problem
                endpoint = rcd.endpoint()
                if endpoint is not None and getattr(endpoint, "port", 0):
                    rcd_client.set_endpoint(endpoint)
                auth.start(WIZARD_REMOTE)
            except Exception:  # noqa: BLE001 - reported, never a crash
                log.exception("could not start sign-in")
                BUS.auth_finished.emit(False, "could not start sign-in")

        rcd.ensure_running_in_background(run, daemon_tried)

    def signed_in(ok: bool, message: str) -> None:
        """Record the remote rclone just created as this client's account."""
        if not ok:
            log.warning("sign-in did not complete: %s", message)
            return
        try:
            account = config.AccountConfig(id=WIZARD_REMOTE,
                                           remote=WIZARD_REMOTE)
            account.sync_root = str(paths.default_sync_root())
            app.config.accounts = [
                a for a in app.config.accounts if a.id != account.id
            ] + [account]
            app.config.app.active_account_id = account.id
            config.save(app.config, emit=False)
            wizard.account = account.to_account_info()
            log.info("signed in; %s is now configured", account.id)
        except Exception:  # noqa: BLE001 - the user is told by the wizard
            log.exception("could not record the new account")

    wizard.sign_in_requested.connect(sign_in)
    auth.finished.connect(signed_in)

    def done(report: Any) -> None:
        app.config = config.load()
        app._windows.pop("__wizard__", None)
        wizard.close()
        if app.accounts():
            app.start()
            return
        # Nothing was configured. Leaving the process alive would leave an
        # invisible client holding the single-instance socket, so every
        # later launcher click would be swallowed by a window that is not
        # there. Say so and go.
        errors = "; ".join(getattr(report, "errors", ()) or ())
        log.error("setup finished without configuring an account%s",
                  f": {errors}" if errors else "")
        app.quit()

    wizard.finished.connect(done)
    wizard.show()
    wizard.raise_()
    wizard.activateWindow()
