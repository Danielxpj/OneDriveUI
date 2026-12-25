"""The activity list, plus the names of the tri-state folder tree.

The tree itself lives in `folder_tree`; its public names are re-exported here.

One verified trap shapes this module.

  * **A full-width delegate must return width 0 from `sizeHint`.** Returning
    `option.rect.width()` closes a feedback loop with the vertical scrollbar —
    the view asks the delegate how wide a row is, the delegate answers "as wide
    as the viewport", the vertical scrollbar then narrows the viewport, and the
    row no longer fits, so a horizontal scrollbar appears::

        sizeHint -> QSize(option.rect.width(), 56)  : hscroll max=14 visible=True
        sizeHint -> QSize(0, 56)                    : hscroll max=0  visible=False

    `QListView` uses the viewport width for a zero-width hint, and `option.rect`
    inside `paint()` is already the correct full-row rectangle either way.

Nothing here formats a number or a date. A row is handed the strings it should
draw — `units.relative_time()`, `units.human_rate()`, `units.eta_text()` and
`strings.issue_title()` all live outside the widget kit, which is what lets the
kit render in a gallery with no engine at all. A raw rclone error is **never**
drawn: `ActivityRow.error_text` is user-worded copy the caller resolved.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Sequence

from PySide6.QtCore import (
    QModelIndex, QPersistentModelIndex, QPoint, QRectF, QSize, Qt, Signal,
)
from PySide6.QtGui import (
    QColor, QContextMenuEvent, QFocusEvent, QFontMetricsF, QKeyEvent, QKeySequence,
    QMouseEvent, QPainter, QPen, QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QListView, QStyle, QStyleOptionViewItem,
    QStyledItemDelegate, QWidget,
)

from onedriveui.bus import BUS
from onedriveui.models import (
    ActivityEvent, ActivityState, ActivityVerb, FileState, RowKind,
)
from onedriveui.strings import FILE_STATE_LABEL, VERB_LABEL, issue_title
from onedriveui.ui import fonts, icons, theme
from onedriveui.ui.theme import METRICS, OBJ, RADII, SPACING, Surface
from onedriveui.ui.widgets.containers import box_path, glyph_pixmap
# Re-exported: the folder tree used to live here, and its callers still import
# it from this module.
from onedriveui.ui.widgets.folder_tree import (
    CHECK_GLYPH, CHEVRON_GLYPH, PATH_ROLE, TREE_INDICATOR, TREE_ROW_H,
    FolderTree, TriStateItem, rel_path_of,
)

# ═════════════════════════════════════════════════════════════════════════════
# Row geometry — the 56 px two-line activity row of the Activity Center.
# ═════════════════════════════════════════════════════════════════════════════

#: Two-line and single-line row heights.
ROW_H: int = METRICS["ac_row_h_2line"]          # 56
ROW_H_COMPACT: int = METRICS["ac_row_h_1line"]  # 48
#: The flyout's horizontal content inset.
ROW_INSET: int = METRICS["ac_inset"]            # 16
#: The file-type icon and the gap after it.
ROW_ICON: int = SPACING["xxxl"]                 # 32
ROW_ICON_GAP: int = SPACING["m"]                # 12
#: The trailing status glyph.
ROW_STATUS: int = SPACING["xl"]                 # 20
#: The hover pill is inset 4 px from each edge, so a 640 px row pills 4 … 636.
ROW_PILL_INSET: int = SPACING["xs"]             # 4
#: The selection bar: the same 3 x 16 r2 indicator the nav pane uses.
SELECTION_BAR_W: int = METRICS["nav_indicator_w"]
SELECTION_BAR_H: int = METRICS["nav_indicator_h"]
SELECTION_BAR_R: int = RADII["selection_indicator"]
#: Gaps inside the text column.
LINE_GAP: int = SPACING["xxs"]                  # 2, primary -> secondary
BAR_GAP: int = SPACING["xs"]                    # 4, secondary -> progress bar
#: The inline progress bar reuses the Fluent bar's own geometry: a 3 px fill
#: over a 1 px track, so a row and a `FluentProgressBar` cannot drift apart.
BAR_FILL_H: int = METRICS["progress_fill_h"]
BAR_TRACK_H: int = METRICS["progress_track_h"]
#: The error chip: a caption-height pill with the xs padding step.
CHIP_PAD: int = SPACING["xs"]
CHIP_GAP: int = SPACING["s"]
#: The middot that joins "Uploaded", "2 minutes ago", "1.2 MB/s" and "12s left".
#: Punctuation, not copy — every word in that line is passed in by the caller.
SUBTITLE_SEPARATOR: str = " · "

#: The feed: a list whose model answers `KIND_ROLE`. Its rows are quieter than the
#: plain ones — a smaller, secondary glyph in the same 32 px slot — because there
#: are hundreds of them, and the file names are what the eye should land on.
FEED_ICON: int = SPACING["xxl"]                 # 24
MEMBER_ICON: int = SPACING["xl"]                # 20
#: A row inside an open group starts where the group's own text does.
MEMBER_INDENT: int = ROW_ICON + ROW_ICON_GAP    # 44
CHEVRON: int = SPACING["l"]                     # 16
#: Row height by kind. Every other row is a full two-line one.
SECTION_H: int = METRICS["ac_section_h"]        # 36
KIND_H: dict[RowKind, int] = {
    RowKind.HEADER: SECTION_H,
    RowKind.MEMBER: ROW_H_COMPACT,
    # What went wrong gets a line of its own.
    RowKind.PROBLEM: METRICS["ac_row_h_3line"],  # 72
}

#: The type-ramp roles a row draws with.
ROLE_PRIMARY: str = "body"
ROLE_SECONDARY: str = "caption"

#: A row's whole payload. `QStandardItemModel`-based callers set this one role.
ROW_ROLE: int = int(Qt.ItemDataRole.UserRole) + 1
#: The row's `RowKind`, for a model that has sections and groups. None elsewhere.
KIND_ROLE: int = int(Qt.ItemDataRole.UserRole) + 6
#: True while a group shows its members.
EXPANDED_ROLE: int = int(Qt.ItemDataRole.UserRole) + 7


# ═════════════════════════════════════════════════════════════════════════════
# Semantic tables. Every value is a `theme` token name or an `icons.GLYPHS` key.
# ═════════════════════════════════════════════════════════════════════════════

#: file state -> the token its trailing glyph is tinted with. "" is the live
#: accent, which is what "in flight" reads as everywhere else in the app.
STATUS_TOKEN: dict[FileState, str] = {
    FileState.ONLINE_ONLY: "TextFillColorSecondary",
    FileState.PARTIAL:     "",
    FileState.LOCAL:       "SystemFillColorSuccess",
    FileState.PINNED:      "SystemFillColorSuccess",
    FileState.DIRTY:       "",
    FileState.SYNCING:     "",
    FileState.EXCLUDED:    "SystemFillColorSolidNeutral",
    FileState.ERROR:       "SystemFillColorCritical",
    FileState.UNKNOWN:     "TextFillColorTertiary",
}

#: activity state -> the per-file state its trailing glyph shows. An
#: INTERRUPTED row genuinely does not know its outcome, which is what UNKNOWN
#: means — it must not claim success.
FILE_STATE_FOR_ACTIVITY: dict[ActivityState, FileState] = {
    ActivityState.INFLIGHT:    FileState.SYNCING,
    ActivityState.DONE:        FileState.LOCAL,
    ActivityState.ERROR:       FileState.ERROR,
    ActivityState.CANCELLED:   FileState.UNKNOWN,
    ActivityState.INTERRUPTED: FileState.UNKNOWN,
}

_GLYPH_FOLDER = "folder"
_GLYPH_FILE = "file"
_GLYPH_OPEN = "chevron_up"
_GLYPH_CLOSED = "chevron_down"
for _key in (_GLYPH_FOLDER, _GLYPH_FILE, _GLYPH_OPEN, _GLYPH_CLOSED):
    icons.glyph_stem(_key)                  # raises KeyError on an unknown key
del _key

_missing = [state.name for state in FileState if state not in STATUS_TOKEN]
if _missing:                                            # pragma: no cover
    raise ValueError(f"lists: STATUS_TOKEN is missing {_missing}")
_missing = [state.name for state in ActivityState if state not in FILE_STATE_FOR_ACTIVITY]
if _missing:                                            # pragma: no cover
    raise ValueError(f"lists: FILE_STATE_FOR_ACTIVITY is missing {_missing}")
_bad = [token for token in STATUS_TOKEN.values() if token and token not in theme.TOKENS]
if _bad:                                                # pragma: no cover
    raise ValueError(f"lists: STATUS_TOKEN names unknown theme tokens {_bad}")
del _missing, _bad

_TOKEN_TEXT = "TextFillColorPrimary"
_TOKEN_TEXT2 = "TextFillColorSecondary"
_TOKEN_TEXT_OFF = "TextFillColorDisabled"
_TOKEN_HOVER = "SubtleFillColorSecondary"
_TOKEN_PRESSED = "SubtleFillColorTertiary"
_TOKEN_TRACK = "ControlStrongStrokeColorDefault"
_TOKEN_CRITICAL = "SystemFillColorCritical"
_TOKEN_CRITICAL_BG = "SystemFillColorCriticalBackground"


# ═════════════════════════════════════════════════════════════════════════════
# The row payload
# ═════════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True, slots=True)
class ActivityRow:
    """Everything one activity row draws, already worded and already formatted.

    The widget kit never formats a byte count, a rate, a duration or a
    timestamp: those live in `units`, which the kit deliberately cannot import
    so that the gallery renders with no engine present. A caller builds a row
    with :meth:`from_event` and passes the three formatted strings in.

    Attributes:
        name: The file name, middle-elided so the extension survives.
        verb: What happened, drawn through `strings.VERB_LABEL`.
        state: The activity's own state; ERROR draws the chip.
        file_state: Picks the trailing glyph and its tint.
        icon_key: A key of `icons.GLYPHS` for the 32 px leading icon. "" falls
            back to the folder or document glyph.
        is_dir: Chooses that fallback.
        time_text: e.g. `units.relative_time(event.completed_at)`.
        rate_text: e.g. `units.human_rate(bytes_per_second)`.
        eta_text: e.g. `units.eta_text(seconds)`.
        error_text: User-worded copy from `strings`. **Never** a raw error.
        progress: 0.0 … 1.0 for a determinate bar; negative for no bar at all.
        subtitle: Overrides the composed second line outright.
        trailing_text: A short fact at the end of the first line of a feed row:
            the time, or how far a transfer is.
    """

    name: str = ""
    verb: ActivityVerb = ActivityVerb.MODIFIED
    state: ActivityState = ActivityState.DONE
    file_state: FileState = FileState.UNKNOWN
    icon_key: str = ""
    is_dir: bool = False
    time_text: str = ""
    rate_text: str = ""
    eta_text: str = ""
    error_text: str = ""
    progress: float = -1.0
    subtitle: str = ""
    trailing_text: str = ""

    # ── derived ──────────────────────────────────────────────────────────
    def glyph_key(self) -> str:
        """The leading icon's key of `icons.GLYPHS`."""
        if self.icon_key:
            return self.icon_key
        return _GLYPH_FOLDER if self.is_dir else _GLYPH_FILE

    def second_line(self) -> str:
        """The composed caption line, or :attr:`subtitle` when one was given."""
        if self.subtitle:
            return self.subtitle
        parts = [text for text in (VERB_LABEL.get(str(self.verb), ""),
                                   self.time_text, self.rate_text, self.eta_text)
                 if text]
        return SUBTITLE_SEPARATOR.join(parts)

    def has_progress(self) -> bool:
        """True when the row draws an inline progress bar."""
        return self.progress >= 0.0

    def has_error(self) -> bool:
        """True when the row draws its error chip."""
        return bool(self.error_text)

    def with_progress(self, progress: float) -> "ActivityRow":
        """A copy with a new progress fraction.

        Live progress is applied by writing one row back into the model —
        `model.setData(index, row.with_progress(v), ROW_ROLE)` emits
        `dataChanged` for that single index and repaints exactly one row. Never
        rebuild the model on a stats tick.
        """
        return replace(self, progress=float(progress))

    # ── construction ─────────────────────────────────────────────────────
    @classmethod
    def from_event(cls,
                   event: ActivityEvent,
                   *,
                   time_text: str = "",
                   rate_text: str = "",
                   eta_text: str = "",
                   error_text: str = "",
                   icon_key: str = "",
                   file_state: FileState | None = None) -> "ActivityRow":
        """Build a row from a WP-00 `ActivityEvent`.

        Args:
            event: The stored activity record.
            time_text: The relative timestamp, formatted by the caller.
            rate_text: The transfer rate, formatted by the caller.
            eta_text: The remaining time, formatted by the caller.
            error_text: User-worded failure copy. Defaults to
                `strings.issue_title(event.error_kind)`, then to the generic
                "sync problem" label — never to `event.error`, which is raw
                rclone output and must not reach a user.
            icon_key: Override the leading glyph.
            file_state: Override the trailing status glyph's state.

        Returns:
            A fully populated :class:`ActivityRow`.
        """
        name = event.name or event.rel_path.rsplit("/", 1)[-1]
        if not error_text and event.state is ActivityState.ERROR:
            if event.error_kind is not None:
                error_text = issue_title(event.error_kind)
            else:
                error_text = FILE_STATE_LABEL[str(FileState.ERROR)]
        progress = -1.0
        if event.state is ActivityState.INFLIGHT:
            progress = (event.bytes / event.size) if event.size > 0 else 0.0
        resolved = (file_state if file_state is not None
                    else FILE_STATE_FOR_ACTIVITY[event.state])
        return cls(
            name=name, verb=event.verb, state=event.state, file_state=resolved,
            icon_key=icon_key, is_dir=event.is_dir, time_text=time_text,
            rate_text=rate_text, eta_text=eta_text, error_text=error_text,
            progress=progress,
        )


#: `KIND_H` as size hints, by the plain string Qt turns a kind into.
_KIND_SIZE: dict[str, QSize] = {
    str(kind): QSize(0, KIND_H.get(kind, ROW_H)) for kind in RowKind
}


def kind_of(index: QModelIndex | QPersistentModelIndex) -> RowKind | None:
    """What a row is, or None in a list without sections. Qt hands a `StrEnum`
    back as a plain string, which ``is`` would never match."""
    value = index.data(KIND_ROLE)
    return RowKind(value) if value else None


def status_colour(state: FileState, *, surface: Surface = "layer") -> str:
    """The trailing glyph's tint for a file state, as an opaque `#RRGGBB`."""
    token = STATUS_TOKEN[FileState(state)]
    return theme.T(token, on=surface) if token else theme.accent()


# ═════════════════════════════════════════════════════════════════════════════
# ActivityDelegate
# ═════════════════════════════════════════════════════════════════════════════

class ActivityDelegate(QStyledItemDelegate):
    """Paints one activity row: icon, name, verb, time, progress, status.

    ``sizeHint`` returns **width 0**. That is not a shortcut — it is the fix for
    the vertical/horizontal scrollbar feedback loop described in this module's
    docstring, and `ActivityListView` keeps `setUniformItemSizes(True)` on top
    of it, which lets the view skip the per-row hint entirely.

    Fonts, metrics and glyph pixmaps are resolved once and cached, because this
    method runs for every visible row on every scroll frame; the cache is
    dropped on `BUS.theme_changed`.
    """

    def __init__(self,
                 parent: QWidget | None = None,
                 *,
                 compact: bool = False,
                 surface: Surface = "layer") -> None:
        """
        Args:
            parent: Usually the view, so a theme change can repaint it.
            compact: Draw the 48 px single-line row instead of the 56 px one.
            surface: Which surface the row sits on — "layer" for the Activity
                Center flyout, "base" for a page in the settings window. It
                selects the pre-composited hover and text tokens.
        """
        super().__init__(parent)
        self._compact = bool(compact)
        self._surface: Surface = surface
        self._pixmaps: dict[tuple[str, int, str], QPixmap] = {}
        self._fm_primary = QFontMetricsF(fonts.font(ROLE_PRIMARY))
        self._fm_secondary = QFontMetricsF(fonts.font(ROLE_SECONDARY))
        BUS.theme_changed.connect(self._on_theme_changed)

    # ── configuration ────────────────────────────────────────────────────
    def is_compact(self) -> bool:
        return self._compact

    def set_compact(self, compact: bool) -> None:
        """Switch between the 56 px two-line row and the 48 px one-line row."""
        self._compact = bool(compact)
        self._repaint_view()

    def surface(self) -> Surface:
        return self._surface

    def set_surface(self, surface: Surface) -> None:
        """Pick which pre-composited token column the row resolves against."""
        if surface not in ("base", "layer"):
            raise ValueError(
                f"ActivityDelegate.set_surface: expected 'base' or 'layer', "
                f"not {surface!r}"
            )
        self._surface = surface
        self._pixmaps.clear()
        self._repaint_view()

    def row_height(self) -> int:
        """The constant row height this delegate reports."""
        return ROW_H_COMPACT if self._compact else ROW_H

    def _on_theme_changed(self, _dark: bool, _accent: str) -> None:
        self.refresh_theme()

    def refresh_theme(self) -> None:
        """Drop every cached font, metric and pixmap, then repaint the view."""
        self._pixmaps.clear()
        self._fm_primary = QFontMetricsF(fonts.font(ROLE_PRIMARY))
        self._fm_secondary = QFontMetricsF(fonts.font(ROLE_SECONDARY))
        self._repaint_view()

    def _repaint_view(self) -> None:
        parent = self.parent()
        if isinstance(parent, QAbstractItemView):
            parent.viewport().update()

    # ── data ─────────────────────────────────────────────────────────────
    def row_for(self, index: QModelIndex | QPersistentModelIndex) -> ActivityRow:
        """The row payload for an index.

        Reads `ROW_ROLE` and falls back to `Qt.DisplayRole`, so a plain string
        model still renders as a list of names rather than as blank rows.
        """
        payload = index.data(ROW_ROLE)
        if isinstance(payload, ActivityRow):
            return payload
        return ActivityRow(name=str(index.data(Qt.ItemDataRole.DisplayRole) or ""))

    def _glyph(self, key: str, size: int, colour: str, dpr: float) -> QPixmap:
        cache_key = (key, size, colour)
        pixmap = self._pixmaps.get(cache_key)
        if pixmap is None:
            pixmap = glyph_pixmap(key, size, colour, dpr)
            self._pixmaps[cache_key] = pixmap
        return pixmap

    # ── measurement ──────────────────────────────────────────────────────
    def sizeHint(self,
                 option: QStyleOptionViewItem,
                 index: QModelIndex | QPersistentModelIndex) -> QSize:
        """**Width 0.** See the module docstring: any other width grows a
        phantom horizontal scrollbar on a full-width list."""
        # Asked of every row on every layout, so nothing is worked out twice.
        return _KIND_SIZE.get(index.data(KIND_ROLE)) or QSize(0, self.row_height())

    def text_column(self, rect: QRectF,
                    kind: RowKind | None = None) -> tuple[float, float]:
        """-> (x, width) of the text column inside a row rectangle."""
        left = rect.left() + ROW_INSET + ROW_ICON + ROW_ICON_GAP
        if kind is RowKind.MEMBER:
            left = rect.left() + ROW_INSET + MEMBER_INDENT + MEMBER_ICON + ROW_ICON_GAP
        right = rect.right() - ROW_INSET - ROW_STATUS - ROW_ICON_GAP
        return left, max(0.0, right - left)

    # ── painting ─────────────────────────────────────────────────────────
    def paint(self,
              painter: QPainter,
              option: QStyleOptionViewItem,
              index: QModelIndex | QPersistentModelIndex) -> None:
        """Draw the whole row. `QStyledItemDelegate.paint` is never called.

        Skipping the base implementation is what keeps the frozen
        `#ActivityList::item` hover rule from painting a full-width rectangle
        underneath the 4 px-inset Fluent hover pill: a QSS `::item` background
        is drawn by `CE_ItemViewItem`, which only runs if the delegate asks for
        it.
        """
        row = self.row_for(index)
        rect = QRectF(option.rect)
        state = option.state
        enabled = bool(state & QStyle.StateFlag.State_Enabled)
        selected = bool(state & QStyle.StateFlag.State_Selected)
        hovered = bool(state & QStyle.StateFlag.State_MouseOver)
        dpr = painter.device().devicePixelRatioF() if painter.device() else 1.0

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        kind = kind_of(index)
        if kind is RowKind.HEADER:
            self._paint_header(painter, rect, row)
            painter.restore()
            return

        self._paint_background(painter, rect, selected=selected, hovered=hovered)
        left, width = self.text_column(rect, kind)
        if kind is None:
            self._paint_icon(painter, rect, row, dpr, enabled=enabled)
        else:
            self._paint_feed_icon(painter, rect, row, dpr, kind)
        if width > 0.0:
            self._paint_text(painter, rect, row, left, width, enabled=enabled,
                             feed=kind is not None,
                             title=kind is RowKind.GROUP and row.is_dir)
        if kind is RowKind.GROUP:
            self._paint_chevron(painter, rect, dpr,
                                expanded=bool(index.data(EXPANDED_ROLE)))
        elif kind is None or row.file_state is not FileState.UNKNOWN:
            self._paint_status(painter, rect, row, dpr)
        painter.restore()

    def _paint_header(self, painter: QPainter, rect: QRectF,
                      row: ActivityRow) -> None:
        """A section title, sitting closer to its own rows than to the last ones."""
        height = float(fonts.line_height(ROLE_SECONDARY))
        painter.setFont(fonts.font(ROLE_SECONDARY))
        painter.setPen(QColor(theme.T(_TOKEN_TEXT2, on=self._surface)))
        painter.drawText(
            QRectF(rect.left() + ROW_INSET, rect.bottom() - height - LINE_GAP,
                   rect.width() - 2 * ROW_INSET, height),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            row.name)

    def _paint_feed_icon(self, painter: QPainter, rect: QRectF, row: ActivityRow,
                         dpr: float, kind: RowKind) -> None:
        member = kind is RowKind.MEMBER
        size = MEMBER_ICON if member else FEED_ICON
        left = rect.left() + ROW_INSET + (MEMBER_INDENT if member
                                          else (ROW_ICON - size) / 2.0)
        painter.drawPixmap(
            int(left), int(rect.center().y() - size / 2.0),
            self._glyph(row.glyph_key(), size,
                        theme.T(_TOKEN_TEXT2, on=self._surface), dpr))

    def _paint_chevron(self, painter: QPainter, rect: QRectF, dpr: float, *,
                       expanded: bool) -> None:
        """What says a group opens, in the slot of the status glyph."""
        painter.drawPixmap(
            int(rect.right() - ROW_INSET - (ROW_STATUS + CHEVRON) / 2.0),
            int(rect.center().y() - CHEVRON / 2.0),
            self._glyph(_GLYPH_OPEN if expanded else _GLYPH_CLOSED, CHEVRON,
                        theme.T(_TOKEN_TEXT2, on=self._surface), dpr))

    def _paint_background(self, painter: QPainter, rect: QRectF, *,
                          selected: bool, hovered: bool) -> None:
        """The 4 px-inset hover pill and the 3 x 16 accent selection bar."""
        if not (selected or hovered):
            return
        pill = rect.adjusted(ROW_PILL_INSET, 0.0, -ROW_PILL_INSET, 0.0)
        token = _TOKEN_PRESSED if selected else _TOKEN_HOVER
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(theme.T(token, on=self._surface)))
        painter.drawRoundedRect(pill, RADII["hover_pill"], RADII["hover_pill"])
        if selected:
            bar = QRectF(pill.left() + 1.0,
                         pill.center().y() - SELECTION_BAR_H / 2.0,
                         float(SELECTION_BAR_W), float(SELECTION_BAR_H))
            painter.setBrush(QColor(theme.accent()))
            painter.drawRoundedRect(bar, SELECTION_BAR_R, SELECTION_BAR_R)

    def _paint_icon(self, painter: QPainter, rect: QRectF, row: ActivityRow,
                    dpr: float, *, enabled: bool) -> None:
        colour = theme.T(_TOKEN_TEXT if enabled else _TOKEN_TEXT_OFF,
                         on=self._surface)
        pixmap = self._glyph(row.glyph_key(), ROW_ICON, colour, dpr)
        painter.drawPixmap(
            int(rect.left() + ROW_INSET),
            int(rect.center().y() - ROW_ICON / 2.0),
            pixmap,
        )

    def _paint_text(self, painter: QPainter, rect: QRectF, row: ActivityRow,
                    left: float, width: float, *, enabled: bool,
                    feed: bool = False, title: bool = False) -> None:
        primary_h = float(fonts.line_height(ROLE_PRIMARY))
        secondary_h = float(fonts.line_height(ROLE_SECONDARY))
        block = primary_h
        if not self._compact:
            block += LINE_GAP + secondary_h
            if feed and row.has_error():
                block += LINE_GAP + secondary_h
            if row.has_progress():
                block += BAR_GAP + BAR_FILL_H
        top = rect.top() + (rect.height() - block) / 2.0

        name_w = width
        if feed and row.trailing_text:
            trailing_w = self._fm_secondary.horizontalAdvance(row.trailing_text)
            name_w = max(0.0, width - trailing_w - CHIP_GAP)
            painter.setFont(fonts.font(ROLE_SECONDARY))
            painter.setPen(QColor(theme.T(_TOKEN_TEXT2, on=self._surface)))
            painter.drawText(
                QRectF(left, top, width, primary_h),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                row.trailing_text)
        painter.setFont(fonts.font(ROLE_PRIMARY))
        painter.setPen(QColor(theme.T(_TOKEN_TEXT if enabled else _TOKEN_TEXT_OFF,
                                      on=self._surface)))
        # File names elide in the MIDDLE so the extension stays readable; a
        # title such as "35 files uploaded" is a sentence.
        painter.drawText(
            QRectF(left, top, name_w, primary_h),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            self._fm_primary.elidedText(
                row.name, Qt.TextElideMode.ElideRight if title
                else Qt.TextElideMode.ElideMiddle, int(name_w)),
        )
        if self._compact:
            return

        y = top + primary_h + LINE_GAP
        if feed and row.has_error():
            # Its own line rather than the chip: a feed has many rows, the reason
            # is a sentence, and the folder still has to be seen.
            painter.setFont(fonts.font(ROLE_SECONDARY))
            painter.setPen(QColor(theme.T(_TOKEN_CRITICAL, on=self._surface)))
            painter.drawText(
                QRectF(left, y, width, secondary_h),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                self._fm_secondary.elidedText(
                    row.error_text, Qt.TextElideMode.ElideRight, int(width)))
            y += secondary_h + LINE_GAP
        chip_w = 0.0
        if row.has_error() and not feed:
            chip_w = min(width, self._chip_width(row.error_text))
            self._paint_chip(painter, QRectF(left + width - chip_w, y, chip_w,
                                             secondary_h), row.error_text)
            chip_w += CHIP_GAP
        text_w = max(0.0, width - chip_w)
        if text_w > 0.0:
            painter.setFont(fonts.font(ROLE_SECONDARY))
            painter.setPen(QColor(theme.T(_TOKEN_TEXT2 if enabled else _TOKEN_TEXT_OFF,
                                          on=self._surface)))
            painter.drawText(
                QRectF(left, y, text_w, secondary_h),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                self._fm_secondary.elidedText(
                    row.second_line(), Qt.TextElideMode.ElideRight, int(text_w)),
            )
        if row.has_progress():
            self._paint_progress(painter, row,
                                 left, y + secondary_h + BAR_GAP, width)

    def _chip_width(self, text: str) -> float:
        return self._fm_secondary.horizontalAdvance(text) + 2.0 * CHIP_PAD

    def _paint_chip(self, painter: QPainter, rect: QRectF, text: str) -> None:
        """The error chip: critical text on the critical background, 4 px round."""
        painter.setFont(fonts.font(ROLE_SECONDARY))
        radius = float(RADII["control"])
        path = box_path(rect.adjusted(0.5, 0.5, -0.5, -0.5),
                        radius, radius, radius, radius)
        painter.setPen(QPen(QColor(theme.T(_TOKEN_CRITICAL, on=self._surface)), 1.0))
        painter.setBrush(QColor(theme.T(_TOKEN_CRITICAL_BG, on=self._surface)))
        painter.drawPath(path)
        painter.setPen(QColor(theme.T(_TOKEN_CRITICAL, on=self._surface)))
        painter.drawText(
            rect,
            int(Qt.AlignmentFlag.AlignCenter),
            self._fm_secondary.elidedText(text, Qt.TextElideMode.ElideRight,
                                          int(rect.width() - 2 * CHIP_PAD)),
        )

    def _paint_progress(self, painter: QPainter, row: ActivityRow,
                        left: float, top: float, width: float) -> None:
        """The inline bar: a 3 px fill over a 1 px track, exactly as Fluent's."""
        painter.setPen(Qt.PenStyle.NoPen)
        track_top = top + (BAR_FILL_H - BAR_TRACK_H) / 2.0
        painter.setBrush(QColor(theme.T(_TOKEN_TRACK, on=self._surface)))
        painter.drawRoundedRect(
            QRectF(left, track_top, width, float(BAR_TRACK_H)),
            RADII["progress_track"], RADII["progress_track"])
        fraction = 0.0 if row.progress < 0.0 else min(1.0, row.progress)
        if fraction <= 0.0:
            return
        colour = (theme.T(_TOKEN_CRITICAL, on=self._surface)
                  if row.state is ActivityState.ERROR else theme.accent())
        painter.setBrush(QColor(colour))
        painter.drawRoundedRect(
            QRectF(left, top, width * fraction, float(BAR_FILL_H)),
            RADII["progress_fill"], RADII["progress_fill"])

    def _paint_status(self, painter: QPainter, rect: QRectF, row: ActivityRow,
                      dpr: float) -> None:
        key = icons.GLYPH_FOR_FILE_STATE[row.file_state]
        pixmap = self._glyph(key, ROW_STATUS,
                             status_colour(row.file_state, surface=self._surface),
                             dpr)
        painter.drawPixmap(
            int(rect.right() - ROW_INSET - ROW_STATUS),
            int(rect.center().y() - ROW_STATUS / 2.0),
            pixmap,
        )


# ═════════════════════════════════════════════════════════════════════════════
# ActivityListView
# ═════════════════════════════════════════════════════════════════════════════

#: A size hint here depends on the row alone.
_NO_OPTION = QStyleOptionViewItem()
#: The keys that move through a list. Each one brings the current row into view.
_MOVE_KEYS = frozenset({
    Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End,
    Qt.Key.Key_PageUp, Qt.Key.Key_PageDown,
})
#: What acts on the current row, and must not act on one that is not highlighted.
_ACT_KEYS = frozenset({
    Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space,
    Qt.Key.Key_Left, Qt.Key.Key_Right,
})
#: Up to this many changed rows are checked one by one for a new height.
_FEW_ROWS = 32


class ActivityListView(QListView):
    """A `QListView` wired the way the activity delegate needs it.

    `setMouseTracking(True)` is not optional — without it the view never sets
    `State_MouseOver` and the delegate's hover pill can never appear.
    `setUniformItemSizes(True)` lets the view skip the per-row `sizeHint`, which
    is the single largest win when the model holds thousands of rows.

    With ``sections=True`` the list takes a model that answers `KIND_ROLE`: rows
    have different heights, and a group opens on a click, Return, Space or the
    arrow keys a tree uses.
    """

    #: Emitted with the index a row was activated on (double-click or Return).
    #: Never for a group, which has :attr:`toggle_requested`.
    row_activated = Signal(object)
    #: A group should open or close.
    toggle_requested = Signal(object)
    #: (index, global position) — a right click, or the Menu key.
    menu_requested = Signal(object, object)
    #: Ctrl+C on a row.
    copy_requested = Signal(object)

    def __init__(self,
                 parent: QWidget | None = None,
                 *,
                 compact: bool = False,
                 surface: Surface = "layer",
                 sections: bool = False) -> None:
        """
        Args:
            compact: Use the 48 px single-line row.
            surface: "layer" inside the Activity Center flyout, "base" on a page.
            sections: The model has headers and groups.
        """
        super().__init__(parent)
        self.setObjectName(OBJ.ACTIVITY_LIST)
        self.setFrameShape(QListView.Shape.NoFrame)
        self.setMouseTracking(True)
        self.setUniformItemSizes(not sections)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self._delegate = ActivityDelegate(self, compact=compact, surface=surface)
        self.setItemDelegate(self._delegate)
        self._sections = bool(sections)
        self._double_click = False
        self._key_press = False
        self._spare = 0
        self.activated.connect(self._on_activated)
        self.clicked.connect(self._on_clicked)

    # ── groups, the menu and the keyboard ────────────────────────────────
    def _on_activated(self, index: QModelIndex) -> None:
        if kind_of(index) is not RowKind.GROUP:
            self.row_activated.emit(index)
        elif self._key_press:
            # Not for the mouse: `clicked` has that, and on a desktop that
            # activates on a single click both arrive for the same one.
            self.toggle_requested.emit(index)

    def _on_clicked(self, index: QModelIndex) -> None:
        # The second click of a double one would close what the first opened.
        if kind_of(index) is RowKind.GROUP and not self._double_click:
            self.toggle_requested.emit(index)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self._double_click = False
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        self._double_click = True
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        index = before = self.currentIndex()
        kind = kind_of(index)
        copy = event.matches(QKeySequence.StandardKey.Copy)
        if (copy or event.key() in _ACT_KEYS) and not self._is_chosen(index):
            event.ignore()
            return
        if copy:
            self.copy_requested.emit(index)
            return
        if kind is RowKind.GROUP:
            expanded = bool(index.data(EXPANDED_ROLE))
            if (event.key() == Qt.Key.Key_Space
                    or event.key() == Qt.Key.Key_Right and not expanded
                    or event.key() == Qt.Key.Key_Left and expanded):
                self.toggle_requested.emit(index)
                return
        elif kind is RowKind.MEMBER and event.key() == Qt.Key.Key_Left:
            row = index.row()
            while kind_of(index) is RowKind.MEMBER and row > 0:
                row -= 1
                index = index.siblingAtRow(row)
            self.setCurrentIndex(index)
            return
        before = QPersistentModelIndex(before)
        self._key_press = True
        try:
            super().keyPressEvent(event)
        finally:
            self._key_press = False
        index = self.currentIndex()
        if not self._sections or (index == before
                                  and event.key() not in _MOVE_KEYS):
            return
        self.scrollTo(index)
        # The keys step over a header, which would leave the first one just out
        # of sight above the first row.
        above = index.siblingAtRow(index.row() - 1)
        if kind_of(above) is RowKind.HEADER:
            self.scrollTo(above)

    def _is_chosen(self, index: QModelIndex) -> bool:
        """True for a row the user can see is selected. When the current row goes
        away Qt makes a neighbour current, which nobody chose."""
        return index.isValid() and self.selectionModel().isSelected(index)

    def moveCursor(self, action: QAbstractItemView.CursorAction,
                   modifiers: Qt.KeyboardModifier) -> QModelIndex:
        """Home, End and the page keys, stepping over headers.

        Qt aims Home at the first row, and a page key at whatever is a page away.
        When that is a header, which cannot be current, the key does nothing.
        """
        Move = QAbstractItemView.CursorAction
        current, model = self.currentIndex(), self.model()
        step = {Move.MoveHome: 1, Move.MoveEnd: -1,
                Move.MovePageUp: -1, Move.MovePageDown: 1}.get(action)
        if not self._sections or model is None or step is None:
            return super().moveCursor(action, modifiers)
        rows = range(model.rowCount())[::step]
        if action in (Move.MoveHome, Move.MoveEnd) or not current.isValid():
            return next((index for index in (model.index(row, 0) for row in rows)
                         if kind_of(index) is not RowKind.HEADER), current)
        box = self.visualRect(current)
        page = self.viewport().height() - box.height()
        target = current
        for row in range(current.row() + step, model.rowCount() if step > 0 else -1,
                         step):
            index = model.index(row, 0)
            if kind_of(index) is RowKind.HEADER:
                continue
            if target != current and abs(
                    self.visualRect(index).top() - box.top()) > page:
                break
            target = index
        return target

    def focusInEvent(self, event: QFocusEvent) -> None:
        """Show where the keyboard is when it was the keyboard that came here.

        Qt makes the first row current without selecting it, which paints nothing
        and makes the first press of Down skip that row.
        """
        fresh = not self.currentIndex().isValid()
        super().focusInEvent(event)
        if event.reason() in (Qt.FocusReason.TabFocusReason,
                              Qt.FocusReason.BacktabFocusReason):
            if not self.selectionModel().hasSelection():
                self.setCurrentIndex(self.currentIndex())
        elif fresh and self.selectionModel() is not None:
            self.selectionModel().clearCurrentIndex()

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        if event.reason() == QContextMenuEvent.Reason.Mouse:
            index, where = self.indexAt(event.pos()), event.globalPos()
        else:
            index = self.currentIndex()
            if not self._is_chosen(index):
                index = QModelIndex()
            self.scrollTo(index)
            box = self.visualRect(index)
            where = self.viewport().mapToGlobal(
                QPoint(box.left() + ROW_INSET + ROW_ICON, box.center().y()))
        if index.isValid() and kind_of(index) is not RowKind.HEADER:
            self.menu_requested.emit(index, where)
        event.accept()

    # ── measuring ────────────────────────────────────────────────────────
    def dataChanged(self, first: QModelIndex, last: QModelIndex,
                    roles: Sequence[int] = ()) -> None:
        """Repaint, and lay the list out again only when a height has changed.

        `QListView` lays every row out again on any change. With sections that
        asks each one for its height, far too much for a percentage that moves
        several times a second.
        """
        if self.uniformItemSizes() or last.row() - first.row() > _FEW_ROWS or any(
                self.visualRect(index).height()
                != self._delegate.sizeHint(_NO_OPTION, index).height()
                for index in map(first.siblingAtRow,
                                 range(first.row(), last.row() + 1))):
            super().dataChanged(first, last, list(roles))
        else:
            QAbstractItemView.dataChanged(self, first, last, list(roles))

    def fitted_height(self, room: int) -> int:
        """The height that shows every row, or as many whole ones as `room` holds.

        Never ends on a header: a title with nothing under it looks cut off.
        """
        return self._fit(room)[0]

    def overflows(self, room: int) -> bool:
        """True when the rows need more than `room`."""
        return self._fit(room)[1]

    def _fit(self, room: int) -> tuple[int, bool]:
        """-> (height of the whole rows that fit, whether some do not)."""
        model = self.model()
        height = best = 0
        for row in range(model.rowCount() if model is not None else 0):
            index = model.index(row, 0)
            height += self._delegate.sizeHint(_NO_OPTION, index).height()
            if height > room:
                return best, True
            if kind_of(index) is not RowKind.HEADER:
                best = height
        return best, False

    def set_spare(self, height: int) -> None:
        """Leave this much empty under the last row in view."""
        if height != self._spare:
            self._spare = height
            self.setViewportMargins(0, 0, 0, height)

    def delegate(self) -> ActivityDelegate:
        """The row delegate, for a caller that wants to reconfigure it."""
        return self._delegate

    def set_compact(self, compact: bool) -> None:
        """Switch the whole list between the 56 px and 48 px row."""
        self._delegate.set_compact(compact)
        self.scheduleDelayedItemsLayout()

    def refresh_theme(self) -> None:
        self._delegate.refresh_theme()
        self.viewport().update()


__all__ = [
    "ROW_H", "ROW_H_COMPACT", "ROW_INSET", "ROW_ICON", "ROW_ICON_GAP", "ROW_STATUS",
    "ROW_PILL_INSET", "SELECTION_BAR_W", "SELECTION_BAR_H", "SELECTION_BAR_R",
    "LINE_GAP", "BAR_GAP", "BAR_FILL_H", "BAR_TRACK_H", "CHIP_PAD", "CHIP_GAP",
    "SUBTITLE_SEPARATOR", "TREE_ROW_H", "TREE_INDICATOR", "CHECK_GLYPH",
    "CHEVRON_GLYPH", "ROLE_PRIMARY", "ROLE_SECONDARY", "ROW_ROLE", "PATH_ROLE",
    "KIND_ROLE", "EXPANDED_ROLE", "RowKind", "KIND_H",
    "SECTION_H", "FEED_ICON", "MEMBER_ICON", "MEMBER_INDENT", "CHEVRON",
    "STATUS_TOKEN", "FILE_STATE_FOR_ACTIVITY", "status_colour", "kind_of",
    "ActivityRow", "ActivityDelegate", "ActivityListView", "TriStateItem",
    "FolderTree", "rel_path_of",
]
