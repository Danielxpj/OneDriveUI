"""The tri-state folder tree behind "Choose folders".

One verified trap shapes this module.

  * **`Qt.ItemIsAutoTristate` only rolls state UP.** Qt recomputes a parent from
    its children, but never pushes a parent's new state down, so selective sync
    needs the other direction written by hand — and `setCheckState()` re-emits
    `itemChanged`, so the propagation must be behind a re-entrancy guard or the
    first click recurses through the whole tree.

`lists` re-exports every public name here, so this module must never import it.
"""

from __future__ import annotations

from typing import Iterable, Iterator

from PySide6.QtCore import (
    QModelIndex, QPersistentModelIndex, QRectF, QSize, Qt, Signal,
)
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QStyle, QStyleOptionViewItem, QStyledItemDelegate,
    QTreeWidget, QTreeWidgetItem, QWidget,
)

from onedriveui.bus import BUS
from onedriveui.ui import icons, motion, theme
from onedriveui.ui.theme import METRICS, RADII, SPACING
from onedriveui.ui.widgets.containers import glyph_pixmap

#: A `TriStateItem`'s remote-relative path, stored as item data so it survives a
#: round trip through Qt even when the Python wrapper does not.
PATH_ROLE: int = int(Qt.ItemDataRole.UserRole) + 2

#: `TreeViewItem` minimum height, and the 20 px check indicator inside it.
TREE_ROW_H: int = METRICS["button_h"]           # 32
TREE_INDICATOR: int = SPACING["xl"]             # 20
CHECK_GLYPH: int = SPACING["m"]                 # 12
#: The expand chevron, at WinUI's `Expander` glyph size.
CHEVRON_GLYPH: int = SPACING["m"]               # 12

_GLYPH_CHECK = "checkmark"
_GLYPH_BRANCH_OPEN = "chevron_down"
_GLYPH_BRANCH_SHUT = "chevron_right"
for _key in (_GLYPH_CHECK, _GLYPH_BRANCH_OPEN, _GLYPH_BRANCH_SHUT):
    icons.glyph_stem(_key)                  # raises KeyError on an unknown key
del _key

_TOKEN_TEXT2 = "TextFillColorSecondary"
_TOKEN_TEXT_OFF = "TextFillColorDisabled"


# ═════════════════════════════════════════════════════════════════════════════
# The tri-state folder tree
# ═════════════════════════════════════════════════════════════════════════════

class TriStateItem(QTreeWidgetItem):
    """One folder in the selective-sync tree.

    The remote-relative path is kept in item **data**, not on the Python object,
    so `FolderTree` can read it back off whatever wrapper Qt hands it.
    """

    def __init__(self,
                 text: str = "",
                 *,
                 rel_path: str = "",
                 size_text: str = "") -> None:
        """
        Args:
            text: The folder's display name.
            rel_path: Its path relative to the sync root, used to build filters.
            size_text: An optional right-hand column, formatted by the caller
                (`units.human_bytes()` lives outside the widget kit).
        """
        super().__init__([text, size_text])
        # ItemIsUserCheckable but NOT ItemIsUserTristate: the user may tick and
        # untick a folder, never set "partially" by hand — a partial state is
        # always a statement about the children. ItemIsAutoTristate is left off
        # too; see `FolderTree` for the measurement that made that the right
        # call.
        self.setFlags(self.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        self.setData(0, PATH_ROLE, rel_path)
        self.setCheckState(0, Qt.CheckState.Unchecked)

    def rel_path(self) -> str:
        """The path this folder maps to, relative to the sync root."""
        return str(self.data(0, PATH_ROLE) or "")

    def set_rel_path(self, rel_path: str) -> None:
        self.setData(0, PATH_ROLE, rel_path)

    def size_text(self) -> str:
        return self.text(1)

    def set_size_text(self, text: str) -> None:
        """Set the right-hand size column. The caller formats the number."""
        self.setText(1, text)

    def state(self) -> Qt.CheckState:
        """This folder's check state."""
        return self.checkState(0)


def rel_path_of(item: QTreeWidgetItem) -> str:
    """The stored path of any tree item, `TriStateItem` or not."""
    return str(item.data(0, PATH_ROLE) or "")


class _CheckGlyphDelegate(QStyledItemDelegate):
    """Overlays the Fluent checkmark on a tree's own check indicator.

    QSS can fill and round an indicator but cannot put a glyph inside one
    without an `image: url(...)` — a path on disk, which the SVG-rendering icon
    registry deliberately never produces. So Qt paints the item (background,
    indicator box, expander arrow, text) and this draws the tick or the
    indeterminate dash on top, at the rect the style itself reports. Hit-testing
    stays entirely Qt's, which is what keeps a click on the box toggling the
    right row.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pixmaps: dict[tuple[str, int, str], QPixmap] = {}
        BUS.theme_changed.connect(self._on_theme_changed)

    def _on_theme_changed(self, _dark: bool, _accent: str) -> None:
        self.refresh_theme()

    def refresh_theme(self) -> None:
        self._pixmaps.clear()
        parent = self.parent()
        if isinstance(parent, QAbstractItemView):
            parent.viewport().update()

    def _glyph(self, key: str, size: int, colour: str, dpr: float) -> QPixmap:
        cache_key = (key, size, colour)
        pixmap = self._pixmaps.get(cache_key)
        if pixmap is None:
            pixmap = glyph_pixmap(key, size, colour, dpr)
            self._pixmaps[cache_key] = pixmap
        return pixmap

    def branch_glyph(self, key: str, colour: str, dpr: float) -> QPixmap:
        """A cached branch chevron, for `FolderTree.drawBranches`."""
        return self._glyph(key, CHEVRON_GLYPH, colour, dpr)

    def sizeHint(self,
                 option: QStyleOptionViewItem,
                 index: QModelIndex | QPersistentModelIndex) -> QSize:
        """Keep Qt's natural width — a tree column has to size to it — and pin
        the height to WinUI's `TreeViewItem` minimum."""
        hint = super().sizeHint(option, index)
        return QSize(hint.width(), max(hint.height(), TREE_ROW_H))

    def paint(self,
              painter: QPainter,
              option: QStyleOptionViewItem,
              index: QModelIndex | QPersistentModelIndex) -> None:
        super().paint(painter, option, index)
        if index.column() != 0:
            return
        raw = index.data(Qt.ItemDataRole.CheckStateRole)
        if raw is None:
            return
        # `data()` hands back a PLAIN INT for CheckStateRole, and PySide6's
        # `Qt.CheckState` is not an IntEnum — `2 == Qt.CheckState.Checked` is
        # False (verified), which would silently draw the indeterminate dash on
        # every ticked row. Coerce before comparing.
        try:
            state = Qt.CheckState(raw)
        except ValueError:                        # pragma: no cover - defensive
            return
        if state == Qt.CheckState.Unchecked:
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        widget = opt.widget
        style = widget.style() if widget is not None else None
        if style is None:
            return
        box = QRectF(style.subElementRect(
            QStyle.SubElement.SE_ItemViewItemCheckIndicator, opt, widget))
        if box.isEmpty():
            return
        enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
        colour = (theme.accent("text") if enabled
                  else theme.T(_TOKEN_TEXT_OFF))
        dpr = painter.device().devicePixelRatioF() if painter.device() else 1.0
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        if state == Qt.CheckState.Checked:
            pixmap = self._glyph(_GLYPH_CHECK, CHECK_GLYPH, colour, dpr)
            painter.drawPixmap(int(box.center().x() - CHECK_GLYPH / 2.0),
                               int(box.center().y() - CHECK_GLYPH / 2.0),
                               pixmap)
        else:
            dash = QRectF(0.0, 0.0, float(SPACING["s"]), float(SPACING["xxs"]))
            dash.moveCenter(box.center())
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(colour))
            painter.drawRoundedRect(dash, RADII["progress_track"],
                                    RADII["progress_track"])
        painter.restore()


class FolderTree(QTreeWidget):
    """The selective-sync tree, with propagation in **both** directions.

    `Qt.ItemIsAutoTristate` would give the upward half for free, and this class
    deliberately does **not** use it. Measured: Qt's own parent recompute runs
    *after* `QTreeModel::setData` has already emitted the child's
    `itemChanged`, so it arrives as a second **top-level** signal that the
    re-entrancy guard has already been lifted for. One user click then produced
    two propagations and reported the *parent* as the thing the user toggled.
    Owning both directions here makes a click cost exactly one walk and name
    exactly one folder.

    The downward half has to be written in any case, and because
    `setCheckState()` re-emits `itemChanged`, writing it without a re-entrancy
    guard makes the first click walk the tree once per node it touches.

    A partially checked parent is never forced onto its children: "some of these
    are selected" is not a state a leaf can be in.
    """

    #: Emitted for the item the **user** changed — never for the cascade —
    #: as (rel_path, `Qt.CheckState` value).
    folder_toggled = Signal(str, int)
    #: Emitted once after any propagation settles, for a live "N folders, X GB"
    #: summary line.
    selection_changed = Signal()

    def __init__(self,
                 parent: QWidget | None = None,
                 *,
                 size_column: bool = False) -> None:
        """
        Args:
            size_column: Show the second, right-aligned column of folder sizes.
        """
        super().__init__(parent)
        self._guard = False
        self._propagations = 0
        self._changes = 0
        self.setHeaderHidden(True)
        self.setColumnCount(2 if size_column else 1)
        self.setUniformRowHeights(True)
        self.setAnimated(not motion.reduced_motion())
        self.setExpandsOnDoubleClick(True)
        self.setFrameShape(QTreeWidget.Shape.NoFrame)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        if size_column:
            header = self.header()
            header.setStretchLastSection(False)
            header.setSectionResizeMode(0, header.ResizeMode.Stretch)
            header.setSectionResizeMode(1, header.ResizeMode.ResizeToContents)
        self._delegate = _CheckGlyphDelegate(self)
        self.setItemDelegate(self._delegate)
        self.setStyleSheet(self.indicator_qss())
        self.itemChanged.connect(self._on_item_changed)

    # ── styling ──────────────────────────────────────────────────────────
    @staticmethod
    def indicator_qss(*, dark: bool | None = None) -> str:
        """The tree's own check-indicator rules, as a **widget** stylesheet.

        `theme.stylesheet()` styles `QCheckBox::indicator` but has no rule for
        `QTreeView::indicator`, and adding one is not this package's to make —
        the sheet is frozen. Without a rule the indicator falls through to the
        base style and paints a filled square in Qt's default palette, which
        reads as a black box on a Fluent surface.

        A widget stylesheet is the contained fix: it is merged with the
        application sheet, it is scoped to this one tree, and it costs a single
        repolish of the tree's subtree when it is set. The recipe below is the
        same one the frozen `QCheckBox::indicator` rules use, so the tree's
        boxes and a `FluentCheckBox` cannot drift apart.

        Args:
            dark: Force a theme; None asks the live one.

        Returns:
            A QSS fragment for `QTreeView.setStyleSheet()`.
        """
        def t(token: str) -> str:
            return theme.T(token, dark=dark)

        radius = RADII["control"]
        accent = theme.accent("rest", dark=dark)
        accent_hover = theme.accent("hover", dark=dark)
        return (
            f"QTreeView::indicator {{\n"
            f"  width: {TREE_INDICATOR}px; height: {TREE_INDICATOR}px;\n"
            f"}}\n"
            f"QTreeView::indicator:unchecked {{\n"
            f"  background: {t('ControlAltFillColorSecondary')};\n"
            f"  border: 1px solid {t('ControlStrongStrokeColorDefault')};\n"
            f"  border-radius: {radius}px;\n"
            f"}}\n"
            f"QTreeView::indicator:unchecked:hover {{\n"
            f"  background: {t('ControlAltFillColorTertiary')};\n"
            f"}}\n"
            f"QTreeView::indicator:checked, QTreeView::indicator:indeterminate {{\n"
            f"  background: {accent}; border: 1px solid {accent};\n"
            f"  border-radius: {radius}px;\n"
            f"}}\n"
            f"QTreeView::indicator:checked:hover,\n"
            f"QTreeView::indicator:indeterminate:hover {{\n"
            f"  background: {accent_hover}; border: 1px solid {accent_hover};\n"
            f"}}\n"
            f"QTreeView::indicator:disabled {{\n"
            f"  background: {t('ControlFillColorDisabled')};\n"
            f"  border: 1px solid {t('ControlStrongFillColorDisabled')};\n"
            f"}}\n"
        )

    def delegate(self) -> _CheckGlyphDelegate:
        """The delegate that overlays the checkmark glyph."""
        return self._delegate

    def drawBranches(self, painter: QPainter, rect, index) -> None:
        """Draw the expand chevron ourselves.

        The frozen sheet's `QTreeView::branch { background: transparent }` rule
        also removes the *arrow*, and QSS can only put one back with an
        `image: url(...)` — a file path, which the SVG icon registry does not
        produce. Without this a collapsed folder shows nothing to click, and
        "Choose folders" becomes undiscoverable.
        """
        if not self.model().hasChildren(index):
            return
        key = (_GLYPH_BRANCH_OPEN if self.isExpanded(index)
               else _GLYPH_BRANCH_SHUT)
        colour = theme.T(_TOKEN_TEXT2 if self.isEnabled() else _TOKEN_TEXT_OFF)
        pixmap = self._delegate.branch_glyph(key, colour,
                                             self.devicePixelRatioF())
        cell = QRectF(float(rect.right() - self.indentation()), float(rect.top()),
                      float(self.indentation()), float(rect.height()))
        painter.drawPixmap(int(cell.center().x() - CHEVRON_GLYPH / 2.0),
                           int(cell.center().y() - CHEVRON_GLYPH / 2.0), pixmap)

    def refresh_theme(self) -> None:
        """Rebuild the indicator sheet and the glyph cache for a new theme."""
        self.setStyleSheet(self.indicator_qss())
        self._delegate.refresh_theme()
        self.viewport().update()

    # ── building ─────────────────────────────────────────────────────────
    def add_folder(self,
                   name: str,
                   parent: QTreeWidgetItem | None = None,
                   *,
                   rel_path: str = "",
                   checked: Qt.CheckState = Qt.CheckState.Checked,
                   size_text: str = "") -> TriStateItem:
        """Add one folder and settle the tree around it.

        Args:
            name: The display name.
            parent: The parent folder, or None for a top-level one.
            rel_path: The path relative to the sync root.
            checked: The folder's initial state.
            size_text: The right-hand column, already formatted.

        Returns:
            The new :class:`TriStateItem`.
        """
        item = TriStateItem(name, rel_path=rel_path, size_text=size_text)
        previous = self._guard
        self._guard = True
        try:
            if parent is None:
                self.addTopLevelItem(item)
            else:
                parent.addChild(item)
            item.setCheckState(0, Qt.CheckState(checked))
            self._push_down(item, item.checkState(0))
            self._pull_up(item.parent())
        finally:
            self._guard = previous
        return item

    def top_level_items(self) -> tuple[QTreeWidgetItem, ...]:
        """Every root folder, in order."""
        return tuple(self.topLevelItem(i) for i in range(self.topLevelItemCount()))

    def walk(self, item: QTreeWidgetItem | None = None) -> Iterator[QTreeWidgetItem]:
        """Depth-first over every item, parents before children."""
        if item is None:
            for root in self.top_level_items():
                yield root
                yield from self.walk(root)
            return
        for index in range(item.childCount()):
            child = item.child(index)
            yield child
            yield from self.walk(child)

    # ── the stored selection ─────────────────────────────────────────────
    @staticmethod
    def stored_state(rel_path: str, stored: Iterable[str]) -> Qt.CheckState:
        """The state a folder should open in, given the stored exclusions.

        Args:
            rel_path: The folder.
            stored: Every stored exclusion, at any depth.

        Returns:
            Unchecked when the folder itself is excluded, partially checked when
            only something beneath it is, checked otherwise.
        """
        paths = {path.strip("/") for path in stored}
        if rel_path in paths:
            return Qt.CheckState.Unchecked
        if any(path.startswith(f"{rel_path}/") for path in paths):
            return Qt.CheckState.PartiallyChecked
        return Qt.CheckState.Checked

    def _keeps(self, path: str, states: dict[str, Qt.CheckState]) -> bool:
        """Does a stored exclusion this tree does not show survive a save?

        Its nearest shown ancestor decides. Such a folder opens unchecked or
        partial, so fully checked can only mean the user checked it, and
        checking a folder re-selects everything beneath it. With no shown
        ancestor, nothing the user did here can have been about it.
        """
        parent = path.rpartition("/")[0]
        while parent:
            if parent in states:
                return states[parent] != Qt.CheckState.Checked
            parent = parent.rpartition("/")[0]
        return True

    # ── propagation ──────────────────────────────────────────────────────
    def excluded(self, stored: Iterable[str] = ()) -> list[str]:
        """The folders the user has unticked, as sync-root-relative paths.

        The tree could be populated and could report *changes*, but nothing
        could read the resulting selection out of it — so "Choose folders"
        had no way to tell anyone what the user had chosen, and applied the
        selection that was already stored instead.

        Only fully-unchecked folders are returned. A partially checked parent
        means "some of these are excluded", and excluding the parent would
        exclude the children the user deliberately kept.

        Args:
            stored: The exclusions already stored. The ones this tree does not
                show are carried over, unless the user checked a folder above
                them — see :meth:`_keeps`.

        Returns:
            Relative paths, in tree order, then the carried-over ones.
        """
        states = self.states()
        unticked = [path for path, state in states.items()
                    if path and state == Qt.CheckState.Unchecked]
        hidden = [path for path in (raw.strip("/") for raw in stored)
                  if path and path not in states and self._keeps(path, states)]
        return unticked + hidden

    def is_updating(self) -> bool:
        """True while a propagation is running; the guard's own state."""
        return self._guard

    def propagation_count(self) -> int:
        """How many propagations have actually run. A user click costs one."""
        return self._propagations

    def change_count(self) -> int:
        """How many `itemChanged` signals were seen, cascade included.

        Together with :meth:`propagation_count` this is the evidence that the
        guard works: one click produces many changes and exactly one walk.
        """
        return self._changes

    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        self._changes += 1
        if column != 0 or self._guard:
            return
        self._propagate(item, notify=True)

    def _propagate(self, item: QTreeWidgetItem, *, notify: bool) -> None:
        """Push the item's state down and roll the ancestors back up, once."""
        self._guard = True
        self._propagations += 1
        try:
            state = item.checkState(0)
            self._push_down(item, state)
            self._pull_up(item.parent())
        finally:
            self._guard = False
        if notify:
            # `Qt.CheckState` is a real Python enum here — `int()` on it raises,
            # `.value` is the wire-compatible integer the signal declares.
            self.folder_toggled.emit(rel_path_of(item), item.checkState(0).value)
        self.selection_changed.emit()

    def _push_down(self, item: QTreeWidgetItem, state: Qt.CheckState) -> None:
        """Force every descendant to `state`.

        `PartiallyChecked` is never pushed: a leaf cannot be "partly selected",
        and forcing it would destroy the child states the partial is describing.
        """
        if state == Qt.CheckState.PartiallyChecked:
            return
        for index in range(item.childCount()):
            child = item.child(index)
            if child.checkState(0) != state:
                child.setCheckState(0, state)
            self._push_down(child, state)

    def _pull_up(self, item: QTreeWidgetItem | None) -> None:
        """Recompute every ancestor from its children, root-ward."""
        while item is not None:
            total = item.childCount()
            if total == 0:
                item = item.parent()
                continue
            checked = 0
            partial = False
            for index in range(total):
                child_state = item.child(index).checkState(0)
                if child_state == Qt.CheckState.Checked:
                    checked += 1
                elif child_state == Qt.CheckState.PartiallyChecked:
                    partial = True
            if partial or 0 < checked < total:
                new_state = Qt.CheckState.PartiallyChecked
            elif checked == total:
                new_state = Qt.CheckState.Checked
            else:
                new_state = Qt.CheckState.Unchecked
            if item.checkState(0) != new_state:
                item.setCheckState(0, new_state)
            item = item.parent()

    # ── programmatic changes ─────────────────────────────────────────────
    def set_state(self,
                  item: QTreeWidgetItem,
                  state: Qt.CheckState,
                  *,
                  silent: bool = True) -> None:
        """Set one folder's state and run the same both-direction propagation.

        Args:
            item: The folder to change.
            state: Its new state.
            silent: Do not emit :attr:`folder_toggled`. This is the default
                because a programmatic change is the UI reflecting a stored
                fact, and restoring a saved selection must not look like the
                user ticking forty folders.
        """
        previous = self._guard
        self._guard = True
        try:
            item.setCheckState(0, Qt.CheckState(state))
        finally:
            self._guard = previous
        self._propagate(item, notify=not silent)

    def set_all(self, state: Qt.CheckState) -> None:
        """Set every folder in the tree, in one propagation."""
        self._guard = True
        self._propagations += 1
        try:
            for root in self.top_level_items():
                root.setCheckState(0, Qt.CheckState(state))
                self._push_down(root, Qt.CheckState(state))
        finally:
            self._guard = False
        self.selection_changed.emit()

    # ── reading back ─────────────────────────────────────────────────────
    def states(self) -> dict[str, Qt.CheckState]:
        """Every folder's path mapped to its state."""
        return {rel_path_of(item): item.checkState(0) for item in self.walk()}

    def checked_paths(self) -> tuple[str, ...]:
        """Every fully checked folder, in tree order."""
        return tuple(rel_path_of(item) for item in self.walk()
                     if item.checkState(0) == Qt.CheckState.Checked)

    def partial_paths(self) -> tuple[str, ...]:
        """Every partially checked folder — the ancestors a filter must keep."""
        return tuple(rel_path_of(item) for item in self.walk()
                     if item.checkState(0) == Qt.CheckState.PartiallyChecked)

    def top_checked_paths(self) -> tuple[str, ...]:
        """The shallowest fully checked folders.

        A checked folder under a checked folder is redundant in an rclone
        filter, so this is the minimal set of subtrees to include.
        """
        out: list[str] = []
        for item in self.walk():
            if item.checkState(0) != Qt.CheckState.Checked:
                continue
            parent = item.parent()
            if parent is not None and parent.checkState(0) == Qt.CheckState.Checked:
                continue
            out.append(rel_path_of(item))
        return tuple(out)


__all__ = [
    "TREE_ROW_H", "TREE_INDICATOR", "CHECK_GLYPH", "CHEVRON_GLYPH", "PATH_ROLE",
    "TriStateItem", "FolderTree", "rel_path_of",
]
