"""The VFS disk cache: Files On-Demand's ground truth, and the one place that
deletes cached bytes.

``rclone mount --vfs-cache-mode full`` keeps two mirrored trees::

    <diskCache.path>/<rel_path>       the DATA — a SPARSE file, mode 0600,
                                      preallocated to the object's FULL remote
                                      size the moment it is first opened
    <diskCache.pathMeta>/<rel_path>   the SIDECAR — JSON, mode 0644:
                                      {ModTime, ATime, Size, Rs, Fingerprint, Dirty}

``Rs`` is the sorted, coalesced list of byte ranges physically present, and it is
the whole of Files On-Demand:

===================================== ==============================
``Rs`` is absent / ``null`` / ``[]``  online-only  ☁
``Rs == [{Pos: 0, Size: Size}]``      locally available  ✅
anything else                         partially cached  ◑
``Dirty: true``                       an un-uploaded local change  ↻
===================================== ==============================

Four measured facts shape every function here.

* **The cache location is never derivable.** rclone hashes command-line backend
  overrides into the fs name (``onedrive{MxOuf}:``), which changes the cache
  directory and orphans everything already materialised. ``vfs/stats`` reports
  the two absolute paths; nothing else may (invariant I4). This machine already
  carries two OneDrive trees, ``vfs/onedrive/`` (4 KB) and
  ``vfs/onedrive{MxOuf}/`` (172 MB) **[V]**.
* **There is no rc endpoint that evicts.** ``vfs/forget`` answers a reassuring
  ``{"forgotten": [...]}`` and provably leaves ``bytesUsed`` and every cache file
  untouched **[V]**; ``options/set {"vfs": ...}`` does not reach a live VFS
  **[V]**. Eviction is ``unlink()`` of both files, **meta first** (invariant I5),
  after which rclone logs ``detected external removal of cache file`` and
  re-downloads correctly on the next open **[V]**.
* **``Rs`` beats the physical file.** After an abnormal event a sparse image can
  hold bytes ``Rs`` does not list, and rclone re-downloads regardless. Badges
  come from ``Rs``; ``SEEK_DATA``/``SEEK_HOLE`` is the *synchronous* mirror of the
  same numbers (byte-identical in every measurement **[V]**) and is what a live
  progress bar reads, because the sidecar lags by ~10 s.
* **``vfs/refresh`` wants the STRING ``"true"``.** A JSON boolean is rejected —
  ``value must be string "recursive"=true`` **[V]**. It is the only parameter in
  the whole rc API that behaves this way.

The functions that only *read* the local tree live in :mod:`onedriveui.rc.vfs_cache`
and are re-exported here. Every rc call and every deletion stays in this module.

Everything in this module that walks the tree is blocking and belongs on the
``IOPool`` (ARCHITECTURE §7.3). Nothing here touches Qt.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from onedriveui.errors import RcError
from onedriveui.models import DiskCacheInfo, QueueItem, RcEndpoint
from onedriveui.rc import guards
from onedriveui.rc.client import call_blocking
from onedriveui.rc.vfs_cache import (
    CACHE_DATA_DIRNAME,
    CACHE_META_DIRNAME,
    _normalise_rel,
    bytes_local,
    classify,
    data_path,
    entry_for,
    local_extents,
    meta_path,
    meta_tree_for,
    orphaned_cache_trees,
    ranges_of,
    read_sidecar,
    scan,
)

__all__ = [
    "CACHE_DATA_DIRNAME",
    "CACHE_META_DIRNAME",
    "FORCE_UPLOAD_EXPIRY",
    "QUEUE_RACE_MESSAGE",
    "RECURSIVE_TRUE",
    "bytes_local",
    "classify",
    "data_path",
    "defer_uploads",
    "disk_cache_info",
    "parse_disk_cache",
    "entry_for",
    "evict",
    "evict_tree",
    "force_upload_now",
    "forget",
    "local_extents",
    "meta_path",
    "meta_tree_for",
    "orphaned_cache_trees",
    "queue",
    "ranges_of",
    "read_sidecar",
    "refresh",
    "scan",
    "set_poll_interval",
]

log = logging.getLogger(__name__)

#: ``vfs/refresh``'s ``recursive`` parameter must be the STRING ``"true"``; a
#: JSON boolean is rejected. Verified on rclone v1.75.0 **[V]**::
#:
#:     {"error": "value must be string \\"recursive\\"=true", ..., "status": 500}
#:
#: (rclone's own docs say HTTP 400; the running binary answers 500. Neither
#: matters — we never send the boolean.)
RECURSIVE_TRUE: Final[str] = "true"

#: ``vfs/queue-set-expiry``'s "upload this now" value. rclone's documentation
#: names this exact magnitude: *"set it to a large negative number (eg
#: -1000000000)"*.
FORCE_UPLOAD_EXPIRY: Final[float] = -1_000_000_000.0

#: The ``vfs/queue-set-expiry`` failure that is a **normal ~5 s race** against
#: ``--vfs-write-back``, not an error: the item finished uploading between our
#: ``vfs/queue`` read and our write **[V]**.
QUEUE_RACE_MESSAGE: Final[str] = "id not found in queue"


# ─────────────────────────────────────────────────────────────────────────────
# I4 — the cache location comes from the daemon, never from arithmetic
# ─────────────────────────────────────────────────────────────────────────────

def disk_cache_info(ep: RcEndpoint, *, timeout_s: float = 4.0) -> DiskCacheInfo:
    """Read ``vfs/stats`` and return the authoritative cache description.

    Invariant I4. The two paths inside ``diskCache`` are the **only** correct
    source of the cache location: they already account for the ``{HASH}`` suffix
    rclone appends when a backend option differs from ``rclone.conf``, for a
    remote sub-path (``onedrive:Documents`` caches under
    ``vfs/onedrive/Documents``) and for ``--cache-dir``. Hand-derivation misses
    all three and silently addresses the wrong tree.

    Args:
        ep: The mount's own rc endpoint — the one hosting the VFS, not the
            control plane.
        timeout_s: Socket timeout. Blocking; call from an ``IOPool`` thread.

    Returns:
        A :class:`~onedriveui.models.DiskCacheInfo` with both absolute paths and
        the aggregate counters the tray reads.

    Raises:
        SafetyRefusal: invariant ``"I4"`` — ``vfs/stats`` carried no
            ``diskCache`` block (the mount was started with
            ``--vfs-cache-mode off``, so there is no cache to address) or either
            path was empty.
        RcError: The daemon answered an error envelope.
        DaemonUnavailable: The daemon did not answer.
    """
    return parse_disk_cache(call_blocking(ep, "vfs/stats", {},
                                          timeout_s=timeout_s))


def parse_disk_cache(stats: Mapping[str, Any]) -> DiskCacheInfo:
    """Turn a ``vfs/stats`` body into a :class:`DiskCacheInfo`.

    Split out of :func:`disk_cache_info` so the same parse serves the blocking
    read and the asynchronous one. The tray needs these counters every couple of
    seconds — that is what tells it an upload is in flight — and ARCHITECTURE
    §7.6 bans synchronous HTTP on the GUI thread, so the polling path issues the
    request through :class:`~onedriveui.rc.client.RcClient` and lands here with
    the body already in hand. Keeping the parse pure means neither path can
    drift from the other, and this module stays free of Qt.

    Args:
        stats: The decoded ``vfs/stats`` response.

    Returns:
        The cache description, both absolute paths included.

    Raises:
        SafetyRefusal: invariant ``"I4"`` — see :func:`disk_cache_info`.
    """
    path, path_meta = guards.assert_cache_paths_from_stats(stats)
    disk: Mapping[str, Any] = stats.get("diskCache") or {}
    return DiskCacheInfo(
        path=path,
        path_meta=path_meta,
        bytes_used=int(disk.get("bytesUsed", 0) or 0),
        files=int(disk.get("files", 0) or 0),
        uploads_queued=int(disk.get("uploadsQueued", 0) or 0),
        uploads_in_progress=int(disk.get("uploadsInProgress", 0) or 0),
        errored_files=int(disk.get("erroredFiles", 0) or 0),
        out_of_space=bool(disk.get("outOfSpace", False)),
        hash_type=int(disk.get("hashType", 0) or 0),
    )


# ─────────────────────────────────────────────────────────────────────────────
# evict — THE function that can destroy user data
# ─────────────────────────────────────────────────────────────────────────────

def _unlink(path: Path) -> bool:
    """``unlink()`` one file, tolerating "already gone".

    Factored out so a test can record the exact ORDER of the two unlinks
    :func:`evict` performs, which is invariant I5 and is not observable any
    other way.

    Args:
        path: The file to remove.

    Returns:
        True if this call removed it, False if it was already absent.

    Raises:
        OSError: Anything other than ``ENOENT`` — a permission problem or a
            read-only cache directory is a real failure and must not be
            swallowed into a false "reclaimed" report.
    """
    try:
        os.unlink(str(path))
        return True
    except FileNotFoundError:
        return False


def _physical_bytes(path: Path) -> int:
    """Bytes actually occupied on disk by a sparse file.

    ``st_blocks * 512`` is the only honest measure: ``st_size`` is the object's
    full remote size, preallocated at first open, and reporting it would tell the
    user we freed 50 MB when we freed 192 KiB. Measured exactly equal to
    ``sum(Rs)`` on a real cache file **[V]**.
    """
    try:
        stat = os.stat(str(path))
    except OSError:
        return 0
    blocks = int(getattr(stat, "st_blocks", 0) or 0)
    return min(blocks * 512, int(stat.st_size)) if stat.st_size else blocks * 512


def evict(info: DiskCacheInfo, rel_path: str,
          queue_names: Iterable[str]) -> int:
    """Free the local copy of one file — "Free up space" for a single item.

    There is **no rc endpoint that does this**. ``vfs/forget`` returns
    ``{"forgotten": [...]}`` and provably frees nothing **[V]**, and
    ``options/set`` does not reach a live VFS **[V]**. The supported mechanism is
    to unlink both files; rclone then logs ``detected external removal of cache
    file``, recreates the sparse image on the next open and re-downloads
    correctly — verified, with a matching checksum afterwards **[V]**.

    Two safety properties, in this order:

    1. **Invariant I3** — :func:`~onedriveui.rc.guards.assert_evict_safe` first.
       A ``Dirty: true`` sidecar is an un-uploaded local change: those bytes
       exist on this disk and nowhere else on the planet. An item named in
       ``vfs/queue`` is seconds away from being uploaded. Either one is refused
       **before a single file is touched**.
    2. **Invariant I5** — the **meta** sidecar is unlinked *strictly before* the
       data file. A crash between the two then leaves a data file with no
       metadata, which rclone correctly treats as uncached; the reverse would
       leave metadata claiming ranges that no longer exist, and rclone would
       serve holes as zeros.

    Args:
        info: From :func:`disk_cache_info` (I4).
        rel_path: The item's path relative to the VFS root.
        queue_names: The ``name`` of every ``vfs/queue`` row, from
            :func:`queue`. Pass the live queue, not a cached one — this is the
            second half of I3.

    Returns:
        Bytes reclaimed, measured as ``st_blocks * 512`` **before** the unlink.
        ``0`` when nothing was cached.

    Raises:
        SafetyRefusal: invariant ``"I3"`` — the item is dirty or queued, and
            **no file was touched**; or ``"I5"`` — ``rel_path`` escapes the cache
            tree.
        OSError: The unlink failed for a reason other than "already gone".
    """
    rel = _normalise_rel(rel_path)
    meta_file = meta_path(info, rel)
    data_file = data_path(info, rel)

    # I3 FIRST. Nothing below this line may run for a dirty or queued item.
    guards.assert_evict_safe(read_sidecar(meta_file), queue_names, rel)

    freed = _physical_bytes(data_file)
    # I5: META, then DATA. The order is the whole point of this function.
    _unlink(meta_file)
    _unlink(data_file)
    log.info("evicted %r from the VFS cache, reclaiming %d bytes", rel, freed)
    return freed


def evict_tree(info: DiskCacheInfo, rel_prefix: str,
               queue_names: Iterable[str]) -> int:
    """Free the local copies of a whole folder — "Free up space" on a directory.

    Every item under ``rel_prefix`` is checked against invariant I3 **before any
    of them is unlinked**, so one dirty file inside the folder refuses the whole
    operation rather than deleting its siblings and then stopping half way. Then
    each item is evicted individually, in :func:`evict`'s meta-then-data order.

    **Both** trees are enumerated. A data file with no sidecar is the exact state
    a crash between the two unlinks leaves behind (I5): rclone reads it as
    uncached and will never serve it, but it still occupies the disk the user
    asked to reclaim, and only the data walk can find it.

    Args:
        info: From :func:`disk_cache_info` (I4).
        rel_prefix: The folder relative to the VFS root. ``""`` means the whole
            cache.
        queue_names: The ``name`` of every ``vfs/queue`` row.

    Returns:
        Total bytes reclaimed.

    Raises:
        SafetyRefusal: invariant ``"I3"`` — some item under the prefix is dirty
            or queued, and **nothing was touched**; or ``"I5"`` — the prefix
            escapes the cache tree.
        OSError: An unlink failed for a reason other than "already gone".
    """
    prefix = _normalise_rel(rel_prefix)
    names = list(queue_names)

    #: Both trees, because a data file with NO sidecar is exactly the state a
    #: crash between the two unlinks leaves (I5). rclone reads it as uncached,
    #: so it is never served — but it still occupies the disk the user asked us
    #: to reclaim, and only the data walk can see it.
    targets = sorted(set(_items_under(meta_path(info, prefix), meta_path(info, ""),
                                      prefix))
                     | set(_items_under(data_path(info, prefix), data_path(info, ""),
                                        prefix)))

    # Pass 1: prove every single item is safe. A refusal here has touched nothing.
    for rel in targets:
        guards.assert_evict_safe(read_sidecar(meta_path(info, rel)), names, rel)

    # Pass 2: unlink, still meta-then-data per item.
    freed = 0
    for rel in targets:
        freed += evict(info, rel, names)
    _prune_empty_dirs(meta_path(info, prefix), meta_path(info, ""))
    _prune_empty_dirs(data_path(info, prefix), data_path(info, ""))
    return freed


def _items_under(node: Path, root: Path, prefix: str) -> list[str]:
    """Every file at or under ``node``, as paths relative to ``root``.

    Args:
        node: The file or directory the prefix resolved to, in one of the two
            trees.
        root: That tree's root, so the returned paths are in the same vocabulary
            ``vfs/queue`` and the sidecar walk use.
        prefix: The already-normalised prefix, used when ``node`` is itself a
            file.

    Returns:
        Cache-relative paths, forward slashes. Empty when ``node`` does not
        exist — one tree may legitimately hold an item the other does not.
    """
    if node.is_file():
        return [prefix]
    if not node.is_dir():
        return []
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(str(node), followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            out.append(os.path.relpath(full, str(root)).replace(os.sep, "/"))
    return out


def _prune_empty_dirs(start: Path, stop: Path) -> None:
    """Remove now-empty directories at and above ``start``, never past ``stop``.

    The subtree is swept bottom-up first, so a nested ``Documents/sub/`` left
    empty by the eviction goes too, and then the walk continues upwards from the
    prefix. Cosmetic only — rclone recreates any of them on demand. Failures are
    ignored: a directory that is not empty, or that a concurrent mount just
    repopulated, is not an error.
    """
    try:
        base = Path(os.path.realpath(stop))
    except OSError:                                          # pragma: no cover
        return
    if start.is_dir():
        for dirpath, dirnames, _filenames in os.walk(str(start), topdown=False,
                                                     followlinks=False):
            del dirnames
            #: The tree root itself always survives: rclone owns it, and it
            #: would only have to recreate it on the next open.
            if Path(os.path.realpath(dirpath)) == base:
                continue
            try:
                os.rmdir(dirpath)
            except OSError:
                continue
    current = start if start.is_dir() else start.parent
    while True:
        try:
            real = Path(os.path.realpath(current))
        except OSError:                                      # pragma: no cover
            return
        if real == base or not real.is_relative_to(base):
            return
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


# ─────────────────────────────────────────────────────────────────────────────
# vfs/queue — the upload side
# ─────────────────────────────────────────────────────────────────────────────

def queue(ep: RcEndpoint, *, timeout_s: float = 4.0) -> list[QueueItem]:
    """The pending write-back queue.

    Every name here is untouchable by :func:`evict` (invariant I3): the item is
    a local change that has not reached the remote yet.

    Args:
        ep: The mount's rc endpoint.
        timeout_s: Socket timeout. Blocking; ``IOPool`` only.

    Returns:
        One :class:`~onedriveui.models.QueueItem` per row. ``expiry`` is seconds
        until the upload starts and **can be negative** once the deadline has
        passed. Empty when nothing is queued.

    Raises:
        RcError: The daemon answered an error envelope.
        DaemonUnavailable: The daemon did not answer.
    """
    body = call_blocking(ep, "vfs/queue", {}, timeout_s=timeout_s)
    rows = body.get("queue") or []
    out: list[QueueItem] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        out.append(QueueItem(
            name=str(row.get("name", "")),
            id=int(row.get("id", 0) or 0),
            size=int(row.get("size", 0) or 0),
            expiry=float(row.get("expiry", 0.0) or 0.0),
            tries=int(row.get("tries", 0) or 0),
            delay=float(row.get("delay", 0.0) or 0.0),
            uploading=bool(row.get("uploading", False)),
        ))
    return out


def _is_queue_race(exc: RcError) -> bool:
    """True for the ``id not found in queue`` answer, which is not a failure.

    The item finished uploading between our ``vfs/queue`` read and our write —
    a ~5 s window that ``--vfs-write-back 5s`` makes routine **[V]**.
    """
    return QUEUE_RACE_MESSAGE in str(getattr(exc, "message", "") or str(exc))


def force_upload_now(ep: RcEndpoint, item_id: int, *,
                     timeout_s: float = 4.0) -> None:
    """Push one queued upload to the front — the "Sync now" button.

    Args:
        ep: The mount's rc endpoint.
        item_id: The ``id`` from :func:`queue`. Ids are per-VFS and monotonic;
            they are **not** queue positions.
        timeout_s: Socket timeout.

    Raises:
        RcError: A real failure. ``id not found in queue`` is swallowed: it is a
            normal race against ``--vfs-write-back``, not an error. Setting the
            expiry of an item that has already *started* uploading also has no
            effect, by rclone's design.
        DaemonUnavailable: The daemon did not answer.
    """
    try:
        call_blocking(ep, "vfs/queue-set-expiry",
                      {"id": int(item_id), "expiry": FORCE_UPLOAD_EXPIRY},
                      timeout_s=timeout_s)
    except RcError as exc:
        if _is_queue_race(exc):
            log.debug("vfs/queue-set-expiry id=%s lost the write-back race", item_id)
            return
        raise


def retry_uploads(ep: RcEndpoint, rel_path: str = "") -> int:
    """Upload what is waiting now, instead of when rclone would try again.

    After a failure rclone waits longer each time, up to several minutes.

    Args:
        ep: The mount's rc endpoint.
        rel_path: The one file to upload. ``""`` is everything that waits.

    Returns:
        How many uploads were brought forward.

    Raises:
        RcError: A real failure.
        DaemonUnavailable: The daemon did not answer.
    """
    waiting = [item for item in queue(ep) if not item.uploading
               and rel_path in ("", item.name)]
    for item in waiting:
        force_upload_now(ep, item.id)
    return len(waiting)


def defer_uploads(ep: RcEndpoint, seconds: float, *, renew_below: float | None = None,
                  timeout_s: float = 4.0) -> int:
    """Hold every queued upload for ``seconds`` — **this is how pause works**.

    rclone has no pause. ``core/bwlimit`` throttles but still uploads, and
    stopping the mount would take the user's files offline. What actually stops
    data leaving the machine is pushing every queued item's expiry into the
    future; the write-back queue then simply does not fire, the files stay
    ``Dirty`` and materialised, and :func:`force_upload_now` (or letting the
    deadline arrive) resumes exactly where it left off.

    The expiry is set **absolutely**, not relatively, so calling this once a tick
    while paused keeps the deadline pinned at ``seconds`` from now instead of
    compounding into an unreachable future. Measured: an absolute
    ``{"id": n, "expiry": 3600}`` sets the countdown to 3600 s; adding
    ``"relative": true`` adds to whatever remained **[V]**.

    Args:
        ep: The mount's rc endpoint.
        seconds: How long to hold the queue, from now. Must be positive — a
            negative value is :func:`force_upload_now`'s job and passing one here
            would silently flush the queue the caller meant to freeze.
        renew_below: Leave alone what is held for at least this long already.
            Each item is a request, and a pause asks again every few seconds.
        timeout_s: Socket timeout per item.

    Returns:
        How many items were deferred. Items already ``uploading`` are skipped
        and not counted: rclone documents that setting the expiry of an item that
        has started has no effect, and reporting it as deferred would make the
        UI claim a pause that did not happen.

    Raises:
        ValueError: ``seconds`` is not positive.
        RcError: A real failure. Per-item ``id not found in queue`` races are
            skipped.
        DaemonUnavailable: The daemon did not answer.
    """
    if seconds <= 0:
        raise ValueError(
            f"defer_uploads(seconds={seconds!r}): a pause must be a positive "
            f"number of seconds; a negative expiry FLUSHES the queue "
            f"(see force_upload_now)")
    deferred = 0
    for item in queue(ep, timeout_s=timeout_s):
        if item.uploading or (renew_below is not None
                              and item.expiry >= renew_below):
            continue
        try:
            call_blocking(ep, "vfs/queue-set-expiry",
                          {"id": item.id, "expiry": float(seconds)},
                          timeout_s=timeout_s)
        except RcError as exc:
            if _is_queue_race(exc):
                continue
            raise
        deferred += 1
    if deferred:
        log.info("deferred %d queued upload(s) by %.0fs", deferred, seconds)
    return deferred


# ─────────────────────────────────────────────────────────────────────────────
# Directory cache: refresh, forget, poll interval
# ─────────────────────────────────────────────────────────────────────────────

def refresh(ep: RcEndpoint, dirs: Sequence[str] | None = None, *,
            recursive: bool = False, timeout_s: float = 30.0) -> dict[str, Any]:
    """Re-read directories into the VFS directory cache — eager, not lazy.

    ``recursive`` is sent as the **string** ``"true"``. A JSON boolean is
    rejected outright — ``value must be string "recursive"=true`` **[V]** — and
    this is the only parameter in the whole 101-command rc API that behaves that
    way.

    **Never call this recursively from a UI action on OneDrive.** OneDrive
    reports ``ListR: False``, so a recursive refresh is one Microsoft Graph
    request *per directory* — ~120 for this machine's account. Reserve it for the
    ``--vfs-refresh`` startup warm-up.

    Args:
        ep: The mount's rc endpoint.
        dirs: Directories relative to the VFS root. Empty or ``None`` refreshes
            the root. An empty-string entry is dropped: rclone answers
            ``file does not exist`` for an explicit ``""``, while omitting the
            key entirely is what means "the root" **[V]**.
        recursive: Walk the whole tree.
        timeout_s: Socket timeout. A recursive refresh is slow by construction;
            the default is generous for that reason.

    Returns:
        ``{"result": {"<dir>": "OK", ...}}`` — one entry per requested
        directory.

    Raises:
        RcError: The daemon answered an error envelope.
        DaemonUnavailable: The daemon did not answer.
    """
    params: dict[str, Any] = {}
    names = [str(d) for d in (dirs or []) if str(d).strip("/")]
    for index, name in enumerate(names):
        params["dir" if index == 0 else f"dir{index + 1}"] = name.strip("/")
    if recursive:
        params["recursive"] = RECURSIVE_TRUE
    return call_blocking(ep, "vfs/refresh", params, timeout_s=timeout_s)


def forget(ep: RcEndpoint, dirs: Sequence[str] | None = None,
           files: Sequence[str] | None = None, *,
           timeout_s: float = 4.0) -> list[str]:
    """Invalidate directory-cache entries — lazy, cheap, and **frees no disk**.

    ``vfs/forget`` drops entries from the in-memory *directory* cache so the next
    access re-``stat``s from the remote. It answers a reassuring
    ``{"forgotten": [...]}`` and leaves ``diskCache.bytesUsed`` and every cache
    file exactly as they were — measured, with the data files still on disk
    afterwards **[V]**. **Never** call it expecting to reclaim space; that is
    :func:`evict`.

    Args:
        ep: The mount's rc endpoint.
        dirs: Directories to forget. ``None``/empty with no ``files`` forgets
            everything.
        files: Individual files to forget.
        timeout_s: Socket timeout.

    Returns:
        The names rclone says it forgot.

    Raises:
        RcError: The daemon answered an error envelope.
        DaemonUnavailable: The daemon did not answer.
    """
    params: dict[str, Any] = {}
    for index, name in enumerate(str(d).strip("/") for d in (dirs or [])):
        params["dir" if index == 0 else f"dir{index + 1}"] = name
    for index, name in enumerate(str(f).strip("/") for f in (files or [])):
        params["file" if index == 0 else f"file{index + 1}"] = name
    body = call_blocking(ep, "vfs/forget", params, timeout_s=timeout_s)
    return [str(name) for name in (body.get("forgotten") or [])]


def set_poll_interval(ep: RcEndpoint, seconds: int, *,
                      timeout_s: float = 10.0) -> dict[str, Any]:
    """Change the live poller's interval — the one VFS option a running mount
    accepts.

    Every other VFS option needs a mount restart: ``options/set {"vfs": ...}``
    returns ``{}``, ``options/get`` reflects the change, and ``vfs/stats.opt``
    does not move **[V]**.

    Args:
        ep: The mount's rc endpoint.
        seconds: The new interval. ``0`` disables polling. It must stay strictly
            below ``--dir-cache-time`` or polling buys nothing.
        timeout_s: Socket timeout. rclone applies the change only when the
            current poll function picks it up.

    Returns:
        ``{"enabled": bool, "interval": {...}, "supported": bool}``.

    Raises:
        RcError: **HTTP 500 ``poll-interval is not supported by this remote``**
            on a backend without ``ChangeNotify`` — measured on the ``local``
            backend **[V]**. Gate on ``Capabilities.change_notify`` (OneDrive has
            it: ``ChangeNotify: true``, ``interval 1m0s`` **[V]**) rather than
            catching this.
        DaemonUnavailable: The daemon did not answer.
    """
    return call_blocking(ep, "vfs/poll-interval",
                         {"interval": f"{int(seconds)}s"}, timeout_s=timeout_s)
