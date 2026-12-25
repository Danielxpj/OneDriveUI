"""The shape of ``config.json``: its section dataclasses and enumerations.

Every section of ARCHITECTURE §9, key for key and default for default, with the
tables that name them. What is done with them — coercion, migration, validation,
loading and saving — is :mod:`onedriveui.config`, which re-exports everything
here; import from there. This module never imports it back.

Annotations are strings, resolved by ``typing.get_type_hints`` in *this* module's
namespace, so every name an annotation uses must be at module scope here.
"""

from __future__ import annotations

import socket
from dataclasses import dataclass, field
from typing import Any, Final

from onedriveui import APP_ID, USER_AGENT
from onedriveui.constants import (
    ACTIVITY_CENTER_WIDTH, ACTIVITY_UI_ROWS, AUTO_UPLOAD_PERCENT,
    BISYNC_DEFAULT_MAX_DELETE_PCT, BISYNC_MAX_LOCK_MIN,
    DEFAULT_LOW_LEVEL_RETRIES, DEFAULT_RETRIES, DEFAULT_TPSLIMIT,
    DEFAULT_TPSLIMIT_BURST, MASS_DELETE_DEFAULT_THRESHOLD, MAX_CHECKERS,
    MAX_CONCURRENT_PINS, MAX_FILE_BYTES, MAX_REL_PATH_CHARS,
    MAX_TOTAL_PATH_CHARS, MAX_TRANSFERS, RC_JOB_EXPIRE, RC_PORT_RANGE,
    TICK_ACTIVE_MS, TICK_IDLE_MS,
)

__all__ = [
    "default_device_name", "AppSection", "AdvancedSection", "MountSection",
    "BackendSection", "FilesOnDemandSection", "BandwidthSection",
    "PauseSection", "NotificationsSection", "SafetySection", "FilesSection",
    "ConflictsSection", "SelectiveSection", "KfmSection",
    "OfflineFolderSection", "SharingSection", "VaultSection", "ExtrasSection",
    "IntegrationSection", "UiSection", "ACCOUNT_SECTIONS", "CHOICES",
    "VAULT_LOCK_MINUTES", "SECTION_TYPES",
]


def default_device_name() -> str:
    """The short hostname, as ``hostname -s`` reports it.

    Returns:
        The first label of the system hostname, or ``"localhost"`` when the
        name cannot be read. Used for the conflict-copy suffix, so it must be
        filesystem-safe and stable across reboots.
    """
    try:
        name = socket.gethostname()
    except OSError:
        return "localhost"
    short = name.split(".")[0].strip()
    return short or "localhost"


# ═════════════════════════════════════════════════════════════════════════════
# Section dataclasses — ARCHITECTURE §9, key for key, default for default
# ═════════════════════════════════════════════════════════════════════════════

@dataclass(slots=True)
class AppSection:
    """``app.*`` — appearance and startup behaviour."""

    theme: str = "system"
    accent_source: str = "onedrive"
    animations: str = "system"
    autostart: bool = True
    autostart_method: str = "systemd"
    start_minimized: bool = True
    keep_tray_icon_when_stopped: bool = True
    first_run_complete: bool = False
    active_account_id: str | None = None
    locale: str = "system"


@dataclass(slots=True)
class AdvancedSection:
    """``advanced.*`` — knobs no ordinary user touches."""

    rclone_path: str = "/usr/bin/rclone"
    rc_port_range: list[int] = field(
        default_factory=lambda: [RC_PORT_RANGE.start, RC_PORT_RANGE.stop - 1])
    log_level: str = "INFO"
    keep_logs_days: int = 14
    tick_idle_ms: int = TICK_IDLE_MS
    tick_active_ms: int = TICK_ACTIVE_MS
    job_expire: str = RC_JOB_EXPIRE
    user_agent: str = USER_AGENT


@dataclass(slots=True)
class MountSection:
    """``accounts[].mount.*`` — everything that becomes mount argv.

    Backend options are deliberately absent: they live in
    :class:`BackendSection` and are mirrored into ``rclone.conf``, never onto a
    command line (invariant I1).
    """

    enabled: bool = True
    cache_dir: str = "~/.cache/rclone"
    vfs_cache_max_size_gb: int = 50
    vfs_cache_max_age_hours: int = 720
    vfs_cache_min_free_space_gb: int = 5
    vfs_cache_poll_interval_s: int = 60
    poll_interval_s: int = 60
    dir_cache_time_s: int = 3600
    attr_timeout_ms: int = 1000
    read_chunk_size_mb: int = 32
    read_chunk_size_limit_mb: int = 512
    read_chunk_streams: int = 0
    write_back_s: int = 5
    handle_caching_s: int = 5
    transfers: int = MAX_TRANSFERS
    checkers: int = MAX_CHECKERS
    tpslimit: float = DEFAULT_TPSLIMIT
    tpslimit_burst: int = DEFAULT_TPSLIMIT_BURST
    retries: int = DEFAULT_RETRIES
    low_level_retries: int = DEFAULT_LOW_LEVEL_RETRIES
    umask: str = "022"
    file_perms: str = "0644"
    dir_perms: str = "0755"
    fast_fingerprint: bool = True
    links: bool = False
    allow_other: bool = False
    warm_up_on_start: bool = False
    extra_args: list[str] = field(default_factory=list)


@dataclass(slots=True)
class BackendSection:
    """``accounts[].backend.*`` — mirrored into ``rclone.conf`` only (I1)."""

    chunk_size: str = "10M"
    upload_cutoff: str = "off"
    delta: bool = True
    no_versions: bool = False
    hard_delete: bool = False
    link_scope: str = "anonymous"
    link_type: str = "view"
    link_password: str = ""
    hash_type: str = "auto"
    metadata_permissions: str = "off"
    expose_onenote_files: bool = False
    encoding: str | None = None


@dataclass(slots=True)
class FilesOnDemandSection:
    """``accounts[].files_on_demand.*``."""

    enabled: bool = True
    auto_free_up_days: int | None = None
    hydrate_concurrency: int = MAX_CONCURRENT_PINS
    pin_all_in_progress: bool = False


@dataclass(slots=True)
class BandwidthSection:
    """``accounts[].bandwidth.*`` — KB/s (1000) throughout, as the UI shows it.

    ``core/bwlimit`` is process-global, so these values are global in effect
    even though they are stored per account; the settings page says so.
    """

    limit_download: bool = False
    download_kb: int | None = None
    upload_mode: str = "none"
    upload_kb: int | None = None
    auto_percent: int = AUTO_UPLOAD_PERCENT


@dataclass(slots=True)
class PauseSection:
    """``accounts[].pause.*`` — policy only.

    The *live* pause deadline lives in SQLite: a hand-edit of this file must not
    be able to resurrect or extend a pause the user already ended.
    """

    manual_until: str | None = None
    manual_indefinite: bool = False
    on_metered: bool = True
    on_battery_saver: bool = True
    override_until: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class NotificationsSection:
    """``accounts[].notifications.*`` — Windows' five toggles plus three of ours."""

    paused: bool = True
    shared_or_edited: bool = True
    mass_delete: bool = True
    memories: bool = False
    other_accounts: bool = False
    sync_issues: bool = True
    conflicts: bool = True
    sync_complete: bool = True


@dataclass(slots=True)
class SafetySection:
    """``accounts[].safety.*``."""

    mass_delete_threshold: int = MASS_DELETE_DEFAULT_THRESHOLD
    confirm_first_delete: bool = True
    min_disk_space_mb: int = 500
    warning_min_disk_space_mb: int = 2048
    verify_weekly: bool = True
    #: Read-only. Shown in the settings page and never editable: turning it off
    #: would let an rclone data command name a path under the mount (I2).
    refuse_paths_under_mount: bool = True


@dataclass(slots=True)
class FilesSection:
    """``accounts[].files.*`` — naming and size policy."""

    name_policy: str = "windows"
    excluded_extensions: list[str] = field(
        default_factory=lambda: [".lnk", ".tmp", ".partial", ".swp"])
    max_file_bytes: int = MAX_FILE_BYTES
    max_rel_path_chars: int = MAX_REL_PATH_CHARS
    max_total_path_chars: int = MAX_TOTAL_PATH_CHARS


@dataclass(slots=True)
class ConflictsSection:
    """``accounts[].conflicts.*``."""

    policy: str = "ask"
    suffix_template: str = "-{device_name}"
    device_name: str = field(default_factory=default_device_name)


@dataclass(slots=True)
class SelectiveSection:
    """``accounts[].selective.*`` — "Choose folders"."""

    mode: str = "all"
    excluded_paths: list[str] = field(default_factory=list)


@dataclass(slots=True)
class KfmSection:
    """``accounts[].kfm.*`` — Known Folder Move."""

    desktop: bool = False
    documents: bool = False
    pictures: bool = False
    music: bool = False
    videos: bool = False
    method: str = "move"
    leave_shortcut: bool = True


@dataclass(slots=True)
class OfflineFolderSection:
    """``accounts[].offline_folder.*`` — the opt-in Topology-B bisync folder."""

    enabled: bool = False
    local_path: str = "~/OneDrive-Offline"
    remote_path: str = "onedrive:Offline"
    schedule_minutes: int = 15
    max_delete_percent: int = BISYNC_DEFAULT_MAX_DELETE_PCT
    conflict_resolve: str = "newer"
    conflict_loser: str = "pathname"
    conflict_suffix: str = "-{device_name}"
    check_access: bool = True
    check_filename: str = "RCLONE_TEST"
    max_lock: str = f"{BISYNC_MAX_LOCK_MIN}m"
    resilient: bool = True
    recover: bool = True
    track_renames: bool = True
    create_empty_src_dirs: bool = True
    compare: str = "size,modtime"
    backup_versions: bool = True


@dataclass(slots=True)
class SharingSection:
    """``accounts[].sharing.*`` — defaults for the "Copy link" flyout."""

    default_scope: str = "anonymous"
    default_type: str = "view"
    default_expiry_days: int | None = None


@dataclass(slots=True)
class VaultSection:
    """``accounts[].vault.*`` — the gocryptfs-backed Personal Vault."""

    enabled: bool = False
    backend: str = "gocryptfs"
    container_path: str = f"~/.local/share/{APP_ID}/vault"
    mount_at: str = "{sync_root}/Personal Vault"
    auto_lock_minutes: int = 20
    warn_before_minutes: int = 5


@dataclass(slots=True)
class ExtrasSection:
    """``accounts[].extras.*`` — screenshots and camera import."""

    screenshots: bool = False
    screenshots_dir: str = "{PICTURES}/Screenshots"
    camera_import: bool = False


@dataclass(slots=True)
class IntegrationSection:
    """``accounts[].integration.*`` — desktop integration toggles."""

    nautilus_extension: bool = True
    sidebar_bookmark: bool = True
    status_column: bool = True


@dataclass(slots=True)
class UiSection:
    """``accounts[].ui.*`` — remembered window geometry and list sizes."""

    activity_center_width: int = ACTIVITY_CENTER_WIDTH
    activity_rows: int = ACTIVITY_UI_ROWS
    window_geometry: dict[str, Any] = field(default_factory=dict)


#: The account sections, in the order ARCHITECTURE §9.2 lists them. Order is
#: load-bearing: it is the key order of the JSON document, which keeps a
#: hand-diff of two config files readable.
ACCOUNT_SECTIONS: Final[tuple[str, ...]] = (
    "mount", "backend", "files_on_demand", "bandwidth", "pause",
    "notifications", "safety", "files", "conflicts", "selective", "kfm",
    "offline_folder", "sharing", "vault", "extras", "integration", "ui",
)


# ═════════════════════════════════════════════════════════════════════════════
# Enumerated values — the only legal strings for the choice keys
# ═════════════════════════════════════════════════════════════════════════════

#: Dotted key -> the values ARCHITECTURE §9 allows. Used twice: :func:`load`
#: silently falls back to the default for a value outside its set, and
#: :func:`validate` refuses one. One table, so the two can never disagree.
CHOICES: Final[dict[str, tuple[str, ...]]] = {
    "app.theme": ("system", "light", "dark"),
    "app.accent_source": ("onedrive", "system"),
    "app.animations": ("system", "on", "off"),
    "app.autostart_method": ("systemd", "xdg"),
    "advanced.log_level": ("DEBUG", "INFO", "WARNING"),
    "account.kind": ("personal", "business"),
    "backend.link_scope": ("anonymous", "organization", "users"),
    "backend.link_type": ("view", "edit", "embed"),
    "backend.metadata_permissions": ("off", "read", "read,write"),
    "bandwidth.upload_mode": ("none", "auto", "limit"),
    "files.name_policy": ("windows", "rclone"),
    "conflicts.policy": ("ask", "keep_both"),
    "selective.mode": ("all", "subset"),
    "kfm.method": ("move", "symlink"),
    "offline_folder.conflict_resolve": ("newer", "older", "larger", "smaller",
                                        "none"),
    "offline_folder.conflict_loser": ("num", "pathname", "delete"),
    "sharing.default_scope": ("anonymous", "organization", "users"),
    "sharing.default_type": ("view", "edit", "embed"),
    "vault.backend": ("gocryptfs",),
}

#: The auto-lock intervals the Windows client offers.
VAULT_LOCK_MINUTES: Final[tuple[int, ...]] = (20, 60, 120, 240)

#: Section name -> dataclass, for the account sections.
SECTION_TYPES: Final[dict[str, type]] = {
    "mount": MountSection,
    "backend": BackendSection,
    "files_on_demand": FilesOnDemandSection,
    "bandwidth": BandwidthSection,
    "pause": PauseSection,
    "notifications": NotificationsSection,
    "safety": SafetySection,
    "files": FilesSection,
    "conflicts": ConflictsSection,
    "selective": SelectiveSection,
    "kfm": KfmSection,
    "offline_folder": OfflineFolderSection,
    "sharing": SharingSection,
    "vault": VaultSection,
    "extras": ExtrasSection,
    "integration": IntegrationSection,
    "ui": UiSection,
}
