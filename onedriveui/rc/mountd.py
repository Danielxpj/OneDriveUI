"""The data plane: ``onedriveui-mount@<account>.service``, liveness and recovery.

The mount is owned by systemd, not by the GUI and not by the rc daemon. That
buys ``Restart=on-failure``, an ``ExecStop`` that always runs, ``sd_notify``
readiness — ``Type=notify`` means the unit is ``active`` only once the mount is
actually usable — and a free telemetry channel in ``StatusText``. It also means a
GUI crash cannot unmount the user's files.

Three facts shape everything here, all measured on this machine:

* **A dead mount is indistinguishable from a live one in ``/proc``.** After a
  ``SIGKILL`` the ``/proc/self/mounts`` line survives, ``os.path.ismount()``
  still returns ``True``, and every access fails with ``ENOTCONN`` (errno 107).
  Liveness therefore needs the ``/proc`` line **and** a ``statvfs()`` that does
  not raise — invariant I6. Recovery is exactly one command, ``fusermount3 -uz``.
* **``mount/mount`` is banned** (invariant I7). A duplicate VFS is permanently
  unaddressable, and ``mount/listmounts`` cannot even see a CLI-started mount, so
  ``/proc/self/mounts`` is the only honest enumeration.
* **No backend flag may reach the argv** (invariant I1). ``build_argv()`` checks
  its own output, so the ``onedrive{HASH}:`` rename that orphans the whole VFS
  cache cannot be introduced by editing this file.
"""

from __future__ import annotations

import errno
import logging
import os
import shlex
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal

from onedriveui import APP_DISPLAY_NAME, USER_AGENT, paths
from onedriveui.bus import BUS
from onedriveui.constants import (
    DEFAULT_LOW_LEVEL_RETRIES,
    DEFAULT_RETRIES,
    DEFAULT_TPSLIMIT,
    DEFAULT_TPSLIMIT_BURST,
    MANDATORY_EXCLUDES,
    MAX_CHECKERS,
    MAX_TRANSFERS,
    MOUNT_RESTART_LADDER_S,
    MOUNT_RESTART_MAX_PER_HOUR,
    ORDERING_DAEMON,
    UNIT_MOUNT_TMPL,
)
from onedriveui.errors import (ConfigError, DaemonUnavailable, MountLost, RcError,
                               SafetyRefusal)
from onedriveui.models import AccountInfo, MountHealth, RcEndpoint
from onedriveui.platform import bounded
from onedriveui.rc import FUSERMOUNT3, RCLONE_DEFAULT
from onedriveui.rc import endpoints as _endpoints
from onedriveui.rc import guards
from onedriveui.rc.client import call_blocking, is_alive
from onedriveui.rc.daemon import (SystemdLike, rc_pass_env_line,
                                  rc_pass_from_unit, unit_escape, unit_quote)

__all__ = [
    "DEFAULT_MOUNT_OPTIONS",
    "MOUNT_EXCLUDE_DIRS",
    "MountController",
    "fusermount_unmount",
    "is_live",
    "rclone_mounts",
    "systemctl_status_text",
]

log = logging.getLogger(__name__)

#: Where root allows ordinary users the ``allow_other`` mount option.
FUSE_CONF = Path("/etc/fuse.conf")


def allow_other_permitted() -> bool:
    """Whether this machine lets a user's mount be read by other users."""
    try:
        lines = FUSE_CONF.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    return any(line.strip() == "user_allow_other" for line in lines)


def _filters_in(argv: Sequence[str]) -> list[str]:
    return [value for flag, value in zip(argv, argv[1:]) if flag == "--filter"]

#: The three directory trees §5.3 keeps out of the mount, derived from the frozen
#: :data:`~onedriveui.constants.MANDATORY_EXCLUDES` so the mount argv and the
#: bisync filters file can never drift apart. `.Trash-1000/` is the file-manager
#: trash created *inside* the mount, which would otherwise be uploaded; the other
#: two are our own recycle bin and version store on the remote.
MOUNT_EXCLUDE_DIRS: tuple[str, ...] = tuple(
    rule[2:-1] for rule in MANDATORY_EXCLUDES
    if rule.startswith("- ") and rule.endswith("/")
)

#: The `accounts[].mount` block of ARCHITECTURE §9.2, which is also exactly the
#: argv of §5.3. `MountController` takes a provider so `config.py` (WP-01) can
#: override any of them per account; these are the values the specification
#: fixes, and every one of them is a decision:
#:
#:   * `vfs_cache_max_age_hours = 720`, not rclone's 1 h default, which would
#:     evict a file the user just marked "Always keep on this device".
#:   * `read_chunk_streams = 0`. Parallel streams cause Graph 429s.
#:   * `poll_interval_s` must stay strictly below `dir_cache_time_s` or polling
#:     buys nothing.
#:   * `transfers` and `checkers` are capped at OneDrive Personal's real limits.
DEFAULT_MOUNT_OPTIONS: dict[str, Any] = {
    "enabled": True,
    "cache_dir": "~/.cache/rclone",
    "vfs_cache_max_size_gb": 50,
    "vfs_cache_max_age_hours": 720,
    "vfs_cache_min_free_space_gb": 5,
    "vfs_cache_poll_interval_s": 60,
    "poll_interval_s": 60,
    "dir_cache_time_s": 3600,
    "attr_timeout_ms": 1000,
    "read_chunk_size_mb": 32,
    "read_chunk_size_limit_mb": 512,
    "read_chunk_streams": 0,
    "write_back_s": 5,
    "handle_caching_s": 5,
    "transfers": MAX_TRANSFERS,
    "checkers": MAX_CHECKERS,
    "tpslimit": DEFAULT_TPSLIMIT,
    "tpslimit_burst": DEFAULT_TPSLIMIT_BURST,
    "retries": DEFAULT_RETRIES,
    "low_level_retries": DEFAULT_LOW_LEVEL_RETRIES,
    "umask": "022",
    "file_perms": "0644",
    "dir_perms": "0755",
    "fast_fingerprint": True,
    "links": False,
    "allow_other": False,
    "warm_up_on_start": False,
    "extra_args": [],
}

#: `statvfs()` errnos that mean "the FUSE daemon behind this mountpoint is gone".
_STALE_ERRNOS = frozenset({
    errno.ENOTCONN, errno.ENODEV, errno.EIO, errno.ESTALE, errno.ECONNABORTED,
})

_SECONDS_PER_HOUR = 3600

#: How long :func:`is_live` waits for the mount. It is asked on the GUI thread, and
#: a mount that is well answers in microseconds.
LIVE_TIMEOUT_S = 0.25

#: How long a restart held up by an upload waits before looking again.
_RECHECK_LADDER_S = (10, 30, 60)


# ─────────────────────────────────────────────────────────────────────────────
# Formatting helpers — these produce §5.3's exact spellings
# ─────────────────────────────────────────────────────────────────────────────

def _dur(seconds: float) -> str:
    """Seconds as rclone's compact duration: ``3600`` → ``"1h"``, ``60`` → ``"1m"``."""
    value = int(seconds)
    if value and value % _SECONDS_PER_HOUR == 0:
        return f"{value // _SECONDS_PER_HOUR}h"
    if value and value % 60 == 0:
        return f"{value // 60}m"
    return f"{value}s"


def _dur_ms(milliseconds: float) -> str:
    """Milliseconds as a duration: ``1000`` → ``"1s"``, ``250`` → ``"250ms"``."""
    value = int(milliseconds)
    if value and value % 1000 == 0:
        return f"{value // 1000}s"
    return f"{value}ms"


def _num(value: float) -> str:
    """``8.0`` → ``"8"``, ``8.5`` → ``"8.5"`` — rclone accepts both, the doc says 8."""
    number = float(value)
    return str(int(number)) if number.is_integer() else str(number)


# ─────────────────────────────────────────────────────────────────────────────
# I6 — liveness
# ─────────────────────────────────────────────────────────────────────────────

def rclone_mounts() -> list[tuple[str, Path]]:
    """Every ``fuse.rclone`` mount on this machine, from ``/proc/self/mounts``.

    Returns:
        ``[(fs_name, mountpoint)]``. ``fs_name`` is the raw device field the
        kernel recorded — ``onedrive{MxOuf}:`` for a mount started with backend
        flags. Strip the suffix before display; never before comparing.

        This is the *only* reliable enumeration: ``mount/listmounts`` reports
        ``[]`` for a CLI-started mount and is banned anyway (I7).
    """
    return list(paths.fuse_rclone_mounts())


def is_live(mountpoint: Path | str | os.PathLike[str]) -> MountHealth:
    """Invariant I6: liveness needs a ``/proc`` line **and** a root that answers.

    ``os.path.ismount()`` alone is not enough. After ``kill -9`` on an rclone
    mount the kernel keeps the mount entry, ``ismount()`` keeps saying ``True``,
    and every filesystem call returns ``ENOTCONN`` (errno 107) — a state that is
    fixed by ``fusermount3 -uz`` and by nothing else.

    Args:
        mountpoint: The path to probe.

    Returns:
        ``DOWN`` when no ``fuse.rclone`` line names this path, ``STALE`` when one
        does but the mountpoint cannot be read, and ``UP`` when both agree.

    ``stat()`` and not ``statvfs()``. rclone answers a ``statvfs()`` with the
    drive's usage, and asks OneDrive for it, with the caller waiting, once per
    ``--dir-cache-time``. That froze the client every hour for as long as the
    cloud took: 38 seconds once. The root's attributes are in rclone's memory, and
    a corpse fails both calls with the same errno (up to ``--attr-timeout`` later).

    Never waits longer than :data:`LIVE_TIMEOUT_S`. A mount that is there and says
    nothing is ``UP``: rclone is alive and busy, and calling it ``STALE`` would
    detach it with whatever it is uploading.
    """
    mounted = {str(mount) for _fs, mount in rclone_mounts()}
    if not mounted:
        return MountHealth.DOWN
    path = os.path.normpath(os.path.expanduser(str(mountpoint)))
    return bounded.ask(f"the mount at {path}", lambda: _look(path, mounted),
                       timeout_s=LIVE_TIMEOUT_S, default=MountHealth.UP)


def _touch(path: str) -> None:
    os.stat(path)


def _look(path: str, mounted: set[str]) -> MountHealth:
    """:func:`is_live`, for as long as it takes."""
    # /proc has canonical paths, so only another spelling needs resolving.
    target = path if path in mounted else os.path.realpath(path)
    if target not in mounted:
        return MountHealth.DOWN
    try:
        _touch(target)
    except OSError as exc:
        if exc.errno in _STALE_ERRNOS:
            return MountHealth.STALE
        if exc.errno == errno.ENOENT:
            return MountHealth.DOWN
        log.warning("stat(%s) failed with errno %s; treating the mount as stale",
                    target, exc.errno)
        return MountHealth.STALE
    return MountHealth.UP


def fusermount_unmount(mountpoint: Path | str | os.PathLike[str], *,
                       lazy: bool = True, timeout_s: float = 10.0,
                       binary: str = FUSERMOUNT3) -> bool:
    """Tear a mount down with the setuid FUSE helper.

    ``umount(8)`` needs root for a user FUSE mount; ``fusermount3`` exists for
    exactly this. Plain ``-u`` fails with ``EBUSY`` when any process holds a cwd
    or an fd inside the mount, so a desktop client wants ``-uz``, which detaches
    immediately and always succeeds — including on the ``ENOTCONN`` corpse a
    ``SIGKILL`` leaves behind.

    Args:
        mountpoint: The path to unmount.
        lazy: Use ``-uz`` (detach now, clean up when the last fd closes) rather
            than ``-u``.
        timeout_s: How long to wait for the helper.
        binary: Override the helper path.

    Returns:
        True if the helper exited 0, or if nothing was mounted there to begin
        with. False on a non-zero exit, a timeout or a missing helper — all of
        which are logged with the helper's stderr.
    """
    target = str(Path(os.path.expanduser(str(mountpoint))))
    argv = [binary, "-uz" if lazy else "-u", target]
    try:
        done = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout_s, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        log.error("%s failed: %s", " ".join(argv), exc)
        return False
    if done.returncode != 0:
        stderr = (done.stderr or "").strip()
        if "not found in /etc/mtab" in stderr or "not mounted" in stderr:
            return True
        log.error("%s exited %d: %s", " ".join(argv), done.returncode, stderr)
        return False
    log.info("unmounted %s with %s", target, argv[1])
    return True


def systemctl_status_text(unit: str, *, timeout_s: float = 2.0) -> str:
    """``systemctl --user show -p StatusText <unit>``, parsed.

    ``Type=notify`` makes rclone push a live status line that systemd exposes
    here, e.g. ``[23:29] vfs cache: objects 3 (was 3) in use 0, to upload 0,
    uploading 0, total size 2.525Mi``. It is a zero-cost health channel that
    still works when the rc port does not, which is exactly when it is needed.

    Args:
        unit: The unit name.
        timeout_s: How long to wait for systemctl.

    Returns:
        The status line, or ``""`` when the unit is unknown, has no status text,
        or systemctl is unavailable. Never raises.
    """
    argv = ["systemctl", "--user", "show", "-p", "StatusText", "--value", unit]
    try:
        done = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout_s, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("%s failed: %s", " ".join(argv), exc)
        return ""
    if done.returncode != 0:
        return ""
    text = (done.stdout or "").strip()
    # `--value` is honoured by systemd >= 230; fall back to splitting the pair.
    if text.startswith("StatusText="):
        text = text[len("StatusText="):].strip()
    return text


# ─────────────────────────────────────────────────────────────────────────────
# The controller
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(slots=True)
class _PendingRestart:
    """A restart that was accepted and has not happened yet."""

    account: AccountInfo
    reason: str
    #: Whether there was a mount when it was requested. If there is none by the
    #: time it is due, someone took it down and it stays down.
    was_mounted: bool
    deferrals: int = 0
    #: Still inside its ``settle_s`` delay, so a more urgent request replaces it.
    settling: bool = False


@dataclass(frozen=True, slots=True)
class _Probe:
    """What :meth:`MountController._probe` found."""

    health: MountHealth = MountHealth.DOWN
    uploads: int = -1
    serving: bool = False
    #: Why another rclone process makes this unsafe (I16), or ``""``.
    conflict: str = ""


class MountController(QObject):
    """Owns one ``onedriveui-mount@<account>.service`` per account.

    Signals:
        restart_refused: ``(account_id, invariant, detail)`` when a restart was
            refused, or was dropped after being accepted. ``invariant`` is
            ``""`` when the reason is not one of them.
    """

    restart_refused = Signal(str, str, str)

    def __init__(self, systemd: SystemdLike, *,
                 options: Callable[[AccountInfo], Mapping[str, Any]] | None = None,
                 excludes: Callable[[AccountInfo], Sequence[str]] | None = None,
                 rclone_path: str = RCLONE_DEFAULT,
                 user_agent: str = USER_AGENT,
                 schedule: Callable[[int, Callable[[], None]], None] | None = None,
                 parent: QObject | None = None) -> None:
        """
        Args:
            systemd: The injected service manager (:class:`SystemdLike`).
            options: Returns the ``accounts[].mount`` block for an account.
                Defaults to :data:`DEFAULT_MOUNT_OPTIONS`. Injected rather than
                imported so WP-02 does not depend on WP-01's ``config.py``.
            excludes: Returns the user's selective-sync filter rules for an
                account, as produced by ``SelectiveSync.as_mount_excludes()``.
                Injected for the same reason as `options`: WP-02 must not import
                WP-08. Defaults to none, which is the correct answer for the
                setup wizard's throwaway controller.
            rclone_path: ``advanced.rclone_path``.
            user_agent: ``advanced.user_agent``. The ``ISV|Company|App/Version``
                shape is load-bearing for Microsoft's throttle prioritisation.
            schedule: ``(delay_ms, callback)`` scheduler for the restart ladder.
                Defaults to ``QTimer.singleShot``; tests pass one that runs the
                callback inline, and the checks before a restart then run inline
                too instead of on the ``IOPool``.
            parent: Owner, for Qt lifetime.
        """
        super().__init__(parent)
        self._systemd = systemd
        self._options = options or (lambda _account: DEFAULT_MOUNT_OPTIONS)
        self._excludes: Callable[[AccountInfo], Sequence[str]] = (
            excludes or (lambda _account: ()))
        self._rclone_path = rclone_path
        self._user_agent = user_agent
        self._inline_checks = schedule is not None
        self._schedule = schedule or (lambda ms, fn: QTimer.singleShot(ms, fn))
        self._endpoints: dict[str, RcEndpoint] = {}
        self._health: dict[str, MountHealth] = {}
        self._restarts: dict[str, list[float]] = {}
        self._pending: dict[str, _PendingRestart] = {}

    def set_excludes_provider(
            self, provider: Callable[[AccountInfo], Sequence[str]]) -> None:
        """Point this controller at the account's selective-sync rules.

        `build_engine()` has to construct the mount controller before the
        selection service, because the selection service's evictor is built from
        the pinner, which needs the mount's endpoint. So the provider is
        attached afterwards rather than passed in.
        """
        self._excludes = provider

    # ── naming ──────────────────────────────────────────────────────────────

    @staticmethod
    def unit_name(account: AccountInfo) -> str:
        """The unit for ``account``, e.g. ``"onedriveui-mount@onedrive.service"``.

        A concrete instance file, not the shared template: every account has its
        own mountpoint, cache directory and rc port, so nothing useful could be
        parameterised by ``%i`` alone. systemd prefers a concrete
        ``foo@bar.service`` file over the ``foo@.service`` template, so writing
        one is both legal and simpler.
        """
        return UNIT_MOUNT_TMPL.format(account.id)

    @staticmethod
    def mountpoint(account: AccountInfo) -> Path:
        """The account's mountpoint — which *is* its sync root, by construction."""
        return paths.mount_point(account.sync_root)

    def options_for(self, account: AccountInfo) -> dict[str, Any]:
        """The account's ``mount`` block, with every default filled in.

        Args:
            account: The account.

        Returns:
            A complete option mapping: the injected provider's values layered
            over :data:`DEFAULT_MOUNT_OPTIONS`, so a partial config can never
            produce a half-built argv.
        """
        merged = dict(DEFAULT_MOUNT_OPTIONS)
        merged.update(self._options(account) or {})
        return merged

    # ── argv ────────────────────────────────────────────────────────────────

    def build_argv(self, account: AccountInfo, port: int,
                   creds: tuple[str, str],
                   excludes: Sequence[str] | None = None) -> list[str]:
        """The mount command line of ARCHITECTURE §5.3.

        Every omission is as deliberate as every inclusion:

        * **No ``--daemon``.** It is broken with ``--rc --rc-addr`` in v1.75.0:
          the parent binds the port before forking and the child dies with
          ``bind: address already in use``. systemd owns the process instead.
        * **``--allow-other`` only when it can work.** The mount fails outright
          unless root has put ``user_allow_other`` in ``/etc/fuse.conf``, so the
          setting is ignored on a machine without it.
        * **No ``--vfs-read-chunk-streams``.** Parallel streams cause Graph 429s.
        * **No ``--onedrive-*``.** ``chunk_size``, ``delta``, ``link_scope``,
          ``link_type``, ``hash_type`` and ``metadata_permissions`` all live in
          ``rclone.conf`` (invariant I1).

        Args:
            account: The account. ``account.fs`` supplies ``<remote>:`` and
                ``account.sync_root`` the mountpoint.
            port: The loopback rc port for *this mount's* own rc server — the
                one that serves ``vfs/*``, ``core/stats`` and
                ``core/transferred``. Distinct from the control plane's port.
            creds: ``(user, password)`` for that rc server.

        Returns:
            The full argv, rclone binary first. Checked against I1 and I12
            before it is returned, ``extra_args`` included.

        Raises:
            SafetyRefusal: invariant ``"I1"`` — a backend option or a connection
                string reached the command line; or ``"I12"`` — ``--inplace``.
            ConfigError: ``poll_interval_s`` is not strictly below
                ``dir_cache_time_s``, which would make polling useless, or an
                extra argument has an unbalanced quote.
        """
        opt = self.options_for(account)
        user, password = creds
        mountpoint = self.mountpoint(account)

        poll_s = int(opt["poll_interval_s"])
        dir_cache_s = int(opt["dir_cache_time_s"])
        if poll_s >= dir_cache_s:
            raise ConfigError(
                f"poll_interval_s ({poll_s}) must be strictly below "
                f"dir_cache_time_s ({dir_cache_s}); otherwise the directory cache "
                f"outlives every poll and remote changes never appear")

        argv: list[str] = [
            self._rclone_path, "mount", account.fs, str(mountpoint),
            "--vfs-cache-mode", "full",
            "--cache-dir", str(Path(os.path.expanduser(str(opt["cache_dir"])))),
            "--vfs-cache-max-size", f"{int(opt['vfs_cache_max_size_gb'])}G",
            "--vfs-cache-max-age", f"{int(opt['vfs_cache_max_age_hours'])}h",
            "--vfs-cache-min-free-space", f"{int(opt['vfs_cache_min_free_space_gb'])}G",
            "--vfs-cache-poll-interval", _dur(opt["vfs_cache_poll_interval_s"]),
            "--vfs-write-back", f"{int(opt['write_back_s'])}s",
        ]
        if opt.get("fast_fingerprint", True):
            argv.append("--vfs-fast-fingerprint")
        argv += [
            "--dir-cache-time", _dur(dir_cache_s),
            "--poll-interval", f"{poll_s}s",
            "--attr-timeout", _dur_ms(opt["attr_timeout_ms"]),
            "--vfs-read-chunk-size", f"{int(opt['read_chunk_size_mb'])}M",
            "--vfs-read-chunk-size-limit", f"{int(opt['read_chunk_size_limit_mb'])}M",
            "--transfers", str(min(int(opt["transfers"]), MAX_TRANSFERS)),
            "--checkers", str(min(int(opt["checkers"]), MAX_CHECKERS)),
            "--tpslimit", _num(opt["tpslimit"]),
            "--tpslimit-burst", str(int(opt["tpslimit_burst"])),
            "--retries", str(int(opt["retries"])),
            "--low-level-retries", str(int(opt["low_level_retries"])),
            "--file-perms", str(opt["file_perms"]),
            "--dir-perms", str(opt["dir_perms"]),
            "--umask", str(opt["umask"]),
            "--devname", APP_DISPLAY_NAME,
        ]
        if opt.get("links"):
            argv.append("--links")
        if opt.get("allow_other"):
            if allow_other_permitted():
                argv.append("--allow-other")
            else:
                log.info("ignoring mount.allow_other: %s does not say "
                         "user_allow_other", FUSE_CONF)
        for directory in MOUNT_EXCLUDE_DIRS:
            argv += ["--exclude", f"/{directory}/**"]
        # The user's own unticked folders, from "Choose folders".
        #
        # Without this the setting did nothing at all: `as_mount_excludes()` had
        # no caller anywhere in the product, so unticking a folder evicted it
        # from the cache and marked it excluded in the database while the mount
        # went on showing it, polling it and re-downloading it the moment
        # anything walked the tree.
        #
        # `--filter`, not `--exclude`: `filters.exclude_rule()` returns a
        # filter-file rule (`- /Photos/`), and rclone reads the leading `- ` only
        # in `--filter`. Passing that string to `--exclude` would look right and
        # match a file literally named `- /Photos/`, which is to say nothing at
        # all. rclone appends `--include`, `--exclude` and `--filter` to one rule
        # list in command-line order; every rule here excludes, so the order
        # among them carries no meaning.
        rules = excludes if excludes is not None else self._excludes(account)
        for rule in rules:
            argv += ["--filter", str(rule)]
        argv += [
            "--rc",
            "--rc-addr", f"127.0.0.1:{int(port)}",
            "--rc-user", user,
            "--user-agent", self._user_agent,
            "--use-json-log", "--color", "NEVER", "--log-level", "INFO",
        ]
        # One entry can hold a flag and its value ("--bwlimit 1M"). They have to be
        # separate arguments here, because the unit quotes each one whole.
        for extra in opt.get("extra_args") or ():
            try:
                argv += shlex.split(str(extra))
            except ValueError as exc:
                raise ConfigError(f"extra argument {extra!r}: {exc}") from exc

        guards.assert_no_backend_flags(argv)
        guards.assert_no_inplace(argv)
        return argv

    def unit_text(self, account: AccountInfo, port: int,
                  creds: tuple[str, str]) -> str:
        """Render the mount unit (ARCHITECTURE §5.3).

        Args:
            account: The account.
            port: The mount's own rc port.
            creds: ``(user, password)`` for that rc server.

        Returns:
            The complete unit text.

            ``Type=notify`` is what makes the unit report ``active`` only once
            the mount is *usable*, so anything ordered after it can rely on the
            mount; ``Type=simple`` reports ``active`` immediately and every
            consumer then races. ``ExecStop=fusermount3 -uz`` guarantees the
            mount is detached even when rclone is already dead, ``KillMode=mixed``
            sends ``SIGTERM`` only to the main process so in-flight uploads get
            the full ``TimeoutStopSec=120`` to drain, and ``ExecStartPre`` clears
            an ``ENOTCONN`` corpse left by a previous crash.
        """
        argv = self.build_argv(account, port, creds)
        mountpoint = str(self.mountpoint(account))
        exec_start = " ".join(unit_quote(token) for token in argv)
        stop = f"{unit_quote(FUSERMOUNT3)} -uz {unit_quote(mountpoint)}"
        return (
            "[Unit]\n"
            f"Description=OneDriveUI mount for {unit_escape(account.id)}\n"
            "Documentation=https://rclone.org/commands/rclone_mount/\n"
            "PartOf=graphical-session.target\n"
            f"{ORDERING_DAEMON}"
            "\n"
            "[Service]\n"
            "Type=notify\n"
            f"{rc_pass_env_line(creds[1])}\n"
            f"ExecStartPre=-{stop}\n"
            f"ExecStart={exec_start}\n"
            f"ExecStop={stop}\n"
            "Restart=on-failure\n"
            "RestartSec=10\n"
            "TimeoutStopSec=120\n"
            "KillMode=mixed\n"
            "\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )

    # ── lifecycle ───────────────────────────────────────────────────────────

    def endpoint(self, account: AccountInfo) -> RcEndpoint | None:
        """The mount's own rc endpoint, or ``None`` when it has never been started.

        Args:
            account: The account.

        Returns:
            The endpoint serving ``vfs/*``, ``core/stats`` and
            ``core/transferred`` for this mount. Not the control plane's — that
            process has no VFS at all.
        """
        cached = self._endpoints.get(account.id)
        if cached is not None:
            return cached
        found = _endpoints.load_endpoints().get(
            _endpoints.endpoint_key("mount", account.id))
        if found is None:
            found = self._endpoint_from_unit(account)
        if found is not None:
            self._endpoints[account.id] = found
        return found

    def _endpoint_from_unit(self, account: AccountInfo) -> RcEndpoint | None:
        """Recover the mount's rc endpoint from its unit file.

        `endpoints.json` lives in the runtime directory, which is wiped at
        logout, and `ensure_mounted()` records an endpoint only for a mount it
        starts itself. A mount systemd brought up with the session — the
        normal case, since the unit is ``PartOf=graphical-session.target`` —
        was therefore healthy and unknown at once: nothing could reach its
        ``vfs/*``, so the cache index stayed empty, the emblems blank and the
        transfer view dark, with a "no mount rc endpoint" warning every start.

        The unit text is ours (`unit_text`), so its ``ExecStart`` is the
        ``build_argv()`` tokens joined by single spaces, each one through
        `unit_quote`. That leaves the rc flags and their values unquoted, so
        splitting on spaces finds them even though it breaks up a quoted path
        or filter rule. The password
        lives on an ``Environment=`` line (`rc_pass_from_unit`), with the old
        ``--rc-pass`` token still honoured for a unit written before that.

        Returns:
            The endpoint, also saved to `endpoints.json`, or ``None`` when
            there is no unit or it carries no rc flags.
        """
        try:
            from onedriveui.platform import systemd as _systemd_mod
            text = _systemd_mod.read_unit(self.unit_name(account))
        except Exception:  # noqa: BLE001 - a recovery path never raises
            log.debug("could not read the mount unit for %s", account.id,
                      exc_info=True)
            return None
        exec_start = next((line[len("ExecStart="):] for line in text.splitlines()
                           if line.startswith("ExecStart=")), "")
        tokens = [tok.replace("%%", "%") for tok in exec_start.split(" ")]
        flags: dict[str, str] = {}
        for i, tok in enumerate(tokens[:-1]):
            if tok in ("--rc-addr", "--rc-user"):
                flags[tok] = tokens[i + 1]
        password = rc_pass_from_unit(text)
        addr = flags.get("--rc-addr", "")
        host, _, port_text = addr.rpartition(":")
        if not port_text.isdigit() or "--rc-user" not in flags \
                or password is None:
            return None
        ep = RcEndpoint(kind="mount", host=host or "127.0.0.1",
                        port=int(port_text), user=flags["--rc-user"],
                        password=password,
                        mountpoint=str(self.mountpoint(account)),
                        account_id=account.id)
        try:
            _endpoints.save_endpoint(ep)
        except Exception:  # noqa: BLE001 - the in-memory copy still serves
            log.debug("could not save the recovered endpoint", exc_info=True)
        log.info("recovered the mount rc endpoint for %s from its unit: %s",
                 account.id, ep.base_url)
        return ep

    def health(self, account: AccountInfo) -> MountHealth:
        """Invariant I6 applied to this account's mountpoint.

        Args:
            account: The account.

        Returns:
            ``DOWN``, ``STALE`` or ``UP``. Emits ``BUS.mount_health`` on a change.
        """
        health = is_live(self.mountpoint(account))
        if self._health.get(account.id) != health:
            self._health[account.id] = health
            BUS.mount_health.emit(account.id, health)
        return health

    def status_text(self, account: AccountInfo) -> str:
        """rclone's ``sd_notify`` status line for this mount.

        Args:
            account: The account.

        Returns:
            e.g. ``"[23:29] vfs cache: objects 3 (was 3) in use 0, to upload 0,
            uploading 0, total size 2.525Mi"``, or ``""``. Read through the
            injected service manager when it offers ``status_text``, otherwise
            straight from ``systemctl --user show -p StatusText``.
        """
        unit = self.unit_name(account)
        getter = getattr(self._systemd, "status_text", None)
        if callable(getter):
            try:
                return str(getter(unit) or "")
            except Exception:                                  # noqa: BLE001
                log.debug("systemd.status_text(%s) failed; falling back", unit,
                          exc_info=True)
        return systemctl_status_text(unit)

    def ensure_mounted(self, account: AccountInfo) -> None:
        """Bring the mount up, clearing a stale one first.

        Idempotent: a live mount returns immediately without touching systemd.

        Args:
            account: The account to mount.

        Raises:
            SafetyRefusal: The argv would have carried a backend option (I1), or
                another rclone process already mounts this remote (I16), or
                this account's own mount is still uploading at a previous
                ``sync_root`` (I3).
            ConfigError: The mount options are internally inconsistent.
            MountLost: The mountpoint exists as a non-directory, so nothing can
                be mounted there.
        """
        # `mount.enabled` is a real setting and was read by nothing: an account
        # configured with no mount got one anyway on the next start-up, which
        # for a user who deliberately turned it off is the client undoing their
        # decision — and mounting a remote is not a small side effect.
        if not self.options_for(account).get("enabled", True):
            log.info("mount is disabled for %s; not mounting", account.id)
            self._pending.pop(account.id, None)
            return

        mountpoint = self.mountpoint(account)
        health = self.health(account)
        if health is MountHealth.UP:
            return
        # Before anything is touched: a refusal must leave no trace.
        guards.assert_remote_not_mounted_elsewhere(account)
        if guards.own_mount_elsewhere(account):
            # The restart below would stop a live VFS at the old mountpoint.
            uploads = self.uploads_in_progress(account)
            if uploads != 0:
                raise SafetyRefusal(
                    "I3",
                    f"the mount of {account.id} is still running at its previous "
                    f"folder and "
                    + (f"has {uploads} upload(s) in progress" if uploads > 0
                       else "its uploads could not be read"))
        if health is MountHealth.STALE:
            log.warning("%s is stale (ENOTCONN); clearing it with fusermount3 -uz",
                        mountpoint)
            fusermount_unmount(mountpoint, lazy=True)

        if mountpoint.exists() and not mountpoint.is_dir():
            raise MountLost(f"{mountpoint} exists and is not a directory")
        try:
            mountpoint.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise MountLost(f"cannot create the mountpoint {mountpoint}: {exc}") from exc

        port = _endpoints.pick_free_port(exclude=_endpoints.known_ports())
        user, password = _endpoints.generate_credentials()
        unit = self.unit_name(account)

        self._systemd.write_unit(unit, self.unit_text(account, port, (user, password)))
        self._systemd.daemon_reload()
        self._systemd.enable(unit)
        self._health[account.id] = MountHealth.STARTING
        BUS.mount_health.emit(account.id, MountHealth.STARTING)
        # `restart`, not `start`. The unit text just written carries a NEW rc
        # port and NEW credentials, and `start` on a unit systemd already counts
        # as active is a silent no-op: the previous rclone keeps running on the
        # previous port while the lines below record the new one and save it to
        # `endpoints.json`. Everything that then drives the mount — vfs/stats,
        # vfs/refresh, the pinner, the transfer poller — aims at a port nothing
        # is listening on, and the mount looks dead while it is working fine.
        #
        # Safe here because a healthy mount already returned above, and one still
        # running at a previous sync_root was checked for uploads: there is no
        # live VFS holding an upload for invariant I3 to protect.
        self._systemd.restart(unit)
        self._pending.pop(account.id, None)      # this restart was that one

        ep = RcEndpoint(kind="mount", host="127.0.0.1", port=port, user=user,
                        password=password, mountpoint=str(mountpoint),
                        account_id=account.id)
        self._endpoints[account.id] = ep
        _endpoints.save_endpoint(ep)
        log.info("started %s on %s for %s", unit, ep.base_url, mountpoint)

    def unmount(self, account: AccountInfo, *, lazy: bool = True,
                force: bool = False) -> None:
        """Stop the unit and detach the mount.

        ``mount/unmount`` is never used: it is banned by I7, it cannot see a
        CLI-started mount, and it would not destroy the VFS anyway.

        **Invariant I3.** ``fusermount3 -uz`` destroys the VFS, and a file still
        uploading exists in that cache and nowhere else. So this refuses while
        ``uploadsInProgress`` is anything but zero — including the ``-1`` that
        means ``vfs/stats`` could not be read at all, which is *not* evidence of
        safety. A ``STALE`` mount is exempt: an ``ENOTCONN`` corpse serves
        nobody and only detaching it can recover the account.

        Args:
            account: The account.
            lazy: Pass ``-uz`` to ``fusermount3``. The default; plain ``-u``
                fails with ``EBUSY`` whenever anything holds an fd inside.
            force: Skip the I3 upload check. For an explicit, informed user
                action only — the caller must have shown what is still
                uploading. Never pass it from an automatic code path.

        Raises:
            SafetyRefusal: invariant ``"I3"`` — an upload is in flight, or its
                count could not be read, and `force` was not given.
        """
        if not force and self.health(account) is not MountHealth.STALE:
            pending = self.uploads_in_progress(account)
            if pending != 0:
                raise SafetyRefusal(
                    "I3",
                    f"refusing to unmount {self.mountpoint(account)} for "
                    f"{account.id}: "
                    + (f"{pending} upload(s) still in progress"
                       if pending > 0 else
                       "vfs/stats could not be read, so it is unknown whether "
                       "an upload is in flight")
                    + " — a file mid-upload exists in the VFS cache and nowhere "
                    "else, and -uz would destroy it")
        # A restart still waiting would bring back what is being taken down.
        self._pending.pop(account.id, None)
        unit = self.unit_name(account)
        try:
            self._systemd.stop(unit)
        except Exception:                                      # noqa: BLE001
            log.warning("stopping %s failed; unmounting anyway", unit, exc_info=True)
        fusermount_unmount(self.mountpoint(account), lazy=lazy)
        self._endpoints.pop(account.id, None)
        _endpoints.forget_endpoint("mount", account.id)
        self._health[account.id] = MountHealth.DOWN
        BUS.mount_health.emit(account.id, MountHealth.DOWN)

    # ── the upload-aware restart ladder ─────────────────────────────────────

    def uploads_in_progress(self, account: AccountInfo) -> int:
        """``vfs/stats.diskCache.uploadsInProgress`` for this mount.

        Args:
            account: The account.

        Returns:
            The count, or ``-1`` when the VFS could not be asked — which is *not*
            the same as zero, and :meth:`restart` treats it as a reason to refuse.
        """
        ep = self.endpoint(account)
        if ep is None or not ep.port:
            return -1
        try:
            stats = call_blocking(ep, "vfs/stats", {}, timeout_s=2.0)
        except (RcError, OSError):
            return -1
        disk = stats.get("diskCache")
        if not isinstance(disk, Mapping):
            return -1
        try:
            return int(disk.get("uploadsInProgress", 0))
        except (TypeError, ValueError):
            return -1

    def restart(self, account: AccountInfo, reason: str, *,
                wait_for_uploads: bool = False, settle_s: int = 0) -> bool:
        """Restart the mount unit, on the ladder, never under an upload.

        **Invariant I3.** A file being uploaded exists in the VFS cache and
        nowhere else until the upload completes; restarting the mount under it
        risks exactly the loss that invariant forbids. So the upload count is
        read twice: here, and again right before the restart, because an upload
        can start during the ladder delay. An unreadable count is not zero. A
        second reading that is not clear postpones the restart and tries again.

        Two mounts have nothing to protect: a ``STALE`` one, whose uploads are
        already lost, and one that is ``DOWN`` with neither its unit nor its rc
        server running.

        There is at most one pending restart per account; asking again joins it.
        It is dropped if the mount is unmounted, unlinked or disabled meanwhile.

        Args:
            account: The account.
            reason: Why, for the log. Recorded verbatim.
            wait_for_uploads: Wait for uploads to finish instead of refusing.
                The count is then only read off the GUI thread.
            settle_s: Wait at least this long, so that a series of requests
                shares one restart. Such a restart also leaves the last one of
                the hour for recovering a broken mount, and waits instead. A
                request without it does not join the wait: it takes over.

        Returns:
            True when a restart is scheduled or waiting for uploads, False when
            it was refused; :attr:`restart_refused` then says why.

        The ladder is :data:`~onedriveui.constants.MOUNT_RESTART_LADDER_S`
        (10 s / 30 s / 2 m / 10 m), capped at
        :data:`~onedriveui.constants.MOUNT_RESTART_MAX_PER_HOUR` restarts per
        hour. Only a restart that is carried out counts.
        """
        if not self.options_for(account).get("enabled", True):
            log.info("mount is disabled for %s; not restarting (%s)",
                     account.id, reason)
            self._pending.pop(account.id, None)
            return False

        mounted = self.health(account) is not MountHealth.DOWN
        waiting = self._pending.get(account.id)
        if waiting is not None and (settle_s or not waiting.settling):
            log.info("a restart of the mount for %s is already pending; joining "
                     "it (%s)", account.id, reason)
            waiting.account = account
            waiting.was_mounted = waiting.was_mounted and mounted
            return True

        if wait_for_uploads:
            conflict, hold = self._conflict(account), ""
        else:
            probe = self._probe(account)
            conflict = probe.conflict
            hold = "" if conflict else self._upload_hold(account, probe)
        if conflict or hold:
            log.warning("refusing to restart the mount for %s (%s): %s",
                        account.id, reason, conflict or hold)
            self.restart_refused.emit(account.id, "I16" if conflict else "I3",
                                      conflict or hold)
            return False

        history = self._prune_restarts(account.id)
        if len(history) >= MOUNT_RESTART_MAX_PER_HOUR and not settle_s:
            log.error("refusing to restart the mount for %s (%s): already %d "
                      "restarts this hour", account.id, reason, len(history))
            self.restart_refused.emit(account.id, "",
                                      f"{len(history)} restarts in an hour")
            return False

        delay_s = MOUNT_RESTART_LADDER_S[
            min(len(history), len(MOUNT_RESTART_LADDER_S) - 1)]
        if settle_s:
            delay_s = max(delay_s, settle_s)
            spare = MOUNT_RESTART_MAX_PER_HOUR - 1
            if len(history) >= spare:
                frees_in = (history[-spare] + _SECONDS_PER_HOUR
                            - time.monotonic())
                delay_s = max(delay_s, int(frees_in) + 1)
        log.warning("restarting %s in %ds (%s); attempt %d this hour",
                    self.unit_name(account), delay_s, reason, len(history) + 1)
        pending = _PendingRestart(account, reason, mounted,
                                  settling=settle_s > 0)
        self._pending[account.id] = pending
        self._schedule(int(delay_s * 1000), lambda: self._recheck(pending))
        return True

    @staticmethod
    def _conflict(account: AccountInfo) -> str:
        """Why another rclone process forbids mounting (I16), or ``""``."""
        try:
            guards.assert_remote_not_mounted_elsewhere(account)
        except SafetyRefusal as refusal:
            return str(refusal)
        return ""

    def _probe(self, account: AccountInfo) -> _Probe:
        """Everything a restart has to know first. Blocking; touches no Qt."""
        conflict = self._conflict(account)
        if conflict:
            return _Probe(conflict=conflict)
        health = is_live(self.mountpoint(account))
        if health is MountHealth.STALE:
            return _Probe(health=health, uploads=0)
        uploads = self.uploads_in_progress(account)
        return _Probe(health=health, uploads=uploads,
                      serving=uploads >= 0 or self.is_serving(account))

    def _is_gone(self, account: AccountInfo, probe: _Probe) -> bool:
        """No mount, no rc server, no running unit: there is no VFS at all."""
        if probe.health is not MountHealth.DOWN or probe.serving:
            return False
        try:
            return not self._systemd.is_active(self.unit_name(account))
        except Exception:                                      # noqa: BLE001
            log.debug("could not read the unit state for %s", account.id,
                      exc_info=True)
            return False

    def _upload_hold(self, account: AccountInfo, probe: _Probe) -> str:
        """Why invariant I3 forbids a restart right now, or ``""``."""
        if probe.uploads > 0:
            return (f"uploadsInProgress={probe.uploads} — invariant I3 forbids "
                    f"disturbing an upload that exists nowhere else")
        if probe.uploads < 0 and not self._is_gone(account, probe):
            return ("vfs/stats could not be read, so an upload may be in "
                    "flight (invariant I3)")
        return ""

    def _is_current(self, pending: _PendingRestart) -> bool:
        """Is this restart still wanted? Unmounting removes it."""
        account = pending.account
        if self._pending.get(account.id) is not pending:
            return False
        if self.options_for(account).get("enabled", True):
            return True
        log.info("mount was disabled for %s; dropping its restart", account.id)
        del self._pending[account.id]
        return False

    def _recheck(self, pending: _PendingRestart) -> None:
        """The deferred half of :meth:`restart`: probe again, then decide."""
        if not self._is_current(pending):
            return
        pending.settling = False
        account = pending.account
        if self._inline_checks:
            self._settle(pending, self._probe(account))
            return
        # Recovering an endpoint logs and saves it, so do that on this thread;
        # the worker then finds it cached.
        self.endpoint(account)
        from onedriveui.platform import iopool

        iopool.instance().submit(
            self._probe, account, kind="rc",
            on_done=lambda probe: self._settle(pending, probe),
            on_error=lambda exc: self._defer(pending, f"the check failed: {exc}"))

    def _settle(self, pending: _PendingRestart, probe: _Probe) -> None:
        """Restart, postpone or drop, from what the probe found."""
        if not self._is_current(pending):
            return
        account = pending.account
        if probe.conflict:
            log.error("dropping the restart of the mount for %s (%s): %s",
                      account.id, pending.reason, probe.conflict)
            del self._pending[account.id]
            self.restart_refused.emit(account.id, "I16", probe.conflict)
            return
        if pending.was_mounted and self._is_gone(account, probe):
            log.info("the mount for %s was taken down while its restart waited; "
                     "leaving it down", account.id)
            del self._pending[account.id]
            try:
                # It may be systemd that is about to restart it, after a crash.
                self.rewrite_unit(account)
            except Exception:  # noqa: BLE001 - the next restart renders it
                log.warning("could not re-render the unit for %s", account.id,
                            exc_info=True)
            return
        hold = self._upload_hold(account, probe)
        if hold:
            self._defer(pending, hold)
            return
        del self._pending[account.id]
        self._prune_restarts(account.id).append(time.monotonic())
        self._do_restart(account)

    def _defer(self, pending: _PendingRestart, why: str) -> None:
        """Try a pending restart again later. Costs none of the hourly budget."""
        if not self._is_current(pending):
            return
        delay_s = _RECHECK_LADDER_S[
            min(pending.deferrals, len(_RECHECK_LADDER_S) - 1)]
        log.log(logging.DEBUG if pending.deferrals else logging.WARNING,
                "postponing the restart of the mount for %s (%s) by %ds: %s",
                pending.account.id, pending.reason, delay_s, why)
        pending.deferrals += 1
        self._schedule(int(delay_s * 1000), lambda: self._recheck(pending))

    def rewrite_unit(self, account: AccountInfo) -> bool:
        """Re-render this account's unit from the current mount options.

        **This is what makes a settings change reach rclone.** The argv lives
        only in the unit file, and the only place that file was ever written is
        `ensure_mounted()` — which returns immediately when the mount is already
        UP. So restarting a healthy mount re-executed the *old* command line,
        and every parameter on the rclone settings page was saved, displayed,
        and never applied.

        The port and credentials are deliberately reused rather than re-minted:
        anything already driving this mount — the transfer poller, the VFS
        probe, the pinner — is pointed at that address, and moving it would
        leave them all talking to a port nobody is listening on.

        Args:
            account: The account whose unit to re-render.

        Returns:
            True when the unit was rewritten. False when nothing is recorded
            for this account yet, in which case `ensure_mounted()` is the call
            that should be made instead.
        """
        endpoint = self.endpoint(account)
        if endpoint is None or not endpoint.port:
            return False
        unit = self.unit_name(account)
        self._systemd.write_unit(
            unit, self.unit_text(account, endpoint.port,
                                 (endpoint.user, endpoint.password)))
        self._systemd.daemon_reload()
        log.info("re-rendered %s from the current mount options", unit)
        return True

    def filters_outdated(self, account: AccountInfo) -> bool:
        """Whether the running mount has other ``--filter`` rules than it should.

        A mount outlives the client, so one that was waiting to be restarted
        when the client quit still has the old rules. The unit file cannot tell:
        it is rewritten before that restart.

        Blocking: asks the mount for its pid. False when that cannot be read.
        """
        endpoint = self.endpoint(account)
        if endpoint is None or not endpoint.port:
            return False
        try:
            pid = int(call_blocking(endpoint, "core/pid", {}).get("pid") or 0)
            raw = Path(f"/proc/{pid}/cmdline").read_bytes() if pid > 1 else b""
        except (RcError, DaemonUnavailable, OSError, TypeError, ValueError):
            return False
        args = [part.decode("utf-8", "surrogateescape")
                for part in raw.split(b"\0")]
        if "mount" not in args:
            return False
        wanted = self.build_argv(account, endpoint.port,
                                 (endpoint.user, endpoint.password))
        return sorted(_filters_in(args)) != sorted(_filters_in(wanted))

    def _do_restart(self, account: AccountInfo) -> None:
        """Restart the unit now. :meth:`_settle` has made the safety checks."""
        mountpoint = self.mountpoint(account)
        health = is_live(mountpoint)
        unit = self.unit_name(account)
        rendered = True
        try:
            # Pick up any settings changed since the unit was written. Without
            # this a restart is a no-op as far as configuration goes.
            rendered = self.rewrite_unit(account)
        except Exception:  # noqa: BLE001 - restart with the old argv beats not
            log.warning("could not re-render %s; restarting it as it is", unit,
                        exc_info=True)
        try:
            if not rendered and health is not MountHealth.UP:
                # Never provisioned, because the first attempt was refused.
                self.ensure_mounted(account)
                return
            if health is MountHealth.STALE:
                fusermount_unmount(mountpoint, lazy=True)
            elif health is MountHealth.DOWN:
                mountpoint.mkdir(parents=True, exist_ok=True)
            self._systemd.restart(unit)
        except Exception as exc:                               # noqa: BLE001
            log.error("restarting %s failed", unit, exc_info=True)
            self.restart_refused.emit(
                account.id, getattr(exc, "invariant", ""), str(exc))
            return
        self._health[account.id] = MountHealth.STARTING
        BUS.mount_health.emit(account.id, MountHealth.STARTING)

    def _prune_restarts(self, account_id: str) -> list[float]:
        now = time.monotonic()
        history = [t for t in self._restarts.get(account_id, [])
                   if now - t < _SECONDS_PER_HOUR]
        self._restarts[account_id] = history
        return history

    def restarts_this_hour(self, account: AccountInfo) -> int:
        """How many restarts of ``account`` were carried out in the last hour."""
        return len(self._prune_restarts(account.id))

    def is_serving(self, account: AccountInfo) -> bool:
        """Does this mount's own rc server answer ``rc/noop``?

        Args:
            account: The account.

        Returns:
            True when the mount's rc port is live. A ``UP`` health with a dead rc
            port means the mount works but ``vfs/*`` is unreachable — the state in
            which :meth:`restart` refuses, because it cannot prove no upload is
            in flight.
        """
        ep = self.endpoint(account)
        return ep is not None and is_alive(ep, timeout_s=1.0)
