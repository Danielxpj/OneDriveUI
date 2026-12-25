"""What surrounds a feed: the filter bar above it and the text shown when it is empty.

Labels are passed in by the caller, like everywhere else in the kit.
"""

from __future__ import annotations

from typing import Sequence

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QAbstractButton, QButtonGroup, QHBoxLayout, QLabel, QVBoxLayout, QWidget,
)

from onedriveui.ui import fonts, icons, qss, theme
from onedriveui.ui.theme import METRICS, PROP, RADII, SPACING
from onedriveui.ui.widgets.containers import ramp_label
from onedriveui.ui.widgets.controls import (
    ThemeAware, focus_ring_bounds, glyph_pixmap, paint_focus_ring,
)

__all__ = ["FilterBar", "EmptyState", "TAB_PAD"]

#: Beside a tab's label. A caller that wants the first LABEL on its content edge
#: starts the bar this much further out.
TAB_PAD: int = SPACING["s"]

_ROLE_LABEL = "body"
_ROLE_COUNT = "caption"
_ROLE_TITLE = "body_strong"
_ROLE_SECONDARY = "secondary"
_TOKEN_TEXT = "TextFillColorPrimary"
_TOKEN_TEXT2 = "TextFillColorSecondary"
_TOKEN_HOVER = "SubtleFillColorSecondary"
_TOKEN_CRITICAL = "SystemFillColorCritical"
_TOKEN_CRITICAL_BG = "SystemFillColorCriticalBackground"


class _FilterTab(ThemeAware, QAbstractButton):
    """One choice: its label, an optional count, and the bar under the chosen one."""

    HEIGHT: int = METRICS["button_h"]

    def __init__(self, label: str, parent: QWidget) -> None:
        super().__init__(parent)
        self._count = 0
        self.setText(label)
        self.setAccessibleName(label)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        # By Tab only, so a mouse click never leaves a focus ring behind.
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setFixedHeight(self.HEIGHT)
        self._install_theme_hook()

    def count(self) -> int:
        return self._count

    def set_count(self, count: int) -> None:
        if count == self._count:
            return
        self._count = max(0, int(count))
        self.setAccessibleName(f"{self.text()} {self._count}" if self._count
                               else self.text())
        self.updateGeometry()
        self.update()

    def _count_width(self) -> float:
        if not self._count:
            return 0.0
        height = float(fonts.line_height(_ROLE_COUNT))
        text = fonts.metrics(_ROLE_COUNT).horizontalAdvance(str(self._count))
        return max(height, text + 2 * SPACING["xs"])

    def sizeHint(self) -> QSize:
        width = fonts.metrics(_ROLE_LABEL).horizontalAdvance(self.text())
        if self._count:
            width += SPACING["xs"] + self._count_width()
        return QSize(int(width + 0.999) + 2 * TAB_PAD, self.HEIGHT)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect())
        painter.setPen(Qt.PenStyle.NoPen)
        if self.underMouse() and not self.isChecked():
            painter.setBrush(QColor(theme.T(_TOKEN_HOVER, on="layer")))
            painter.drawRoundedRect(rect, RADII["control"], RADII["control"])

        middle = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        label_w = fonts.metrics(_ROLE_LABEL).horizontalAdvance(self.text())
        painter.setFont(fonts.font(_ROLE_LABEL))
        painter.setPen(QColor(theme.T(
            _TOKEN_TEXT if self.isChecked() else _TOKEN_TEXT2, on="layer")))
        painter.drawText(rect.adjusted(TAB_PAD, 0, 0, 0), middle, self.text())

        if self._count:
            height = float(fonts.line_height(_ROLE_COUNT))
            pill = QRectF(TAB_PAD + label_w + SPACING["xs"],
                          (rect.height() - height) / 2.0,
                          self._count_width(), height)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(theme.T(_TOKEN_CRITICAL_BG, on="layer")))
            painter.drawRoundedRect(pill, height / 2.0, height / 2.0)
            painter.setFont(fonts.font(_ROLE_COUNT))
            painter.setPen(QColor(theme.T(_TOKEN_CRITICAL, on="layer")))
            painter.drawText(pill, int(Qt.AlignmentFlag.AlignCenter),
                             str(self._count))

        if self.isChecked():
            # The nav pane's 3 x 16 indicator, lying down.
            width = float(METRICS["nav_indicator_h"])
            height = float(METRICS["nav_indicator_w"])
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(theme.accent()))
            painter.drawRoundedRect(
                QRectF((rect.width() - width) / 2.0, rect.height() - height,
                       width, height), height / 2.0, height / 2.0)
        if self.hasFocus():
            paint_focus_ring(painter, focus_ring_bounds(rect), RADII["control"])
        painter.end()


class FilterBar(QWidget):
    """One choice out of a few, in a row. The arrow keys move between them."""

    #: Emitted with the key of the newly chosen filter.
    changed = Signal(str)

    def __init__(self, choices: Sequence[tuple[str, str]],
                 parent: QWidget | None = None) -> None:
        """
        Args:
            choices: (key, label) pairs. The first one starts out chosen.
        """
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._tabs: dict[str, _FilterTab] = {}
        for key, label in choices:
            tab = _FilterTab(label, self)
            self._tabs[str(key)] = tab
            self._group.addButton(tab)
            row.addWidget(tab)
            tab.setChecked(len(self._tabs) == 1)
            tab.toggled.connect(
                lambda on, k=str(key): self.changed.emit(k) if on else None)
        row.addStretch(1)

    def value(self) -> str:
        """The key of the chosen filter."""
        return next(key for key, tab in self._tabs.items() if tab.isChecked())

    def set_value(self, key: str) -> None:
        self._tabs[str(key)].setChecked(True)

    def set_count(self, key: str, count: int) -> None:
        """Show how many there are of one kind. 0 shows nothing."""
        self._tabs[str(key)].set_count(count)

    def count(self, key: str) -> int:
        return self._tabs[str(key)].count()


class EmptyState(ThemeAware, QWidget):
    """A glyph, a title and one line of detail, in the middle of an empty list."""

    GLYPH: int = SPACING["xxxl"]

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._glyph_key = ""
        self._glyph = QLabel(self)
        self._title = ramp_label("", self, role=_ROLE_TITLE)
        self._detail = QLabel("", self)
        qss.set_property(self._detail, PROP.TYPE, _ROLE_COUNT)
        qss.set_property(self._detail, PROP.ROLE, _ROLE_SECONDARY)
        self._detail.setWordWrap(True)

        column = QVBoxLayout(self)
        column.setContentsMargins(SPACING["xxxl"], SPACING["l"],
                                  SPACING["xxxl"], SPACING["l"])
        column.setSpacing(SPACING["xs"])
        column.addStretch(1)
        for label in (self._glyph, self._title, self._detail):
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            column.addWidget(label)
        column.insertSpacing(2, SPACING["s"])
        column.addStretch(1)
        self._install_theme_hook()

    def set_content(self, glyph_key: str, title: str, detail: str) -> None:
        """
        Args:
            glyph_key: A key of `icons.GLYPHS`.
        """
        icons.glyph_stem(glyph_key)         # raises KeyError on an unknown key
        self._glyph_key = glyph_key
        self._title.setText(title)
        self._detail.setText(detail)
        self.refresh_theme()

    def title(self) -> str:
        return self._title.text()

    def detail(self) -> str:
        return self._detail.text()

    def refresh_theme(self) -> None:
        if self._glyph_key:
            self._glyph.setPixmap(glyph_pixmap(
                self._glyph_key, self.GLYPH, theme.T(_TOKEN_TEXT2, on="layer"),
                self.devicePixelRatioF()))
