"""Reading the VFS disk cache's local tree: paths, sidecars, badges, orphans.

The read-only half of :mod:`onedriveui.rc.vfs`, whose module docstring describes
the two mirrored trees and the measured facts behind these rules. **Nothing in
this module deletes, and nothing here talks to the daemon**: every function takes
the :class:`~onedriveui.models.DiskCacheInfo` that ``vfs.disk_cache_info()``
read from ``vfs/stats`` (invariant I4), or a path or sidecar found through it.
Eviction, and every rc call, stay in ``rc/vfs.py``, which re-exports the public
names below. The dependency is one way: ``vfs`` imports this module.

Everything that walks the tree is blocking and belongs on the ``IOPool``
(ARCHITECTURE §7.3). Nothing here touches Qt.
"""

from __future__ import annotations

import errno
import json
import os
import stat
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any, Final

from onedriveui.errors import SafetyRefusal
from onedriveui.models import CacheEntry, DiskCacheInfo, FileState

__all__ = [
    "CACHE_DATA_DIRNAME",
    "CACHE_META_DIRNAME",
    "bytes_local",
    "classify",
    "data_path",
    "entry_for",
    "local_extents",
    "meta_path",
    "meta_tree_for",
    "orphaned_cache_trees",
    "ranges_of",
    "read_sidecar",
    "scan",
]

#: The two tree names rclone uses under ``--cache-dir``. Declared so
#: :func:`orphaned_cache_trees` and :func:`meta_tree_for` can find the fs-name
#: directory inside an authoritative path — never to *build* one (invariant I4).
CACHE_DATA_DIRNAME: Final[str] = "vfs"
CACHE_META_DIRNAME: Final[str] = "vfsMeta"

#: How many sidecars :func:`scan` reads between ``progress`` callbacks. Small
#: enough that a UI progress bar moves, large enough that the callback is not
#: the dominant cost of the walk.
_PROGRESS_EVERY: Final[int] = 200

#: ``lseek(SEEK_DATA)`` past the last data region raises ``ENXIO`` — a normal end
#: condition, not a failure. ``EINVAL``/``ENOTSUP`` mean the filesystem has no
#: sparse support at all (FAT/exFAT), which is the sidecar fallback's trigger.
_SEEK_END_ERRNOS: Final[frozenset[int]] = frozenset({errno.ENXIO})
_SEEK_UNSUPPORTED_ERRNOS: Final[frozenset[int]] = frozenset(
    {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS})


# ─────────────────────────────────────────────────────────────────────────────
# Paths inside the cache — every one of them checked against traversal
# ─────────────────────────────────────────────────────────────────────────────

def _normalise_rel(rel_path: str) -> str:
    """A cache-relative path, forward slashes, no leading or trailing separator.

    The cache trees are served by an internal local backend created as
    ``:local,encoding='Slash,Dot',links=false:`` **[V]**, so only ``/`` and the
    names ``.``/``..`` are ever encoded: colons, question marks, asterisks and
    non-ASCII survive byte-for-byte and the mapping from a mount-relative path to
    a cache path is a plain join.
    """
    return str(rel_path).replace("\\", "/").strip("/")


def _resolve_in(root: str | os.PathLike[str], rel_path: str, *, what: str) -> Path:
    """Join ``rel_path`` under ``root``, refusing anything that escapes it.

    ``rel_path`` reaches :func:`evict` from a context menu, an IPC message or a
    database row, and this module unlinks what it is handed. The guarantee this
    function provides is absolute: **for any input whatsoever, either it raises
    or the path it returns is inside** ``root``. A ``..`` component and a
    symlinked parent are refused; a leading ``/`` is contained rather than
    refused, because ``vfs/queue`` legitimately reports VFS-root-anchored names.

    Args:
        root: ``DiskCacheInfo.path`` or ``.path_meta``.
        rel_path: The item's path relative to the VFS root.
        what: What the caller wanted it for, quoted into the refusal.

    Returns:
        The absolute path inside ``root``.

    Raises:
        SafetyRefusal: invariant ``"I5"`` — the path escapes the cache tree,
            lexically or through a symlink.
    """
    base = Path(os.path.abspath(os.path.expanduser(str(root))))
    raw = str(rel_path).replace("\\", "/")
    if raw.startswith("/"):
        #: A leading "/" is ambiguous: `vfs/queue` sometimes reports a
        #: VFS-root-anchored name, and a caller may equally have joined
        #: `info.path` itself. An absolute path already inside the tree is
        #: relativised; anything else is read the queue's way, by stripping the
        #: separator — which lands it inside the tree and therefore harmless,
        #: rather than pointing `unlink()` at /etc.
        absolute = Path(os.path.abspath(raw))
        rel = (_normalise_rel(str(absolute.relative_to(base)))
               if absolute != base and absolute.is_relative_to(base)
               else _normalise_rel(raw))
    else:
        rel = _normalise_rel(raw)
    candidate = Path(os.path.abspath(base / rel)) if rel else base
    # Compare the lexically normalised forms first: that catches `..` and an
    # absolute `rel_path` even when nothing on the path exists yet.
    if candidate != base and not candidate.is_relative_to(base):
        raise SafetyRefusal(
            "I5",
            f"{what}: {rel_path!r} resolves to {str(candidate)!r}, outside the "
            f"VFS cache tree {str(base)!r}; a cache path may never escape the "
            f"tree vfs/stats reported",
        )
    # Then the symlink-resolved form, so a symlinked directory inside the tree
    # cannot redirect an unlink out of it.
    real_base = Path(os.path.realpath(base))
    real = Path(os.path.realpath(candidate))
    if real != real_base and not real.is_relative_to(real_base):
        raise SafetyRefusal(
            "I5",
            f"{what}: {rel_path!r} resolves through a symlink to {str(real)!r}, "
            f"outside the VFS cache tree {str(real_base)!r}",
        )
    return candidate


def data_path(info: DiskCacheInfo, rel_path: str) -> Path:
    """The sparse **data** file for ``rel_path``.

    Args:
        info: From :func:`disk_cache_info` — never a hand-built value (I4).
        rel_path: The item's path relative to the VFS root.

    Returns:
        The absolute path, proved to be inside ``info.path``.

    Raises:
        SafetyRefusal: ``rel_path`` escapes the cache tree.
    """
    return _resolve_in(info.path, rel_path, what="cache data path")


def meta_path(info: DiskCacheInfo, rel_path: str) -> Path:
    """The JSON **sidecar** for ``rel_path``.

    Args:
        info: From :func:`disk_cache_info`.
        rel_path: The item's path relative to the VFS root.

    Returns:
        The absolute path, proved to be inside ``info.path_meta``.

    Raises:
        SafetyRefusal: ``rel_path`` escapes the cache tree.
    """
    return _resolve_in(info.path_meta, rel_path, what="cache meta path")


def read_sidecar(path: Path | str) -> dict[str, Any]:
    """Parse one ``vfsMeta`` sidecar.

    Args:
        path: The sidecar file.

    Returns:
        The parsed object, or ``{}`` when the file is absent, unreadable, or a
        torn write racing rclone's own rewrite. ``{}`` is the correct answer for
        all three: :func:`classify` reads it as ``ONLINE_ONLY``, which is what
        rclone itself does with a data file that has no metadata.
    """
    try:
        with open(path, "rb") as handle:
            parsed = json.load(handle)
    except (OSError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ─────────────────────────────────────────────────────────────────────────────
# classify — the Rs rules
# ─────────────────────────────────────────────────────────────────────────────

def ranges_of(meta: Mapping[str, Any]) -> list[tuple[int, int]]:
    """``Rs`` as ``[(pos, length)]``.

    Args:
        meta: A parsed sidecar. ``Rs`` may be absent, JSON ``null``, ``[]`` or a
            list of ``{"Pos": int, "Size": int}`` objects.

    Returns:
        The ranges, in the order rclone wrote them (already sorted, coalesced
        and non-overlapping). Malformed or non-positive entries are dropped
        rather than raising: a torn sidecar must degrade to "less is cached",
        never to an exception in a badge painter.
    """
    raw = meta.get("Rs")
    if not isinstance(raw, list):
        return []
    out: list[tuple[int, int]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        try:
            pos = int(item.get("Pos", 0) or 0)
            length = int(item.get("Size", 0) or 0)
        except (TypeError, ValueError):
            continue
        if length > 0 and pos >= 0:
            out.append((pos, length))
    return out


def bytes_local(meta: Mapping[str, Any]) -> int:
    """How many bytes of the object are physically present, per ``Rs``.

    Args:
        meta: A parsed sidecar.

    Returns:
        ``sum(r.Size for r in Rs)``, clamped to ``Size`` so a stale sidecar can
        never report more than 100 % to a progress bar.
    """
    total = sum(length for _pos, length in ranges_of(meta))
    size = int(meta.get("Size", 0) or 0)
    return min(total, size) if size > 0 else total


def classify(meta: Mapping[str, Any], *, pinned: bool = False) -> FileState:
    """The Files On-Demand state of one cache item.

    The rules, in the order they are applied:

    ===================================== =====================================
    ``Dirty: true``                       :attr:`~FileState.DIRTY` — a local
                                          change that exists nowhere else (I3)
    no sidecar / ``Rs`` null / ``Rs`` []  :attr:`~FileState.ONLINE_ONLY`
    ``Rs == [{Pos: 0, Size: Size}]``      :attr:`~FileState.LOCAL`, or
                                          :attr:`~FileState.PINNED` when pinned
    anything else                         :attr:`~FileState.PARTIAL`
    ===================================== =====================================

    **``Rs`` wins over the physical file.** After an abnormal event the sparse
    image can hold bytes ``Rs`` does not list — measured: a restarted mount
    reported ``Rs: null`` for a file whose disk image held all 3 000 000 bytes,
    and ``bytesUsed`` excluded them **[V]**. rclone re-downloads regardless, so
    the badge must follow ``Rs``.

    A sidecar reporting ``Size: 0`` is ``LOCAL``: there is nothing to download,
    and calling an empty file "online-only" would leave a permanent cloud badge
    on it. In practice rclone writes **no sidecar at all** for a zero-byte object
    even after it has been read **[V]**, so this branch only fires for a
    truncated or hand-built one — and ``LOCAL`` is still the honest answer.

    Args:
        meta: The parsed sidecar, or ``{}`` when there is none.
        pinned: Whether the app's own pin table names this path. rclone has no
            pin concept — its evictor will reclaim any item that is not open —
            so "Always keep on this device" is ours to track and re-satisfy.

    Returns:
        The :class:`~onedriveui.models.FileState`. Never
        :attr:`~FileState.SYNCING`, :attr:`~FileState.ERROR` or
        :attr:`~FileState.EXCLUDED`: those come from ``vfs/queue``, the issues
        table and the filters file, none of which the sidecar knows about.
    """
    if not meta:
        return FileState.ONLINE_ONLY
    if meta.get("Dirty"):
        return FileState.DIRTY
    #: -1 means "the sidecar did not say", which is a torn write, not a size.
    raw_size = meta.get("Size")
    try:
        size = -1 if raw_size is None else int(raw_size)
    except (TypeError, ValueError):
        size = -1
    if size == 0:
        return FileState.PINNED if pinned else FileState.LOCAL
    ranges = ranges_of(meta)
    if not ranges:
        return FileState.ONLINE_ONLY
    if size > 0 and len(ranges) == 1 and ranges[0][0] == 0 and ranges[0][1] >= size:
        return FileState.PINNED if pinned else FileState.LOCAL
    #: An unreadable Size with real ranges: something is cached and we cannot
    #: prove it is everything, so the honest badge is "partly here".
    return FileState.PARTIAL


def entry_for(rel_path: str, meta: Mapping[str, Any], *,
              pinned: bool = False) -> CacheEntry:
    """One parsed sidecar as a :class:`~onedriveui.models.CacheEntry`.

    Args:
        rel_path: The item's path relative to the VFS root, forward slashes.
        meta: The parsed sidecar, or ``{}``.
        pinned: Whether the app's pin table names this path.

    Returns:
        The entry, with ``state`` already resolved by :func:`classify`.
        ``atime`` is rclone's own ``ATime`` field — the LRU key that
        ``--vfs-cache-max-age`` measures against — **not** the filesystem atime,
        which is ``relatime`` and unusable.
    """
    return CacheEntry(
        rel_path=_normalise_rel(rel_path),
        size=int(meta.get("Size", 0) or 0),
        bytes_local=bytes_local(meta),
        dirty=bool(meta.get("Dirty", False)),
        atime=meta.get("ATime") or None,
        mtime=meta.get("ModTime") or None,
        fingerprint=str(meta.get("Fingerprint", "") or ""),
        state=classify(meta, pinned=pinned),
    )


# ─────────────────────────────────────────────────────────────────────────────
# scan — the IOPool walk
# ─────────────────────────────────────────────────────────────────────────────

def scan(info: DiskCacheInfo, generation: int,
         progress: Callable[[int, int], None] | None = None,
         *,
         pinned: Iterable[str] | None = None,
         cancel: Callable[[], bool] | None = None) -> Iterator[CacheEntry]:
    """Walk ``pathMeta`` and yield one :class:`CacheEntry` per sidecar.

    The **meta** tree is walked, never the data tree: the sidecar is what rclone
    itself consults, so it is the source of truth for what will be served without
    a network round trip, and a data file with no sidecar is by definition
    uncached.

    A generator, so a caller can slice the walk across ``IOPool`` ticks and stay
    inside its time budget. Blocking: thousands of small JSON reads.
    **``IOPool`` only** (ARCHITECTURE §7.3) — and it must not write to SQLite
    itself; it emits rows for ``DbWriter``.

    Args:
        info: From :func:`disk_cache_info` (I4).
        generation: The scan generation from
            ``data.repo_files.next_cache_generation()``. Passed straight back to
            ``progress`` so a UI can discard callbacks from a superseded scan,
            and carried by the caller into ``upsert_cache_rows()`` so the walk
            and the prune agree on one number.
        progress: ``(entries_seen, generation)``, called every 200 entries and
            once at the end. Never called with a partial count after
            cancellation.
        pinned: Paths the app's pin table names, so the walk can emit
            :attr:`~FileState.PINNED` without a second pass.
        cancel: Polled once per directory and once per 200 entries; a truthy
            answer ends the walk cleanly, mid-tree, leaving every row it did not
            reach untouched in the database.

    Yields:
        One entry per readable sidecar. A sidecar that is absent, unreadable or
        torn is skipped: rclone rewrites them in place, so a concurrent scan
        will occasionally see one mid-write, and skipping is right — the item
        keeps its previous row rather than flapping to ``ONLINE_ONLY``.
    """
    root = Path(os.path.abspath(os.path.expanduser(str(info.path_meta))))
    pins = {_normalise_rel(p) for p in (pinned or ())}
    seen = 0
    if not root.is_dir():
        if progress is not None:
            progress(seen, int(generation))
        return
    for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
        if cancel is not None and cancel():
            return
        dirnames.sort()
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, str(root)).replace(os.sep, "/")
            meta = read_sidecar(full)
            if not meta:
                continue
            seen += 1
            yield entry_for(rel, meta, pinned=rel in pins)
            if seen % _PROGRESS_EVERY == 0:
                if progress is not None:
                    progress(seen, int(generation))
                if cancel is not None and cancel():
                    return
    if progress is not None:
        progress(seen, int(generation))


# ─────────────────────────────────────────────────────────────────────────────
# local_extents — the synchronous mirror of Rs
# ─────────────────────────────────────────────────────────────────────────────

def local_extents(data_path: Path | str,
                  *, sidecar: Path | str | None = None) -> list[tuple[int, int]]:
    """The byte ranges physically present in a sparse cache file.

    ``SEEK_DATA``/``SEEK_HOLE`` is the kernel's own answer and is updated
    **synchronously** as bytes land, whereas the sidecar is only rewritten when
    the item is released — a measured lag of ~10 s. Use this for "did my pin
    finish?"; use ``Rs`` (:func:`classify`) for badges.

    Measured byte-identical to ``Rs`` in every test. On a 50 000 000-byte object
    after three 4 KiB reads at offsets 0, 4 096 000 and 32 768 000, rclone's
    sidecar held::

        Rs = [{Pos:0,Size:65536},{Pos:4096000,Size:65536},{Pos:32768000,Size:65536}]

    and this function returned ``[(0, 65536), (4096000, 65536),
    (32768000, 65536)]`` **[V]**.

    Never judge cachedness from ``st_size``: the cache file is preallocated to
    the object's full remote size on first open, so ``ls -l`` shows 50 MB for a
    file holding 192 KiB.

    Args:
        data_path: The sparse data file, from :func:`data_path`.
        sidecar: The ``vfsMeta`` file to fall back to when the filesystem has no
            sparse support. Defaults to the mirrored location derived from
            ``data_path``; pass it explicitly (from :func:`meta_path`, which is
            I4-clean) whenever it is known.

    Returns:
        ``[(offset, length)]``, ascending and non-overlapping — the same shape
        and the same numbers as ``Rs``. ``[]`` when the file does not exist or
        holds no data at all.

    Raises:
        OSError: The file exists but could not be opened at all. ``EINVAL`` /
            ``ENOTSUP`` from ``lseek`` — FAT and exFAT have no sparse support —
            is **not** raised: it falls back to the sidecar's ``Rs``.
    """
    path = Path(os.path.expanduser(str(data_path)))
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return []
    except IsADirectoryError:
        return []
    try:
        status = os.fstat(fd)
        if not stat.S_ISREG(status.st_mode):
            #: A directory opens read-only on Linux; nothing about it is a
            #: cached extent, and asking the kernel would only reach the
            #: sparse-support fallback the long way round.
            return []
        size = status.st_size
        out: list[tuple[int, int]] = []
        pos = 0
        while pos < size:
            try:
                start = os.lseek(fd, pos, os.SEEK_DATA)
            except OSError as exc:
                if exc.errno in _SEEK_END_ERRNOS:
                    break                       # only holes remain — normal
                if exc.errno in _SEEK_UNSUPPORTED_ERRNOS:
                    return _extents_from_sidecar(path, sidecar)
                raise
            try:
                end = os.lseek(fd, start, os.SEEK_HOLE)
            except OSError as exc:
                if exc.errno in _SEEK_UNSUPPORTED_ERRNOS:
                    return _extents_from_sidecar(path, sidecar)
                end = size
            if end <= start:
                break
            out.append((start, end - start))
            pos = end
        return out
    finally:
        os.close(fd)


def _extents_from_sidecar(data: Path,
                          meta: Path | str | None) -> list[tuple[int, int]]:
    """The ``EINVAL`` fallback: read ``Rs`` instead of asking the kernel.

    FAT and exFAT implement neither sparse files nor ``SEEK_DATA``. The sidecar
    still carries the same ranges, only staler, so a filesystem that cannot
    answer synchronously degrades to the ~10 s-lagged answer rather than to no
    answer at all.
    """
    sidecar = Path(meta) if meta is not None else _mirror_meta_path(data)
    if sidecar is None:
        return []
    return ranges_of(read_sidecar(sidecar))


def _mirror_meta_path(data: Path) -> Path | None:
    """``…/vfs/<fs>/<rel>`` → ``…/vfsMeta/<fs>/<rel>``.

    Used **only** by the sparse-support fallback, where the alternative is no
    answer at all. It is not an I4 violation because it derives nothing about
    *which* cache tree is live: it rewrites one component of a path that
    ``vfs/stats`` already supplied.
    """
    parts = list(data.parts)
    for index in range(len(parts) - 1, -1, -1):
        if parts[index] == CACHE_DATA_DIRNAME:
            parts[index] = CACHE_META_DIRNAME
            return Path(*parts)
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Orphaned cache trees — the {HASH} footgun
# ─────────────────────────────────────────────────────────────────────────────

def _base_remote(fs_dirname: str) -> str:
    """``"onedrive{MxOuf}"`` → ``"onedrive"``.

    rclone appends ``{base64hash}`` to the remote name whenever a backend option
    is overridden on the command line, which is exactly what invariant I1
    forbids and exactly what produced the two parallel trees this machine
    carries.
    """
    return fs_dirname.split("{", 1)[0]


def _tree_root_and_fsname(path: str | os.PathLike[str],
                          tree_name: str) -> tuple[Path, str]:
    """Split an authoritative cache path into ``(<cache>/<tree>, "<fsname>")``.

    ``diskCache.path`` is ``<cache>/vfs/<fsname>`` for ``onedrive:`` but
    ``<cache>/vfs/<fsname>/<sub>/<path>`` for ``onedrive:Documents`` — so the
    fs-name directory is found by walking **up** to the child of ``vfs``, never
    by taking the parent. Getting this wrong would make every real folder of the
    live cache look like an orphaned sibling.

    Args:
        path: ``DiskCacheInfo.path`` or ``.path_meta``.
        tree_name: :data:`CACHE_DATA_DIRNAME` or :data:`CACHE_META_DIRNAME`.

    Returns:
        ``(tree_root, fsname)``, or ``(Path(), "")`` when the path is not under a
        directory of that name at all — in which case there is nothing to
        enumerate and no guess is made.
    """
    target = Path(os.path.abspath(os.path.expanduser(str(path))))
    for candidate in (target, *target.parents):
        parent = candidate.parent
        if parent.name == tree_name and parent != candidate:
            return parent, candidate.name
    return Path(), ""


def _tree_bytes(root: Path) -> int:
    """Total apparent size of every regular file under ``root``.

    Apparent size, not ``st_blocks``: this number is shown to the user as "you
    could reclaim N", and an orphaned tree's files are fully materialised
    leftovers whose apparent and physical sizes agree. Unreadable entries are
    skipped rather than raising — the figure is advisory.
    """
    total = 0
    for dirpath, _dirnames, filenames in os.walk(str(root), followlinks=False):
        for name in filenames:
            try:
                stat = os.stat(os.path.join(dirpath, name))
            except OSError:
                continue
            total += int(stat.st_size)
    return total


def meta_tree_for(info: DiskCacheInfo, data_tree: Path | str) -> Path:
    """The ``vfsMeta`` twin of a ``vfs`` tree returned by
    :func:`orphaned_cache_trees`.

    Reclaiming an orphan means deleting **both** trees; this pairs them without
    the caller re-deriving anything. The meta root itself comes from
    ``info.path_meta``, so the authoritative value still wins (I4).

    Args:
        info: From :func:`disk_cache_info`.
        data_tree: One of the paths :func:`orphaned_cache_trees` returned.

    Returns:
        The mirrored ``vfsMeta`` directory. It may not exist — an orphan can have
        lost one half already.
    """
    meta_root, _meta_fs = _tree_root_and_fsname(info.path_meta, CACHE_META_DIRNAME)
    if not str(meta_root):
        mirrored = _mirror_meta_path(Path(os.path.abspath(str(data_tree))))
        return mirrored if mirrored is not None else Path(data_tree)
    return meta_root / Path(data_tree).name


def orphaned_cache_trees(info: DiskCacheInfo, *,
                         same_remote_only: bool = True) -> list[tuple[Path, int]]:
    """Cache trees that belong to this remote but are no longer the live one.

    **The ``{HASH}`` footgun.** rclone hashes the set of command-line backend
    overrides into the fs canonical name, so adding, changing or removing a
    single ``--onedrive-*`` flag turns ``onedrive:`` into ``onedrive{MxOuf}:`` —
    a *different* cache directory. Every previously materialised file instantly
    becomes online-only and the old tree is stranded on disk forever. This is
    precisely what invariant I1 exists to prevent, and this function is how the
    damage already done is found: **this machine carries
    ``~/.cache/rclone/vfs/onedrive/`` beside ``vfs/onedrive{MxOuf}/`` right
    now** **[V]**.

    Args:
        info: From :func:`disk_cache_info` (I4). Its ``path`` identifies the
            live tree, which is never reported.
        same_remote_only: Report only trees whose name shares the live tree's
            base remote — ``onedrive`` and ``onedrive{MxOuf}`` are siblings,
            ``local`` is a different remote's cache and is not ours to offer for
            deletion. Turn it off only for a full "what is in ~/.cache/rclone"
            audit.

    Returns:
        ``[(path, bytes)]``, sorted by path, of **data** trees only — pair each
        with :func:`meta_tree_for` before reclaiming. Empty when the live path is
        not under a ``vfs`` directory, which is the safe answer: nothing is
        proposed for deletion on a guess.
    """
    vfs_root, live_name = _tree_root_and_fsname(info.path, CACHE_DATA_DIRNAME)
    if not live_name or not vfs_root.is_dir():
        return []
    live_base = _base_remote(live_name)
    out: list[tuple[Path, int]] = []
    try:
        children = sorted(vfs_root.iterdir())
    except OSError:                                          # pragma: no cover
        return []
    for child in children:
        if not child.is_dir() or child.name == live_name:
            continue
        if same_remote_only and _base_remote(child.name) != live_base:
            continue
        out.append((child, _tree_bytes(child)))
    return out
