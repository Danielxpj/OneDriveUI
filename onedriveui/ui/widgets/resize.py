"""What to resize and move a frameless window by.

A window without a titlebar has no border either, so nothing on screen can be
dragged to resize it. :class:`ResizeEdges` lays eight thin, invisible widgets over
a window's edges and corners. A press hands the drag to the compositor, which is
the only one that may resize or move a window on Wayland. :class:`DragFrame` does
the same for moving.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QRect, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QFrame, QWidget

__all__ = ["DragFrame", "ResizeEdges", "EDGE", "CORNER"]

#: How thick an edge is, and how long the side of a corner. An edge stays thin:
#: it lies over the content, and a scroll bar may be right next to it.
EDGE = 5
CORNER = 12

_L, _T = Qt.Edge.LeftEdge, Qt.Edge.TopEdge
_R, _B = Qt.Edge.RightEdge, Qt.Edge.BottomEdge
#: The corners last, so that they lie over the edges.
_CURSORS: tuple[tuple[Qt.Edge, Qt.CursorShape], ...] = (
    (_L, Qt.CursorShape.SizeHorCursor), (_R, Qt.CursorShape.SizeHorCursor),
    (_T, Qt.CursorShape.SizeVerCursor), (_B, Qt.CursorShape.SizeVerCursor),
    (_L | _T, Qt.CursorShape.SizeFDiagCursor),
    (_R | _B, Qt.CursorShape.SizeFDiagCursor),
    (_R | _T, Qt.CursorShape.SizeBDiagCursor),
    (_L | _B, Qt.CursorShape.SizeBDiagCursor),
)


class DragFrame(QFrame):
    """A frame that moves its window, as a titlebar does.

    Labels in it pass the press on; buttons keep theirs.
    """

    def mousePressEvent(self, event: QMouseEvent) -> None:
        handle = self.window().windowHandle()
        if event.button() == Qt.MouseButton.LeftButton and handle is not None:
            handle.startSystemMove()
            event.accept()
            return
        super().mousePressEvent(event)


class _Edge(QWidget):
    """One edge or corner. It paints nothing."""

    def __init__(self, window: QWidget, edges: Qt.Edge,
                 cursor: Qt.CursorShape) -> None:
        super().__init__(window)
        self.edges = edges
        self.setCursor(cursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        handle = self.window().windowHandle()
        if event.button() == Qt.MouseButton.LeftButton and handle is not None:
            handle.startSystemResize(self.edges)
        event.accept()

    def place(self, area: QRect) -> None:
        sideways = bool(self.edges & (_L | _R))
        upright = bool(self.edges & (_T | _B))
        size = CORNER if sideways and upright else EDGE
        where = QRect(area)
        if self.edges & _L:
            where.setWidth(size)
        elif self.edges & _R:
            where.setLeft(area.right() - size + 1)
        if self.edges & _T:
            where.setHeight(size)
        elif self.edges & _B:
            where.setTop(area.bottom() - size + 1)
        self.setGeometry(where)


class ResizeEdges(QObject):
    """The edges of one window. They follow its size and stay on top.

    Args:
        window: A top-level window, with its content already in place.
    """

    def __init__(self, window: QWidget) -> None:
        super().__init__(window)
        self._window = window
        self._edges = tuple(_Edge(window, edges, cursor)
                            for edges, cursor in _CURSORS)
        self._place()
        window.installEventFilter(self)

    def widgets(self) -> tuple[QWidget, ...]:
        return self._edges

    def _place(self) -> None:
        for edge in self._edges:
            edge.place(self._window.rect())
            edge.raise_()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Resize:
            self._place()
        return False
