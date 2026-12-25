"""Config sections, as the values the services take."""

from __future__ import annotations

from typing import Any

from onedriveui.models import AccountInfo


def _bandwidth_state(cfg: Any) -> Any:
    """The configured limits, as the model the controller applies.

    The three `bandwidth.*` keys the Settings page writes have meant nothing
    until now: `BandwidthController` was never constructed, so nothing ever
    called `core/bwlimit` and a user who set 500 KB/s watched rclone transfer at
    line rate. This is the projection that makes those controls real.

    `upload_mode` is a tri-state (`"none"`, `"auto"`, `"limit"`), not a boolean:
    "auto" hands the ceiling to `AutoUploadController` rather than pinning it,
    so it must not be read as a manual limit of zero.
    """
    from onedriveui.models import BandwidthState

    get = cfg.get
    mode = get("bandwidth.upload_mode", "none")
    return BandwidthState(
        download_kb=(get("bandwidth.download_kb")
                     if get("bandwidth.limit_download", False) else None),
        upload_kb=get("bandwidth.upload_kb") if mode == "limit" else None,
        upload_auto=(mode == "auto"),
        auto_percent=get("bandwidth.auto_percent", 70) or 70,
    )


def _mount_options(cfg: Any, account: AccountInfo) -> dict[str, Any]:
    """The ``accounts[].mount`` block for one account, as a plain mapping.

    Injected into `MountController` rather than imported by it, so the rc layer
    never depends on `config.py` — which is what let the two be built in
    parallel and what lets a test drive a mount with four keys instead of forty.
    """
    try:
        section = cfg.account(account.id).mount
    except Exception:  # noqa: BLE001 - a missing account falls back to defaults
        return {}
    return {f: getattr(section, f) for f in getattr(section, "__slots__", ())}
