"""The Activity Center's feed: search, filters, the list, and each row's menu.

This is the part of the window that is about files. It decides nothing about the
world: opening, revealing and copying are signals that `ui/activity_center.py`
answers, so every action still leaves through the one route that window has.

The list changes several times a second while the user reads it. The model hands
over the smallest edits it can; what is left to do here is to keep the row the
user is looking at where it is, and the row they selected selected.
"""

from __future__ import annotations

from PySide6.QtCore import (
    QItemSelectionModel, QModelIndex, QPoint, Qt, QTimer, Signal, Slot,
)
from PySide6.QtGui import (
    QHideEvent, QKeySequence, QResizeEvent, QShortcut, QShowEvent,
)
from PySide6.QtWidgets import QFrame, QHBoxLayout, QMenu, QVBoxLayout, QWidget

from onedriveui.models import (
    ActivityFilter, ActivityVerb, RecoveryAction, RowKind,
)
from onedriveui.strings import ACTION_LABEL, ACTIVITY, t
from onedriveui.ui.activity_model import ROLE_EXPANDED, ROLE_KEY, ActivityModel
from onedriveui.ui.theme import METRICS, OBJ, SPACING
from onedriveui.ui.widgets.chrome import SearchBox
from onedriveui.ui.widgets.controls import popup_menu
from onedriveui.ui.widgets.feed import TAB_PAD, EmptyState, FilterBar
from onedriveui.ui.widgets.lists import ROW_INSET, ActivityListView

__all__ = ["ActivityFeedView", "EMPTY_GLYPH"]

#: What an empty list shows above its text, by filter.
EMPTY_GLYPH: dict[ActivityFilter, str] = {
    ActivityFilter.ALL:       "history",
    ActivityFilter.UPLOADS:   "cloud_upload",
    ActivityFilter.DOWNLOADS: "cloud_download",
    ActivityFilter.PROBLEMS:  "check",
}
_GLYPH_NO_MATCH = "search"

#: How often a feed left open checks whether the day has changed.
_CLOCK_MS = 60_000
#: How many files of a group come into view when it opens.
_PEEK_ROWS = 3


class ActivityFeedView(QWidget):
    """Search box, filters and list over one :class:`ActivityModel`."""

    #: An item was activated. Carries its `QModelIndex`; a group opens instead.
    row_activated = Signal(object)
    #: Open this file. Every path here is relative to the sync folder.
    open_requested = Signal(str)
    #: Show this file in its folder, or open this folder. "" is the sync folder.
    reveal_requested = Signal(str)
    copy_requested = Signal(str)
    #: Transfer this file again; True when it was the download that failed.
    retry_requested = Signal(str, bool)
    #: Leave this item out of the folder on this device.
    stop_syncing_requested = Signal(str)
    #: Open OneDrive's recycle bin, where a deleted item is.
    recycle_bin_requested = Signal()

    #: The search box, the gap, the filters, and the line under them.
    TOOLBAR_H: int = METRICS["textbox_h"] + SPACING["xs"] + METRICS["button_h"] + 1
    #: Room an empty state needs to be read without being squeezed.
    EMPTY_H: int = 5 * SPACING["xxxl"]

    def __init__(self, model: ActivityModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._model = model
        self._query = model.query()
        self._anchors: list[tuple[str, int]] = []
        self._selected: tuple[str, str] | None = None
        self._issues = 0

        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)

        toolbar = QWidget(self)
        toolbar.setFixedHeight(self.TOOLBAR_H - 1)
        bar = QVBoxLayout(toolbar)
        # The first filter's label, not its hover box, belongs on the content edge.
        bar.setContentsMargins(ROW_INSET - TAB_PAD, 0, ROW_INSET - TAB_PAD, 0)
        bar.setSpacing(SPACING["xs"])
        self._search = SearchBox(toolbar, placeholder=ACTIVITY.SEARCH,
                                 clear_tooltip=ACTIVITY.CLEAR_SEARCH)
        self._search.setAccessibleName(ACTIVITY.SEARCH)
        self._search.textChanged.connect(model.set_search)      # debounced there
        inset = QHBoxLayout()
        inset.setContentsMargins(TAB_PAD, 0, TAB_PAD, 0)
        inset.addWidget(self._search)
        bar.addLayout(inset)
        self._filters = FilterBar(
            [(str(kind), ACTIVITY.FILTER[str(kind)]) for kind in ActivityFilter],
            toolbar)
        self._filters.setAccessibleName(ACTIVITY.FILTERS)
        self._filters.changed.connect(
            lambda key: model.set_filter(ActivityFilter(key)))
        bar.addWidget(self._filters)
        column.addWidget(toolbar)
        line = QFrame(self)
        line.setObjectName(OBJ.DIVIDER)
        line.setFixedHeight(1)
        column.addWidget(line)

        self._list = ActivityListView(self, surface="layer", sections=True)
        self._list.setAccessibleName(ACTIVITY.LIST)
        self._list.setModel(model)
        self._list.row_activated.connect(self.row_activated.emit)
        self._list.toggle_requested.connect(self._toggle)
        self._list.menu_requested.connect(self._show_menu)
        self._list.copy_requested.connect(self._copy)
        self._list.verticalScrollBar().valueChanged.connect(self._read_ahead)
        self._list.verticalScrollBar().valueChanged.connect(self._trim)
        column.addWidget(self._list, 1)

        self._empty = EmptyState(self)
        column.addWidget(self._empty, 1)

        model.about_to_update.connect(self._remember)
        model.updated.connect(self._restore)
        model.updated.connect(self._trim)
        # Queued: the model is still in the middle of its own update.
        model.updated.connect(self._read_ahead, Qt.ConnectionType.QueuedConnection)
        model.problems_changed.connect(self._show_problem_count)
        self._show_problem_count(model.problem_count())

        find = QShortcut(QKeySequence(QKeySequence.StandardKey.Find), self)
        find.setContext(Qt.ShortcutContext.WindowShortcut)
        find.activated.connect(self.focus_search)
        self._clock = QTimer(self)
        self._clock.setInterval(_CLOCK_MS)
        self._clock.timeout.connect(model.refresh_times)
        self._show_empty()

    # ── reads ────────────────────────────────────────────────────────────
    def list_view(self) -> ActivityListView:
        return self._list

    def search_box(self) -> SearchBox:
        return self._search

    def filter_bar(self) -> FilterBar:
        return self._filters

    def empty_state(self) -> EmptyState:
        return self._empty

    def height_for(self, room: int) -> int:
        """The height that suits the rows, at most `room`: whole rows only.

        All of `room` while the rows leave space and older ones are still being
        read. A page of history can collapse into one row, and the window does not
        grow by itself once it is open.
        """
        inner = room - self.TOOLBAR_H
        if self._model.has_older() and not self._list.overflows(inner):
            return room
        rows = self._list.fitted_height(inner)
        return self.TOOLBAR_H + max(rows, 0 if self._model.rowCount()
                                    else self.EMPTY_H)

    # ── commands ─────────────────────────────────────────────────────────
    def focus_list(self) -> None:
        self._list.setFocus(Qt.FocusReason.OtherFocusReason)

    @Slot()
    def focus_search(self) -> None:
        self._search.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self._search.selectAll()

    def clear_search(self) -> bool:
        """Empty the search box. False when it was empty already."""
        if not self._search.text():
            return False
        self._search.clear()
        return True

    def show_problems(self) -> None:
        """Narrow the feed to what still needs attention."""
        self.clear_search()
        self._filters.set_value(str(ActivityFilter.PROBLEMS))

    def set_issue_count(self, count: int) -> None:
        """How many sync issues are open. One need not come from a transfer, and
        then an empty list of problems must not say that there are none."""
        if count != self._issues:
            self._issues = count
            self._show_empty()

    def refresh_theme(self) -> None:
        self._list.refresh_theme()
        self._empty.refresh_theme()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._clock.start()

    def hideEvent(self, event: QHideEvent) -> None:
        self._clock.stop()
        super().hideEvent(event)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._trim()
        # A taller list may show all its rows, and then no scrolling asks for more.
        # Later, because the list itself has not been laid out yet.
        QTimer.singleShot(0, self, self._read_ahead)

    # ── keeping still while the rows change ──────────────────────────────
    def _list_room(self) -> int:
        """What the list may take up. Not asked of the list, which is laid out
        only after this widget has been."""
        return self.height() - self.TOOLBAR_H

    @Slot()
    def _trim(self, _value: int = 0) -> None:
        """End on a whole row while the list is at its top.

        A banner or a new section changes how many rows fit while the window is
        open. The space left over stays empty, because the window sits on the
        bottom edge of the screen and must not move under the pointer. Scrolling
        takes that space back.
        """
        room, spare = self._list_room(), 0
        if (self._list.verticalScrollBar().value() == 0
                and self._list.overflows(room)):
            spare = room - self._list.fitted_height(room)
        self._list.set_spare(spare if spare < room else 0)

    @Slot()
    def _remember(self) -> None:
        """Note the rows in view and the selected one, before they move."""
        current = self._list.currentIndex()
        self._selected = None
        if current.isValid() and self._list.selectionModel().isSelected(current):
            # Only a transfer turns into another row, the one for its result.
            live = self._model.kind_at(current.row()) is RowKind.LIVE
            self._selected = (current.data(ROLE_KEY),
                              self._model.path_at(current.row()) if live else "")
        self._anchors = []
        # At the very top the user is watching what comes in, not a given row.
        if not self.isVisible() or self._list.verticalScrollBar().value() == 0:
            return
        bottom = self._list.viewport().height()
        index = self._list.indexAt(QPoint(ROW_INSET, 0))
        while index.isValid():
            top = self._list.visualRect(index).top()
            if top >= bottom:
                break
            self._anchors.append((index.data(ROLE_KEY), top))
            index = index.siblingAtRow(index.row() + 1)

    @Slot()
    def _restore(self) -> None:
        """Put the first row that is still there back where it was."""
        self._show_empty()
        if self._model.query() != self._query:
            self._query = self._model.query()
            self._list.selectionModel().clear()
            self._list.scrollToTop()
            return
        self._restore_selection()
        for key, top in self._anchors:
            row = self._model.index_of(key)
            if row < 0:
                continue
            bar = self._list.verticalScrollBar()
            now = self._list.visualRect(self._model.index(row, 0)).top()
            bar.setValue(bar.value() + now - top)
            break

    def _restore_selection(self) -> None:
        if self._selected is None:
            return
        key, path = self._selected
        row = self._model.index_of(key)
        if row < 0 and path:
            row = self._model.row_of_path(path)
        if row < 0:
            # The current row too: Qt has moved it to a neighbour.
            self._list.selectionModel().clear()
            return
        index = self._model.index(row, 0)
        if index != self._list.currentIndex() or not (
                self._list.selectionModel().isSelected(index)):
            follow = self._list.hasAutoScroll()
            self._list.setAutoScroll(False)
            self._list.selectionModel().setCurrentIndex(
                index, QItemSelectionModel.SelectionFlag.ClearAndSelect)
            self._list.setAutoScroll(follow)

    @Slot()
    def _read_ahead(self, _value: int = 0) -> None:
        """Ask for older history a screen before the user gets to the end."""
        bar = self._list.verticalScrollBar()
        if (self.isVisible()
                and bar.maximum() - bar.value() < self._list.viewport().height()
                and self._model.canFetchMore(QModelIndex())):
            self._model.fetchMore(QModelIndex())

    def _show_empty(self) -> None:
        title, detail = self._model.empty_text()
        if title:
            query = self._model.query()
            if (self._issues and not query.search
                    and query.filter is ActivityFilter.PROBLEMS):
                title, detail = ACTIVITY.OTHER_ISSUES
            self._empty.set_content(_GLYPH_NO_MATCH if query.search
                                    else EMPTY_GLYPH[query.filter], title, detail)
        self._list.setVisible(not title)
        self._empty.setVisible(bool(title))

    @Slot(int)
    def _show_problem_count(self, count: int) -> None:
        self._filters.set_count(str(ActivityFilter.PROBLEMS), count)

    # ── rows ─────────────────────────────────────────────────────────────
    @Slot(object)
    def _toggle(self, index: QModelIndex) -> None:
        self._toggle_row(index.row())

    def _toggle_row(self, row: int) -> None:
        """Open or close a group, and show the first files of one that opens."""
        model = self._model
        if not model.toggle(row) or not model.index(row, 0).data(ROLE_EXPANDED):
            return
        last = row + min(_PEEK_ROWS, len(model.members_at(row)))
        below = (self._list.visualRect(model.index(last, 0)).bottom() + 1
                 - self._list_room())
        above = self._list.visualRect(model.index(row, 0)).top()
        if min(below, above) > 0:
            bar = self._list.verticalScrollBar()
            bar.setValue(bar.value() + min(below, above))

    @Slot(object)
    def _copy(self, index: QModelIndex) -> None:
        self.copy_requested.emit(self._model.path_at(index.row()))

    @Slot(object, object)
    def _show_menu(self, index: QModelIndex, where: QPoint) -> None:
        self.menu_for(index.row()).popup(where)

    def menu_for(self, row: int) -> QMenu:
        """What can be done with a row.

        "View online" is missing on purpose: no service knows a file's own web
        address, so it stays in the footer, where it opens the whole OneDrive.
        """
        model = self._model
        kind, path = model.kind_at(row), model.path_at(row)
        members = model.members_at(row)
        menu = popup_menu(self)

        def add(label: str, slot, shortcut: QKeySequence | None = None):
            action = menu.addAction(label)
            action.triggered.connect(lambda _checked=False: slot())
            if shortcut is not None:
                action.setShortcut(shortcut)
            return action

        if kind is RowKind.GROUP:
            key = model.keys()[row]
            opened = model.index(row, 0).data(ROLE_EXPANDED)
            label = (ACTIVITY.COLLAPSE if opened
                     else t(ACTIVITY.EXPAND, n=len(members)))
            # By key: the rows may have moved by the time it is chosen.
            add(label, lambda: self._toggle_row(model.index_of(key)))
            menu.addSeparator()

        event = members[0] if members else model.event_at(row)
        if kind is RowKind.PROBLEM and event is not None:
            failed_download = event.direction == "down"
            add(ACTION_LABEL[RecoveryAction.RETRY],
                lambda: self.retry_requested.emit(path, failed_download))
            add(ACTION_LABEL[RecoveryAction.STOP_SYNCING_ITEM],
                lambda: self.stop_syncing_requested.emit(path))
            menu.addSeparator()
        is_folder = (event is not None and event.is_dir
                     or bool(members) and path != (event.rel_path or event.name))
        gone = event is not None and event.verb is ActivityVerb.DELETED
        if gone and not is_folder:
            add(ACTIVITY.OPEN_FOLDER,
                lambda: self.reveal_requested.emit(path.rpartition("/")[0]))
            add(ACTIVITY.RESTORE, self.recycle_bin_requested.emit)
        elif is_folder:
            add(ACTIVITY.OPEN_FOLDER, lambda: self.reveal_requested.emit(path))
        else:
            add(ACTION_LABEL[RecoveryAction.OPEN_FILE],
                lambda: self.open_requested.emit(path))
            add(ACTION_LABEL[RecoveryAction.SHOW_IN_FOLDER],
                lambda: self.reveal_requested.emit(path))
        menu.addSeparator()
        add(ACTIVITY.COPY_PATH, lambda: self.copy_requested.emit(path),
            QKeySequence(QKeySequence.StandardKey.Copy))
        return menu
