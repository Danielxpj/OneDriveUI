"""One line per folder that is being uploaded, above the activity feed.

The feed answers "what happened to this file". This answers "is my folder in
OneDrive yet", which with a hundred files in flight the feed cannot.
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from onedriveui import units
from onedriveui.models import SyncState, UploadBatch
from onedriveui.strings import ACTIVITY, t
from onedriveui.ui import fonts
from onedriveui.ui.theme import METRICS, SPACING
from onedriveui.ui.widgets.chrome import StatusGlyph
from onedriveui.ui.widgets.containers import ramp_label
from onedriveui.ui.widgets.indicators import FluentProgressBar

__all__ = ["UploadPanel", "MAX_SHOWN"]

#: More folders than this at once would leave no room for the feed.
MAX_SHOWN = 3


class _Line(QWidget):
    GLYPH = SPACING["l"]

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(SPACING["m"])
        self.glyph = StatusGlyph(self, state=SyncState.SYNCING, size=self.GLYPH)
        side = QVBoxLayout()
        side.setContentsMargins(
            0, max(0, (fonts.line_height("body") - self.GLYPH) // 2), 0, 0)
        side.addWidget(self.glyph)
        side.addStretch(1)
        row.addLayout(side)

        column = QVBoxLayout()
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(SPACING["xxs"])
        top = QHBoxLayout()
        top.setSpacing(SPACING["s"])
        self.name = ramp_label("", self, role="body")
        self.count = ramp_label("", self, role="caption", secondary=True)
        top.addWidget(self.name, 1)
        top.addWidget(self.count, 0, Qt.AlignmentFlag.AlignRight)
        column.addLayout(top)
        self.detail = ramp_label("", self, role="caption", secondary=True)
        column.addWidget(self.detail)
        self.bar = FluentProgressBar(self)
        self.bar.setFixedHeight(METRICS["progress_fill_h"] + 2 * SPACING["xs"])
        column.addWidget(self.bar)
        row.addLayout(column, 1)
        for label in (self.name, self.detail):
            # A long folder name must not push the window wider.
            label.setMinimumWidth(1)

    def show_batch(self, batch: UploadBatch) -> None:
        folder = batch.folder.rpartition("/")[2] or ACTIVITY.ROOT_FOLDER
        self.name.setText(folder)
        self.setToolTip(batch.folder)
        size = units.human_bytes(batch.size)
        state = SyncState.UP_TO_DATE if batch.finished else SyncState.SYNCING
        if self.glyph.state() is not state:
            self.glyph.set_state(state)
        self.bar.setVisible(not batch.finished)
        self.count.setVisible(not batch.finished)
        if batch.finished:
            self.detail.setText(t(ACTIVITY.BATCH_DONE, n=batch.total, size=size))
        else:
            self.count.setText(t(ACTIVITY.BATCH_COUNT, done=batch.done,
                                 total=batch.total))
            self.detail.setText(t(ACTIVITY.BATCH_SIZE, size=size,
                                  done=units.human_bytes(batch.bytes)))
            self.bar.set_value(batch.fraction)
        self.setAccessibleName(" ".join(
            label.text() for label in self.findChildren(QLabel)
            if label.text() and not label.isHidden()))


class UploadPanel(QWidget):
    """The folders on their way up. Takes no room while there are none."""

    def __init__(self, parent: QWidget, *, inset: int) -> None:
        super().__init__(parent)
        column = QVBoxLayout(self)
        column.setContentsMargins(inset, 0, inset, SPACING["m"])
        column.setSpacing(SPACING["s"])
        self._lines = [_Line(self) for _ in range(MAX_SHOWN)]
        for line in self._lines:
            line.setVisible(False)
            column.addWidget(line)
        self.setVisible(False)

    def set_batches(self, batches: Sequence[UploadBatch]) -> None:
        # Those still going first: a finished one is good news, not a task.
        shown = sorted(batches, key=lambda batch: batch.finished)[:MAX_SHOWN]
        for at, line in enumerate(self._lines):
            if at < len(shown):
                line.show_batch(shown[at])
            line.setVisible(at < len(shown))
        self.setVisible(bool(shown))

    def lines(self) -> list[_Line]:
        return [line for line in self._lines if not line.isHidden()]
