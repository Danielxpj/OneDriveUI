"""The Activity Center's row model: live transfers first, then history.

Three sources feed the OneDrive activity feed and they overlap, so the merge
order and the dedupe rule are the whole design:

  * **Live** — ``core/stats.transferring[]``, re-read every tick. These rows are
    what the user is watching happen, so they sort **first**, above everything
    already finished.
  * **History** — the ``activity`` table. ``core/transferred`` holds only 100
    entries and is wiped by ``core/stats-reset``, which is why the rows are
    persisted at all.
  * **Dedupe** — by the schema's ``dedupe_key``, ``sha1(group|name|completed_at)``
    (`data/schema.sql`). A live row has no completion stamp, so its key is
    ``sha1(group|name|)`` — byte-identical to the key of the *persisted in-flight
    row for the same transfer*, which is exactly the duplicate that has to
    collapse. A completed row keeps a different key and survives, as it should.

There is a second dedupe rule that the key alone cannot express: ``group`` is
``job/<id>`` and is **renumbered when the daemon restarts**, so an in-flight row
persisted before a restart keeps a stale group and its key no longer matches the
live row that replaced it. Any persisted row still marked ``INFLIGHT`` whose
``rel_path`` is currently transferring is therefore suppressed as well.

Row payloads are built **lazily and cached**. `data()` runs for every visible row
on every scroll frame, and formatting a relative time means parsing an RFC3339
stamp — doing that eagerly for 5 000 rows would put ~40 ms into `set_history()`
for rows nobody scrolls to. The cache is dropped by :meth:`ActivityModel.refresh_times`,
which is also what re-ages "2 minutes ago" without rebuilding the model.

The model has two shapes. The plain one is a flat list. With ``sections=True`` it
is the Activity Center's feed:

  * quiet **headers** — in progress first, then one per calendar day;
  * **groups** — a run of finished rows with the same verb and folder, close in
    time, is one row that expands in place. A failure that still stands is never
    put in one;
  * a **query** — filter and name search, answered from the whole stored history
    through ``feed.page()``, with older pages read as the view asks for them.

Every change reaches the view as the smallest set of removes, moves, inserts and
``dataChanged`` that explains it, never as a reset: a reset drops the selection
and the scroll position, and this list changes several times a second. The one
deliberate exception is a new query, which is a different list.

Nothing here paints, and nothing here words anything: the verbs come from
`strings.VERB_LABEL` through `ActivityRow`, the in-flight second line from
`strings.FILE_STATE_LABEL`, and every number from `units`. The widget kit
deliberately cannot import `units` — this module is the seam where the two meet.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import itertools
import logging
import posixpath
import time
from dataclasses import dataclass, replace
from typing import Any, Iterable, Sequence

from PySide6.QtCore import (
    QAbstractListModel, QModelIndex, QObject, QPersistentModelIndex, Qt, QTimer,
    Signal, Slot,
)

from onedriveui import units
from onedriveui.bus import BUS
from onedriveui.constants import ACTIVITY_CAP_ROWS, ACTIVITY_UI_ROWS
from onedriveui.models import (
    ActivityEvent, ActivityFilter, ActivityQuery, ActivityState, ActivityVerb,
    FileState, RowKind, TransferInfo, parse_iso, search_key,
)
from onedriveui.strings import FILE_STATE_LABEL, ACTIVITY, VERB_LABEL, t
from onedriveui.ui import icons
from onedriveui.ui.widgets.lists import (
    EXPANDED_ROLE, KIND_ROLE, PATH_ROLE, ROW_ROLE, SUBTITLE_SEPARATOR, ActivityRow,
)

log = logging.getLogger(__name__)

__all__ = [
    "ROLE_ROW", "ROLE_PATH", "ROLE_KEY", "ROLE_LIVE", "ROLE_SOURCE",
    "ROLE_KIND", "ROLE_EXPANDED", "ROLE_COUNT", "ROLE_PROBLEM", "RowKind",
    "ICON_FOR_SUFFIX", "GLYPH_FILE", "GLYPH_FOLDER",
    "LIVE_FILE_STATE", "LIVE_VERB",
    "dedupe_key", "key_for_event", "key_for_transfer", "icon_key_for",
    "row_for_event", "row_for_transfer", "ActivityModel",
]


# ═════════════════════════════════════════════════════════════════════════════
# Item roles. The ones the widget kit reads are its own numbers, re-exported rather
# than re-declared: two tables of role integers would be free to disagree.
# ═════════════════════════════════════════════════════════════════════════════

#: The `ActivityRow` payload the delegate paints.
ROLE_ROW: int = ROW_ROLE
#: The account-relative POSIX path of the row's item.
ROLE_PATH: int = PATH_ROLE
#: The row's dedupe key.
ROLE_KEY: int = int(Qt.ItemDataRole.UserRole) + 3
#: True while the row is a live `transferring[]` entry rather than history.
ROLE_LIVE: int = int(Qt.ItemDataRole.UserRole) + 4
#: The `TransferInfo` or `ActivityEvent` the row was built from.
ROLE_SOURCE: int = int(Qt.ItemDataRole.UserRole) + 5
#: The row's `RowKind`.
ROLE_KIND: int = KIND_ROLE
#: True while a group shows its members.
ROLE_EXPANDED: int = EXPANDED_ROLE
#: How many events a group stands for; 0 for every other row.
ROLE_COUNT: int = int(Qt.ItemDataRole.UserRole) + 8
#: True for a failure nothing has fixed yet.
ROLE_PROBLEM: int = int(Qt.ItemDataRole.UserRole) + 9


# ═════════════════════════════════════════════════════════════════════════════
# Leading glyphs. Every value is a key of the frozen `icons.GLYPHS` registry.
# ═════════════════════════════════════════════════════════════════════════════

GLYPH_FILE: str = "file"
GLYPH_FOLDER: str = "folder"

#: Lower-cased file extension -> a key of `icons.GLYPHS`. OneDrive's feed shows a
#: per-type icon, and a document, a photo and an archive reading identically is
#: the fastest way for a 56 px row to look generic.
ICON_FOR_SUFFIX: dict[str, str] = {
    ".pdf": "file_pdf",
    ".txt": "file_text", ".md": "file_text", ".rtf": "file_text",
    ".doc": "file_text", ".docx": "file_text", ".odt": "file_text",
    ".xls": "file_table", ".xlsx": "file_table", ".csv": "file_table",
    ".ods": "file_table", ".tsv": "file_table",
    ".ppt": "file_slides", ".pptx": "file_slides", ".odp": "file_slides",
    ".py": "file_code", ".js": "file_code", ".ts": "file_code",
    ".json": "file_code", ".html": "file_code", ".css": "file_code",
    ".c": "file_code", ".h": "file_code", ".cpp": "file_code",
    ".rs": "file_code", ".go": "file_code", ".sh": "file_code",
    ".xml": "file_code", ".yaml": "file_code", ".yml": "file_code",
    ".toml": "file_code", ".ini": "file_code", ".sql": "file_code",
    ".zip": "file_zip", ".tar": "file_zip", ".gz": "file_zip",
    ".xz": "file_zip", ".bz2": "file_zip", ".zst": "file_zip",
    ".7z": "file_zip", ".rar": "file_zip",
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".gif": "image",
    ".webp": "image", ".bmp": "image", ".svg": "image", ".heic": "image",
    ".tif": "image", ".tiff": "image", ".avif": "image",
    ".mp4": "video", ".mkv": "video", ".mov": "video", ".avi": "video",
    ".webm": "video", ".m4v": "video", ".wmv": "video",
    ".mp3": "music", ".flac": "music", ".ogg": "music", ".wav": "music",
    ".m4a": "music", ".opus": "music", ".aac": "music",
    ".one": "notebook", ".onetoc2": "notebook",
}

#: An upload in flight and a download in flight are different per-file states,
#: and it is that state that picks both the trailing glyph and the second line's
#: label in `strings.FILE_STATE_LABEL`.
LIVE_FILE_STATE: dict[bool, FileState] = {
    True: FileState.DIRTY,       # is_upload
    False: FileState.PARTIAL,
}

#: The verb a live transfer records. `strings.VERB_LABEL` has only completed
#: wordings, so a live row's second line comes from `FILE_STATE_LABEL` instead —
#: the verb here is what the row becomes once it lands.
LIVE_VERB: dict[bool, ActivityVerb] = {
    True: ActivityVerb.UPLOADED,
    False: ActivityVerb.DOWNLOADED,
}

for _key in (GLYPH_FILE, GLYPH_FOLDER, *ICON_FOR_SUFFIX.values()):
    icons.glyph_stem(_key)                  # raises KeyError on an unknown key
del _key

_missing = [state.name for state in LIVE_FILE_STATE.values()
            if str(state) not in FILE_STATE_LABEL]
if _missing:                                            # pragma: no cover
    raise ValueError(f"activity_model: FILE_STATE_LABEL is missing {_missing}")
_bad = [key for key in ICON_FOR_SUFFIX if not key.startswith(".")]
if _bad:                                                # pragma: no cover
    raise ValueError(f"activity_model: ICON_FOR_SUFFIX keys must be suffixes: {_bad}")
del _missing, _bad


# ═════════════════════════════════════════════════════════════════════════════
# Identity
# ═════════════════════════════════════════════════════════════════════════════

def dedupe_key(group: str, name: str, completed_at: str = "") -> str:
    """The `activity.dedupe_key` of `data/schema.sql`, verbatim.

    Args:
        group: The rclone job group, e.g. ``"job/7"``. Empty for a row that
            never belonged to a job.
        name: The transfer's name — the account-relative POSIX path.
        completed_at: The RFC3339 completion stamp, or ``""`` while in flight.

    Returns:
        ``sha1(group|name|completed_at)`` as lower-case hex.
    """
    raw = f"{group}|{name}|{completed_at}".encode("utf-8")
    return hashlib.sha1(raw, usedforsecurity=False).hexdigest()


def key_for_event(event: ActivityEvent) -> str:
    """The dedupe key of a persisted row.

    The stored key wins when there is one — it is what the unique index in
    `data/schema.sql` enforces — and is otherwise derived from the same three
    fields so a row written before the key column was populated still collapses
    against its live counterpart.
    """
    if event.dedupe_key:
        return event.dedupe_key
    return dedupe_key(event.job_group, event.rel_path or event.name,
                      event.completed_at or "")


def key_for_transfer(transfer: TransferInfo) -> str:
    """The dedupe key of a live ``transferring[]`` row.

    No completion stamp, because it has not completed — which is precisely what
    makes it equal to the key of the persisted in-flight row for the same
    transfer.
    """
    return dedupe_key(transfer.group, transfer.name, "")


def icon_key_for(rel_path: str, *, is_dir: bool = False) -> str:
    """The leading glyph key for a path, from the frozen icon registry."""
    if is_dir:
        return GLYPH_FOLDER
    suffix = posixpath.splitext(rel_path)[1].lower()
    return ICON_FOR_SUFFIX.get(suffix, GLYPH_FILE)


def _basename(rel_path: str) -> str:
    """The display name of a path. Never empty for a non-empty path."""
    return rel_path.rsplit("/", 1)[-1] or rel_path


# ═════════════════════════════════════════════════════════════════════════════
# Row construction. Everything the widget kit refuses to format lands here.
# ═════════════════════════════════════════════════════════════════════════════

def row_for_transfer(transfer: TransferInfo) -> ActivityRow:
    """Build the row a live ``transferring[]`` entry paints.

    The second line joins three parts with the widget kit's own separator: the
    per-file state label from `strings.FILE_STATE_LABEL`, the rate from
    `units.human_rate` and the remaining time from `units.eta_text`.
    `strings.VERB_LABEL` is deliberately **not** used — every verb in it is past
    tense, and a transfer in flight has not happened yet. A part with nothing to
    say is dropped rather than drawn empty: rclone omits ``eta`` while a transfer
    starts and reports ``speed`` as 0 (or NaN) before the first block moves.

    Args:
        transfer: One parsed ``core/stats.transferring[]`` row.

    Returns:
        An in-flight :class:`~onedriveui.ui.widgets.lists.ActivityRow` carrying a
        determinate progress fraction.
    """
    upload = transfer.is_upload
    file_state = LIVE_FILE_STATE[upload]
    rate = units.human_rate(transfer.speed) if transfer.speed > 0 else ""
    eta = units.eta_text(transfer.eta)
    parts = [text for text in (FILE_STATE_LABEL[str(file_state)], rate, eta) if text]
    if transfer.size > 0:
        progress = min(1.0, max(0.0, transfer.bytes / transfer.size))
    else:
        progress = min(1.0, max(0.0, transfer.percentage / 100.0))
    return ActivityRow(
        name=_basename(transfer.name),
        verb=LIVE_VERB[upload],
        state=ActivityState.INFLIGHT,
        file_state=file_state,
        icon_key=icon_key_for(transfer.name),
        time_text="",
        rate_text=rate,
        eta_text=eta,
        subtitle=SUBTITLE_SEPARATOR.join(parts),
        progress=progress,
    )


def row_for_event(event: ActivityEvent) -> ActivityRow:
    """Build the row a persisted `ActivityEvent` paints.

    The relative timestamp is the completion stamp when there is one and the
    start stamp otherwise, so an interrupted row still says when it began rather
    than showing a blank second line.

    Args:
        event: One row of the ``activity`` table.

    Returns:
        An :class:`~onedriveui.ui.widgets.lists.ActivityRow`. The error copy is
        resolved by `ActivityRow.from_event` from `strings.issue_title`; the raw
        rclone error is never drawn.
    """
    return ActivityRow.from_event(
        event,
        time_text=units.relative_time(event.completed_at or event.started_at),
        icon_key=icon_key_for(event.rel_path or event.name, is_dir=event.is_dir),
    )


# ═════════════════════════════════════════════════════════════════════════════
# The feed's rows
# ═════════════════════════════════════════════════════════════════════════════

#: Two events belong to one run when no more than this many seconds separate a
#: neighbouring pair, and a run is worth collapsing from this many events on.
GROUP_GAP_S: int = 10 * 60
GROUP_MIN: int = 3
#: How many rows one read should add. A page of 250 events can collapse into a
#: single group, so reading goes on until the list has really grown.
MIN_NEW_ROWS: int = 30
#: Bus updates are applied together this often. A drain delivers up to a hundred
#: finished transfers at once, right after the live row of each one vanished.
FLUSH_MS: int = 200
SEARCH_DEBOUNCE_MS: int = 250
#: The database writer commits every 100 ms, so an event heard on the bus this
#: recently may be missing from a page and has to be kept by hand.
UNWRITTEN_S: float = 2.0
#: Past this many separate edits, a reset is cheaper for the view than the edits.
MAX_EDITS: int = 200


class _Entry:
    """One history event with what ordering and grouping need, worked out once."""

    __slots__ = ("event", "key", "path", "folder", "at", "day", "text")

    def __init__(self, event: ActivityEvent) -> None:
        self.event = event
        self.key = key_for_event(event)
        self.path = event.rel_path or event.name
        self.folder = self.path.rpartition("/")[0]
        self.at = 0.0
        self.day: _dt.date | None = None
        self.text: str | None = None        # the search key, on first use

    def date(self) -> "_Entry":
        """Work out the instant and the local calendar day."""
        when = parse_iso(self.event.completed_at or self.event.started_at)
        if when is not None:
            if when.tzinfo is None:
                when = when.replace(tzinfo=_dt.UTC)
            self.at = when.timestamp()
            self.day = when.astimezone().date()
        return self


@dataclass(slots=True)
class _Row:
    """One row. Comparing two tells whether the view has to repaint it."""

    id: str
    kind: RowKind
    source: TransferInfo | _Entry | None = None
    label: str = ""                         # a header's title
    members: tuple[_Entry, ...] = ()        # a group's events, newest first
    expanded: bool = False


def _ranges(rows: list[int]) -> list[tuple[int, int]]:
    """Ascending row numbers as inclusive (first, last) runs."""
    out: list[tuple[int, int]] = []
    for row in rows:
        if out and out[-1][1] == row - 1:
            out[-1] = (out[-1][0], row)
        else:
            out.append((row, row))
    return out


def _join(*parts: str) -> str:
    return SUBTITLE_SEPARATOR.join(part for part in parts if part)


def _folder_name(folder: str) -> str:
    return _basename(folder) or ACTIVITY.ROOT_FOLDER


def _origin_text(event: ActivityEvent) -> str:
    """"Moved from Work to Archive", or "" when the origin is not known."""
    if not event.from_path:
        return ""
    if event.verb is ActivityVerb.RENAMED:
        return t(ACTIVITY.RENAMED_FROM, name=_basename(event.from_path))
    return t(ACTIVITY.MOVED_FROM_TO,
             source=_folder_name(event.from_path.rpartition("/")[0]),
             target=_folder_name(event.rel_path.rpartition("/")[0]))


def _size_text(size: int) -> str:
    return units.human_bytes(size) if size > 0 else ""


def _when(entry: _Entry) -> str:
    """The clock time. The header above the row already names the day."""
    return units.clock_time(entry.event.completed_at or entry.event.started_at)


# ═════════════════════════════════════════════════════════════════════════════
# ActivityModel
# ═════════════════════════════════════════════════════════════════════════════

class ActivityModel(QAbstractListModel):
    """The merged activity feed: live transfers, then deduped history.

    The model owns no widgets and no colours. Its only job is ordering, dedupe,
    grouping, paging and lazy row construction, which is what lets it be driven
    straight from `FakeServices` with no engine, no database and no rclone.

    Attributes:
        account_id: Rows for another account are ignored on the bus.
        cap: The hard ceiling, `constants.ACTIVITY_CAP_ROWS` by default —
            the same 5 000 the `trg_activity_cap` trigger enforces in SQLite.
    """

    #: The default number of history rows a caller asks the repository for.
    PAGE: int = ACTIVITY_UI_ROWS

    #: Around every change to the rows, for a view that keeps its top row in
    #: place: remember that row's `ROLE_KEY` on the first signal and scroll back
    #: to `index_of(key)` on the second. A progress tick emits neither.
    about_to_update = Signal()
    updated = Signal()
    #: How many files have a failure that still stands.
    problems_changed = Signal(int)

    def __init__(self,
                 parent: QObject | None = None,
                 *,
                 account_id: str = "",
                 cap: int = ACTIVITY_CAP_ROWS,
                 sections: bool = False,
                 feed: Any = None) -> None:
        """
        Args:
            account_id: Restricts bus updates to one account. Empty accepts all.
            cap: Maximum total rows, live plus history.
            sections: Headers, groups and batched bus updates, as described in
                the module docstring. Off gives the flat list.
            feed: Where stored history is read from: ``page(ActivityQuery)`` and
                ``problems()``, as `sync/activity.py`'s ``ActivityFeed`` has
                them. Only used with `sections`; call :meth:`reload` to read.
                Both are short indexed reads, made on the calling thread
                (ARCHITECTURE §7.2). Without a feed the filter and the search
                apply to the rows the model was given.
        """
        super().__init__(parent)
        self.account_id = str(account_id)
        self.cap = max(1, int(cap))
        self._sections = bool(sections)
        self._feed = feed if self._sections else None

        self._live: tuple[TransferInfo, ...] = ()
        self._live_keys: tuple[str, ...] = ()
        self._history: list[_Entry] = []            # newest first
        self._by_key: dict[str, _Entry] = {}
        self._problems: dict[str, str] = {}         # path -> its failure's key
        self._inflight: dict[str, str] = {}         # path -> its bus row's key

        self._rows: list[_Row] = []
        self._cache: list[ActivityRow | None] = []
        self._index: dict[str, int] | None = {}     # None: rebuild on demand
        self._live_shown = 0
        self._history_shown = 0

        self._group_ids: dict[str, str] = {}        # event key -> its group's id
        self._new_group = itertools.count(1)
        self._expanded: set[str] = set()
        self._tail_open = False
        self._today = _dt.date.today()

        self._query = ActivityQuery()
        self._search = ""                           # typed, maybe not applied yet
        self._cursor: int | None = None             # the oldest id read so far
        self._has_more = False
        self._row_goal = 0

        #: (signal, slot) pairs while attached.
        self._sources: list[tuple[Any, Any]] = []
        self._queue: list[ActivityEvent] = []
        self._queued_live: tuple[TransferInfo, ...] | None = None
        self._recent: list[tuple[float, ActivityEvent]] = []
        self._flush_timer = self._timer(FLUSH_MS, self.flush)
        self._search_timer = self._timer(SEARCH_DEBOUNCE_MS, self._apply_search)
        self._read_timer = self._timer(0, self._read_older)

    def _timer(self, ms: int, slot: Any) -> QTimer:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setInterval(ms)
        timer.timeout.connect(slot)
        return timer

    # ── Qt model surface ─────────────────────────────────────────────────
    def rowCount(self,
                 parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:
        """The number of rows. A list model has none under a valid parent."""
        if parent.isValid():
            return 0
        return len(self._rows)

    def flags(self, index: QModelIndex | QPersistentModelIndex) -> Qt.ItemFlag:
        """Rows are selectable and enabled; nothing here is editable. A header is
        neither, which is also what makes the arrow keys step over it."""
        if not index.isValid() or self.kind_at(index.row()) is RowKind.HEADER:
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def data(self,
             index: QModelIndex | QPersistentModelIndex,
             role: int = int(Qt.ItemDataRole.DisplayRole)) -> Any:
        """The value for one role.

        `ROLE_ROW` is the payload `ActivityDelegate` paints; `Qt.DisplayRole`
        falls back to the file name so a plain view still reads.
        """
        if not index.isValid():
            return None
        row = index.row()
        if not 0 <= row < len(self._rows):
            return None
        # First, because a layout asks every row for it to learn its height.
        if role == ROLE_KIND:
            return self._rows[row].kind
        if role == ROLE_ROW:
            return self.row_at(row)
        if role == int(Qt.ItemDataRole.DisplayRole):
            return self.row_at(row).name
        if role == int(Qt.ItemDataRole.ToolTipRole):
            return self._tooltip(row)
        if role == int(Qt.ItemDataRole.AccessibleTextRole):
            return self._accessible_text(row)
        if role == ROLE_KEY:
            return self._rows[row].id
        if role == ROLE_PATH:
            return self.path_at(row)
        if role == ROLE_LIVE:
            return self._rows[row].kind is RowKind.LIVE
        if role == ROLE_SOURCE:
            return self.source_at(row)
        if role == ROLE_EXPANDED:
            return self._rows[row].expanded
        if role == ROLE_COUNT:
            return len(self._rows[row].members)
        if role == ROLE_PROBLEM:
            return self._rows[row].kind is RowKind.PROBLEM
        return None

    def canFetchMore(self, parent: QModelIndex | QPersistentModelIndex) -> bool:
        """True while older history is stored that has not been read. A view asks
        this by itself when it is scrolled to its end."""
        return (not parent.isValid() and self._has_more
                and not self._read_timer.isActive())

    def fetchMore(self, parent: QModelIndex | QPersistentModelIndex) -> None:
        """Read the next older page."""
        if self.canFetchMore(parent):
            self._row_goal = len(self._rows) + MIN_NEW_ROWS
            self._read_older()

    # ── reads ────────────────────────────────────────────────────────────
    def has_older(self) -> bool:
        """True while stored history is still unread, so more rows will come."""
        return self._has_more

    def live_count(self) -> int:
        """How many rows are moving right now."""
        return self._live_shown

    def history_count(self) -> int:
        """How many finished events the rows stand for, groups included."""
        return self._history_shown

    def problem_count(self) -> int:
        """How many files have a failure that still stands, whatever the filter."""
        return len(self._problems)

    def keys(self) -> tuple[str, ...]:
        """Every row's key, in display order: an event's dedupe key, or an id of
        the model's own for a header or a group."""
        return tuple(row.id for row in self._rows)

    def index_of(self, key: str) -> int:
        """The row a key sits at, or ``-1``.

        The key of an event inside a closed group answers with the group's row,
        so a remembered selection survives being collapsed into one.
        """
        if self._index is None:
            self._index = {row.id: at for at, row in enumerate(self._rows)}
        row = self._index.get(key, -1)
        return row if row >= 0 else self._index.get(self._group_ids.get(key, ""), -1)

    def row_of_path(self, path: str) -> int:
        """The row showing the newest event of a file, its closed group's row
        included, or ``-1``."""
        key = next((entry.key for entry in self._history if entry.path == path), "")
        return self.index_of(key) if key else -1

    def kind_at(self, row: int) -> RowKind:
        """What a row is."""
        return self._rows[row].kind

    def members_at(self, row: int) -> tuple[ActivityEvent, ...]:
        """The events a group stands for, newest first. Empty for other rows."""
        return tuple(entry.event for entry in self._rows[row].members)

    def row_at(self, row: int) -> ActivityRow:
        """The payload for a row, built on first use and cached."""
        payload = self._cache[row]
        if payload is None:
            payload = self._cache[row] = self._payload(self._rows[row])
        return payload

    def source_at(self, row: int) -> TransferInfo | ActivityEvent | None:
        """The `TransferInfo` or `ActivityEvent` behind a row. None for a header
        and for a group, which have no single one."""
        source = self._rows[row].source
        return source.event if isinstance(source, _Entry) else source

    def path_at(self, row: int) -> str:
        """The account-relative POSIX path of a row's item.

        A group answers with its folder, or its file when it is one file many
        times. A header, and a group of files in the top folder, answer ``""``.
        """
        item = self._rows[row]
        if item.kind is RowKind.GROUP:
            first = item.members[0]
            return first.path if self._is_one_file(item) else first.folder
        if isinstance(item.source, TransferInfo):
            return item.source.name
        return item.source.path if item.source is not None else ""

    def event_at(self, row: int) -> ActivityEvent | None:
        """The event behind a row, or None for a live transfer, header or group."""
        source = self.source_at(row)
        return source if isinstance(source, ActivityEvent) else None

    def transfer_at(self, row: int) -> TransferInfo | None:
        """The live transfer behind a row, or None for a history one."""
        source = self.source_at(row)
        return source if isinstance(source, TransferInfo) else None

    def empty_text(self) -> tuple[str, str]:
        """(title, detail) saying why there are no rows; two empty strings while
        there are some."""
        if self._rows:
            return "", ""
        if self._query.search:
            title, detail = ACTIVITY.NO_MATCH
            return title, t(detail, text=self._query.search)
        return ACTIVITY.EMPTY[str(self._query.filter)]

    def _tooltip(self, row: int) -> str:
        """The full path over the composed second line — the name in a 216 px
        text column is middle-elided, so the tooltip is where the rest lives."""
        if self.kind_at(row) is RowKind.HEADER:
            return ""
        payload = self.row_at(row)
        path = self.path_at(row) or payload.name
        if not self._sections:
            return "\n".join(part for part in (path, payload.second_line()) if part)
        return "\n".join(part for part in (
            path, payload.error_text,
            _join(payload.second_line(), payload.trailing_text)) if part)

    def _accessible_text(self, row: int) -> str:
        """The whole row as one sentence for a screen reader."""
        item, payload = self._rows[row], self.row_at(row)
        if item.kind is RowKind.HEADER:
            return payload.name
        state = ""
        if item.kind is RowKind.GROUP:
            state = ACTIVITY.EXPANDED if item.expanded else ACTIVITY.COLLAPSED
        return ", ".join(part for part in (payload.name, payload.error_text,
                                           payload.second_line(),
                                           payload.trailing_text, state) if part)

    # ── the query ────────────────────────────────────────────────────────
    def query(self) -> ActivityQuery:
        """The filter and the search the rows answer. A changed one means the
        list was replaced, rather than brought up to date."""
        return self._query

    def filter(self) -> ActivityFilter:
        return self._query.filter

    def set_filter(self, kind: ActivityFilter) -> None:
        """Show only uploads, only downloads, only problems, or everything."""
        self._set_query(ActivityFilter(kind), self._search)

    def search(self) -> str:
        """The search as last typed, applied or not."""
        return self._search

    def set_search(self, text: str) -> None:
        """Search file and folder names. Debounced, so a text field's
        ``textChanged`` can be connected straight to this."""
        self._search = str(text)
        self._search_timer.start()

    def _apply_search(self) -> None:
        self._set_query(self._query.filter, self._search)

    def _set_query(self, kind: ActivityFilter, search: str) -> None:
        self._search_timer.stop()
        query = ActivityQuery(filter=kind, search=search.strip())
        if query == self._query:
            return
        self._query = query
        if self._feed is not None:
            self._read_first(replace_rows=True)
        self._rebuild(reset=True)

    def reload(self) -> None:
        """Read the newest stored rows again, keeping what is on screen."""
        self.flush()
        if self._feed is None:
            return
        self._read_first(replace_rows=False)
        self._rebuild()

    # ── groups ───────────────────────────────────────────────────────────
    def toggle(self, row: int) -> bool:
        """Open or close the group at `row`. False when it is not a group."""
        if not 0 <= row < len(self._rows):
            return False
        return self.set_expanded(row, not self._rows[row].expanded)

    def set_expanded(self, row: int, expanded: bool) -> bool:
        """Open or close the group at `row`. False when it is not a group."""
        if not 0 <= row < len(self._rows):
            return False
        item = self._rows[row]
        if item.kind is not RowKind.GROUP:
            return False
        if expanded:
            self._expanded.add(item.id)
        else:
            self._expanded.discard(item.id)
        self._rebuild()
        return True

    # ── writes ───────────────────────────────────────────────────────────
    def set_live(self, transfers: Sequence[TransferInfo] | Iterable[TransferInfo]) -> None:
        """Replace the live rows from one ``core/stats`` sample.

        A tick that reports the **same files** at new percentages is the common
        case at 2.5 Hz, and it takes the cheap path: only the live rows' payloads
        are dropped and one `dataChanged` covers them. The rows are worked out
        again only when the set of files changes, because that is also when the
        history dedupe has to be recomputed.
        """
        live = tuple(transfers)
        keys = tuple(key_for_transfer(transfer) for transfer in live)
        same = keys == self._live_keys
        self._live, self._live_keys = live, keys
        if not same:
            self._rebuild(reset=not self._sections)
            return
        touched = []
        for key, transfer in zip(keys, live):
            row = self.index_of(key)
            if row >= 0 and self._rows[row].kind is RowKind.LIVE:
                self._rows[row] = replace(self._rows[row], source=transfer)
                self._cache[row] = None
                touched.append(row)
        if touched:
            self.dataChanged.emit(self.index(min(touched), 0),
                                  self.index(max(touched), 0))

    def set_history(self,
                    events: Sequence[ActivityEvent] | Iterable[ActivityEvent]) -> None:
        """Replace the persisted rows. Newest first, as the repository returns
        them; the flat list does not re-sort, so a caller's order is preserved."""
        self._history, self._by_key = [], {}
        self._add_entries(events)
        self._set_problems(self._derived_problems())
        self._cursor, self._has_more = None, False
        self._rebuild(reset=not self._sections)

    def append_event(self, event: ActivityEvent) -> None:
        """Add one newly recorded row at the top of the history block.

        A duplicate — the same dedupe key as a row already held — updates that
        row in place instead of growing the feed, which is what makes replaying
        ``core/transferred`` after a daemon restart harmless.
        """
        self.append_events((event,))

    def update_event(self, event: ActivityEvent) -> None:
        """Advance one row in place, or append it when it is not held yet.

        A key already claimed by a **live** row is dropped: the live sample is
        newer than any persisted echo of the same transfer, and letting the
        stored row overwrite it would make the percentage go backwards.
        """
        self.append_events((event,))

    def append_events(self, events: Iterable[ActivityEvent]) -> None:
        """:meth:`append_event` for several, oldest first, as one change."""
        problems = dict(self._problems)
        taken = [event for event in events
                 if self._accepts(event) and self._take(event, problems)]
        if taken:
            if self._feed is not None:
                now = time.monotonic()
                self._recent = self._unwritten(now)
                self._recent += [(now, event) for event in taken]
            self._order()
            self._set_problems(problems)
            self._rebuild()

    def clear(self) -> None:
        """Drop every row, live and persisted."""
        self._live, self._live_keys = (), ()
        self._queue, self._queued_live = [], None
        self._recent.clear()
        self.set_history(())

    def refresh_times(self) -> None:
        """Re-age every relative timestamp.

        "2 minutes ago" is baked into a cached payload, so a feed left open goes
        stale; this drops the cache and repaints without touching the rows. Past
        midnight the day headers move too.
        """
        if self._sections and self._today != _dt.date.today():
            self._rebuild()
        if not self._rows:
            return
        self._cache = [None] * len(self._rows)
        self.dataChanged.emit(self.index(0, 0),
                              self.index(len(self._rows) - 1, 0))

    # ── bus ──────────────────────────────────────────────────────────────
    def attach_bus(self) -> None:
        """Follow the live transfers and `BUS.activity_appended` / `activity_updated`.

        The transfers come from the feed when it has them, because
        `BUS.transfers_updated` does not say whose they are: with two accounts
        each window would list the other's, and open the wrong file.

        Idempotent. `BUS` is a process-wide singleton, so a model that connects
        without a matching :meth:`detach_bus` outlives its window — the pairing
        is not optional.
        """
        if self._sources:
            return
        own = getattr(self._feed, "transfers_updated", None)
        self._sources = [
            (own if own is not None else BUS.transfers_updated, self._on_transfers),
            (BUS.activity_appended, self._on_appended),
            (BUS.activity_updated, self._on_updated)]
        for signal, slot in self._sources:
            signal.connect(slot)

    def detach_bus(self) -> None:
        """Stop following the bus. Safe to call when never attached."""
        if not self._sources:
            return
        for signal, slot in self._sources:
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):            # pragma: no cover
                pass
        for timer in (self._flush_timer, self._search_timer, self._read_timer):
            timer.stop()
        self._sources = []

    def is_attached(self) -> bool:
        return bool(self._sources)

    @Slot(list)
    def _on_transfers(self, transfers: list) -> None:
        live = tuple(t for t in transfers if isinstance(t, TransferInfo))
        if self._sections:
            self._queued_live = live
            self._schedule_flush()
        else:
            self.set_live(live)

    @Slot(object)
    def _on_appended(self, event: ActivityEvent) -> None:
        if self._sections:
            self._queue.append(event)
            self._schedule_flush()
        else:
            self.append_event(event)

    @Slot(object)
    def _on_updated(self, event: ActivityEvent) -> None:
        self._on_appended(event)

    def _schedule_flush(self) -> None:
        # Not restarted when it is already running: a steady stream would
        # otherwise postpone the flush for as long as it lasts.
        if not self._flush_timer.isActive():
            self._flush_timer.start()

    def flush(self) -> None:
        """Apply the bus updates still waiting for the batch timer. For a caller
        that is about to measure or read the rows."""
        self._flush_timer.stop()
        events, self._queue = self._queue, []
        live, self._queued_live = self._queued_live, None
        if events:
            self.append_events(events)
        if live is not None:
            self.set_live(live)

    # ── history ──────────────────────────────────────────────────────────
    def _accepts(self, event: ActivityEvent) -> bool:
        """True when an event belongs to the account this model shows."""
        if not self.account_id or not event.account_id:
            return True
        return event.account_id == self.account_id

    def _entry(self, event: ActivityEvent) -> _Entry:
        entry = _Entry(event)
        return entry.date() if self._sections else entry

    def _add_entries(self, events: Iterable[ActivityEvent]) -> None:
        """Add older events below the ones held, skipping those already held."""
        for event in events:
            entry = self._entry(event)
            if entry.key not in self._by_key:
                self._by_key[entry.key] = entry
                self._history.append(entry)
        self._order()

    def _order(self) -> None:
        """Newest first, and never more than the cap."""
        if self._sections:
            self._history.sort(key=lambda entry: -entry.at)
        for entry in self._history[self.cap:]:
            del self._by_key[entry.key]
        del self._history[self.cap:]

    def _take(self, event: ActivityEvent, problems: dict[str, str]) -> bool:
        """Put one bus event into the history. False when a live row owns it."""
        entry = self._entry(event)
        if entry.key in self._live_keys:
            return False
        if event.settles:
            if event.state is ActivityState.ERROR:
                problems[entry.path] = entry.key
            else:
                problems.pop(entry.path, None)
        held = self._by_key.get(entry.key)
        if held is not None:
            if held.event.id and not event.id:
                entry.event = replace(event, id=held.event.id)
            self._history[self._history.index(held)] = entry
        else:
            # Its own in-flight row has a different key and is over now.
            over = self._by_key.pop(self._inflight.pop(entry.path, ""), None)
            if over is not None:
                self._history.remove(over)
            self._history.insert(0, entry)
        self._by_key[entry.key] = entry
        if event.state is ActivityState.INFLIGHT:
            self._inflight[entry.path] = entry.key
        return True

    def _unwritten(self, now: float) -> list[tuple[float, ActivityEvent]]:
        """The bus events a page read at `now` may not contain yet."""
        return [pair for pair in self._recent if now - pair[0] < UNWRITTEN_S]

    def _derived_problems(self) -> dict[str, str]:
        """The standing failures among the events held, for want of a feed."""
        settled: set[str] = set()
        problems: dict[str, str] = {}
        for entry in self._history:
            if entry.event.settles and entry.path not in settled:
                settled.add(entry.path)
                if entry.event.state is ActivityState.ERROR:
                    problems[entry.path] = entry.key
        return problems

    def _set_problems(self, problems: dict[str, str]) -> None:
        before, self._problems = len(self._problems), problems
        if len(problems) != before:
            self.problems_changed.emit(len(problems))

    # ── paging ───────────────────────────────────────────────────────────
    def _read_first(self, *, replace_rows: bool) -> None:
        """Read the newest page and the standing problems."""
        self._read_timer.stop()
        try:
            page = self._feed.page(self._query)
            problems = {(e.rel_path or e.name): key_for_event(e)
                        for e in self._feed.problems()}
        except Exception:  # noqa: BLE001 - an old list beats no window
            log.warning("could not read the activity history", exc_info=True)
            if replace_rows:
                self._cursor, self._has_more = None, False
            return
        # Rows that do not meet the page leave a hole nothing would ever fill.
        if replace_rows or self._cursor is None or (page.has_more and not any(
                key_for_event(event) in self._by_key for event in page.events)):
            self._history, self._by_key = [], {}
            self._cursor = page.events[-1].id if page.events else None
            self._has_more = page.has_more
        self._add_entries(page.events)
        self._recent = self._unwritten(time.monotonic())
        for _at, event in self._recent:
            self._take(event, problems)
        self._order()
        self._set_problems(problems)
        self._row_goal = MIN_NEW_ROWS

    def _read_older(self) -> None:
        """Read the page below the oldest row read so far."""
        if self._feed is None or not self._has_more:
            return
        try:
            page = self._feed.page(replace(self._query, before_id=self._cursor))
        except Exception:  # noqa: BLE001 - scrolling again tries again
            log.warning("could not read older activity", exc_info=True)
            self._row_goal, self._tail_open = 0, False
            return
        if page.events:
            self._cursor = page.events[-1].id
        self._has_more = page.has_more and len(self._history) < self.cap
        self._add_entries(page.events)
        self._rebuild()

    # ── building the rows ────────────────────────────────────────────────
    def _rebuild(self, *, reset: bool = False) -> None:
        """Work the rows out again and hand the difference to the view."""
        self._today = _dt.date.today()
        rows = self._feed_rows() if self._sections else self._flat_rows()
        self._commit(rows, reset=reset)
        # On while a group at the bottom may continue on the next page — its count
        # would be wrong — or while the page barely added a row. One page per turn
        # of the event loop, so a burst of thousands never holds up a frame.
        if len(rows) >= self._row_goal:
            self._row_goal = 0
        if self._has_more and (self._tail_open or self._row_goal):
            self._read_timer.start()

    def _shown_events(self) -> Iterable[_Entry]:
        """History minus every row a live transfer already represents, capped.

        Two rules, both documented in this module's docstring: the dedupe key,
        and the in-flight-path rule that survives a ``group`` renumbering.
        """
        claimed = set(self._live_keys)
        live_paths = {transfer.name for transfer in self._live}
        room = max(0, self.cap - len(self._live))
        return itertools.islice(
            (entry for entry in self._history
             if entry.key not in claimed
             and not (entry.event.state is ActivityState.INFLIGHT
                      and entry.path in live_paths)), room)

    def _flat_rows(self) -> list[_Row]:
        rows = [_Row(key, RowKind.LIVE, transfer)
                for key, transfer in zip(self._live_keys, self._live)]
        self._live_shown = len(rows)
        rows += [_Row(entry.key, RowKind.EVENT, entry)
                 for entry in self._shown_events()]
        self._history_shown = len(rows) - self._live_shown
        return rows

    def _is_problem(self, entry: _Entry) -> bool:
        return (entry.event.state is ActivityState.ERROR
                and self._problems.get(entry.path) == entry.key)

    def _feed_rows(self) -> list[_Row]:
        """In progress, then day by day, with runs of like events collapsed."""
        self._tail_open = False
        needle = search_key(self._query.search)
        kind = self._query.filter
        verb = kind.verb

        live: dict[str, _Row] = {}
        if kind is not ActivityFilter.PROBLEMS:
            for key, transfer in zip(self._live_keys, self._live):
                if ((verb is None or LIVE_VERB[transfer.is_upload] is verb)
                        and needle in search_key(transfer.name)):
                    live[key] = _Row(key, RowKind.LIVE, transfer)

        finished: list[_Entry] = []
        for entry in self._shown_events():
            if verb is not None and entry.event.verb is not verb:
                continue
            if kind is ActivityFilter.PROBLEMS and not self._is_problem(entry):
                continue
            if needle:
                if entry.text is None:
                    entry.text = search_key(entry.path)
                if needle not in entry.text:
                    continue
            if entry.event.state is ActivityState.INFLIGHT:
                live[entry.key] = _Row(entry.key, RowKind.LIVE, entry)
            else:
                finished.append(entry)

        rows: list[_Row] = []
        if live:
            rows.append(_Row("header:live", RowKind.HEADER,
                             label=ACTIVITY.IN_PROGRESS))
            rows += live.values()
        self._live_shown = len(live)
        self._history_shown = len(finished)

        # Someone searching is after one file, not after the group it went into.
        runs = {} if needle else self._runs(finished)
        header = ""
        drawn: set[str] = set()
        for entry in finished:
            title = (ACTIVITY.EARLIER if entry.day is None
                     else units.day_text(entry.day, self._today))
            if title != header:
                header = title
                rows.append(_Row(f"header:{title}", RowKind.HEADER, label=title))
            run = runs.get(entry.key)
            if run is None:
                rows.append(_Row(entry.key, RowKind.PROBLEM if self._is_problem(entry)
                                 else RowKind.EVENT, entry))
                continue
            group = self._group_ids[entry.key]
            if group in drawn:
                continue
            drawn.add(group)
            expanded = group in self._expanded
            rows.append(_Row(group, RowKind.GROUP, members=run, expanded=expanded))
            if expanded:
                rows += [_Row(member.key, RowKind.MEMBER, member) for member in run]
        return rows

    def _runs(self, finished: list[_Entry]) -> dict[str, tuple[_Entry, ...]]:
        """Event key -> the run it collapses into, for the events that do.

        Two bursts often overlap — two folders copied at once finish in turns —
        so a run is matched by time, not by being the very next row.
        """
        runs: list[list[_Entry]] = []
        latest: dict[tuple, list[_Entry]] = {}
        for entry in finished:
            event = entry.event
            if event.is_dir or entry.day is None or not (
                    event.state is ActivityState.DONE
                    or event.state is ActivityState.ERROR
                    and not self._is_problem(entry)):
                continue
            like = (entry.day, event.state, event.verb, entry.folder)
            run = latest.get(like)
            if run is None or run[-1].at - entry.at > GROUP_GAP_S:
                run = latest[like] = []
                runs.append(run)
            run.append(entry)

        bottom = self._history[-1].at if self._history else 0.0
        self._tail_open = any(run[-1].at - bottom <= GROUP_GAP_S
                              for run in latest.values() if len(run) >= GROUP_MIN)

        # A group keeps its id while it still holds any event it held before, so
        # it stays open and selected as it grows at either end.
        before, self._group_ids = self._group_ids, {}
        out: dict[str, tuple[_Entry, ...]] = {}
        used: set[str] = set()
        for run in runs:
            if len(run) < GROUP_MIN:
                continue
            group = next((before[e.key] for e in run if e.key in before
                          and before[e.key] not in used), "")
            group = group or f"group:{next(self._new_group)}"
            used.add(group)
            members = tuple(run)
            for entry in run:
                self._group_ids[entry.key] = group
                out[entry.key] = members
        return out

    # ── handing the rows to the view ─────────────────────────────────────
    def _commit(self, rows: list[_Row], *, reset: bool = False) -> None:
        """Turn the current rows into `rows` with as few edits as possible."""
        old_ids = {row.id for row in self._rows}
        new_ids = {row.id for row in rows}
        gone = _ranges([at for at, row in enumerate(self._rows)
                        if row.id not in new_ids])
        added = _ranges([at for at, row in enumerate(rows) if row.id not in old_ids])
        self.about_to_update.emit()
        if (reset or len(gone) + len(added) > MAX_EDITS
                or not self._edit(rows, gone, added, old_ids)):
            self.beginResetModel()
            self._rows, self._cache = rows, [None] * len(rows)
            self._index = None
            self.endResetModel()
        self.updated.emit()

    def _edit(self, rows: list[_Row], gone: list[tuple[int, int]],
              added: list[tuple[int, int]], old_ids: set[str]) -> bool:
        """The incremental half of :meth:`_commit`: remove, move, insert, repaint.
        False when the order changed too much to be worth following."""
        root = QModelIndex()
        for first, last in reversed(gone):
            self.beginRemoveRows(root, first, last)
            del self._rows[first:last + 1]
            del self._cache[first:last + 1]
            self._index = None
            self.endRemoveRows()

        order = [row.id for row in rows if row.id in old_ids]
        now = [row.id for row in self._rows]
        moves = 0
        for at, key in enumerate(order):
            if now[at] == key:
                continue
            moves += 1
            if moves > MAX_EDITS:
                return False
            first = now.index(key, at)
            last = first
            while (last + 1 < len(now)
                   and now[last + 1] == order[at + last + 1 - first]):
                last += 1
            self.beginMoveRows(root, first, last, root, at)
            for items in (self._rows, self._cache, now):
                block = items[first:last + 1]
                del items[first:last + 1]
                items[at:at] = block
            self._index = None
            self.endMoveRows()

        for first, last in added:
            self.beginInsertRows(root, first, last)
            self._rows[first:first] = rows[first:last + 1]
            self._cache[first:first] = [None] * (last + 1 - first)
            self._index = None
            self.endInsertRows()

        changed = [at for at, row in enumerate(rows) if row != self._rows[at]]
        self._rows = rows
        for at in changed:
            self._cache[at] = None
        for first, last in _ranges(changed):
            self.dataChanged.emit(self.index(first, 0), self.index(last, 0))
        return True

    # ── payloads ─────────────────────────────────────────────────────────
    @staticmethod
    def _is_one_file(row: _Row) -> bool:
        return len({entry.path for entry in row.members}) == 1

    def _payload(self, row: _Row) -> ActivityRow:
        """What a row paints. Every part it is composed of is also reachable on
        its own, through `source_at`, `members_at` and the payload's fields."""
        source = row.source
        if row.kind is RowKind.HEADER:
            return ActivityRow(name=row.label)
        if not self._sections:
            return (row_for_transfer(source) if isinstance(source, TransferInfo)
                    else row_for_event(source.event))
        if row.kind is RowKind.GROUP:
            return self._group_payload(row)
        if row.kind is RowKind.LIVE:
            return self._live_payload(source)
        return self._event_payload(row)

    def _live_payload(self, source: TransferInfo | _Entry) -> ActivityRow:
        """"Uploading · 1.2 MB/s · 12s left", with "43%" at the end of the name."""
        if isinstance(source, TransferInfo):
            row = row_for_transfer(source)
            known = source.size > 0 or source.percentage > 0
            upload = source.is_upload
        else:
            row = row_for_event(source.event)
            known = source.event.size > 0
            upload = source.event.verb is ActivityVerb.UPLOADED
        left = t(ACTIVITY.TIME_LEFT, time=row.eta_text) if row.eta_text else ""
        return replace(
            row, file_state=LIVE_FILE_STATE[upload], time_text="", eta_text=left,
            trailing_text=(f"{int(min(1.0, row.progress) * 100)}%" if known else ""),
            subtitle=_join(ACTIVITY.UPLOADING if upload else ACTIVITY.DOWNLOADING,
                           row.rate_text, left))

    def _event_payload(self, row: _Row) -> ActivityRow:
        """The folder goes last, because the end of the line is what is elided."""
        entry = row.source
        event = entry.event
        when = _when(entry)
        member = row.kind is RowKind.MEMBER     # its group says the verb and folder
        folder = "" if member else _folder_name(entry.folder)
        payload = replace(row_for_event(event), time_text=when, trailing_text=when)
        if row.kind is RowKind.PROBLEM:     # error_text already says what happened
            short = ACTIVITY.REASON.get(event.error_kind)
            return replace(payload, subtitle=folder,
                           error_text=short or payload.error_text)
        if event.state is ActivityState.DONE:
            origin = _origin_text(event)
            if origin:                  # a move names both folders already
                renamed = event.verb is ActivityVerb.RENAMED
                return replace(payload, subtitle=_join(
                    origin, folder if renamed else ""))
            size = _size_text(event.size)
            verb = "" if member and size else VERB_LABEL[str(event.verb)]
            return replace(payload, subtitle=_join(verb, size, folder))
        # It did not happen, and it is not asking for anything either.
        return replace(payload, error_text="", state=ActivityState.INTERRUPTED,
                       file_state=FileState.UNKNOWN,
                       subtitle=_join(ACTIVITY.NOT_DONE[str(event.state)], folder))

    def _group_payload(self, row: _Row) -> ActivityRow:
        """"35 files uploaded" over "1.2 GB · Photos"."""
        first = row.members[0]
        event = first.event
        done = event.state is ActivityState.DONE
        when = _when(first)
        folder = _folder_name(first.folder)
        common = dict(verb=event.verb,
                      state=event.state if done else ActivityState.INTERRUPTED,
                      file_state=FileState.LOCAL if done else FileState.UNKNOWN,
                      time_text=when, trailing_text=when)
        if self._is_one_file(row):
            return ActivityRow(
                name=_basename(first.path), icon_key=icon_key_for(first.path),
                subtitle=_join(
                    VERB_LABEL[str(event.verb)] if done
                    else ACTIVITY.NOT_DONE[str(event.state)],
                    t(ACTIVITY.SAME_FILE, n=len(row.members)), folder),
                **common)
        files = len({entry.path for entry in row.members})
        size = sum(max(0, entry.event.size) for entry in row.members) if done else 0
        title = ACTIVITY.GROUP[str(event.verb)] if done else ACTIVITY.GROUP_RETRIED
        if done and event.verb is ActivityVerb.MOVED:
            origins = {_origin_text(entry.event) for entry in row.members}
            folder = origins.pop() or folder if len(origins) == 1 else folder
        return ActivityRow(name=t(title, n=files), icon_key=GLYPH_FOLDER, is_dir=True,
                           subtitle=_join(_size_text(size), folder), **common)
