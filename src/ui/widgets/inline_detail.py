"""Expand beneath an existing table row without changing business row indices."""
from PyQt5 import sip
from PyQt5.QtCore import QEvent, QObject, QRect
from PyQt5.QtWidgets import QAbstractItemView, QStyledItemDelegate, QStyleOptionViewItem


class DetailDelegate(QStyledItemDelegate):
    def __init__(self, expansion):
        super().__init__(expansion)
        self.expansion = expansion

    def _option(self, option, index):
        if index.row() == self.expansion.row:
            option = QStyleOptionViewItem(option)
            rect = QRect(option.rect)
            rect.setHeight(self.expansion.original - 1)
            option.rect = rect
        return option

    def paint(self, painter, option, index):
        super().paint(painter, self._option(option, index), index)

    def updateEditorGeometry(self, editor, option, index):
        super().updateEditorGeometry(editor, self._option(option, index), index)


class InlineDetail(QObject):
    def __init__(self, table, panel):
        super().__init__(table)
        self.table, self.panel = table, panel
        self.row = -1
        panel.setParent(table.viewport())
        panel.hide()
        table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        table.setItemDelegate(DetailDelegate(self))
        table.verticalScrollBar().valueChanged.connect(self.position)
        table.viewport().installEventFilter(self)
        table.model().modelAboutToBeReset.connect(self.close)
        table.model().rowsAboutToBeRemoved.connect(self.close)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Resize:
            self.position()
        return False

    def position(self):
        if self.row >= 0 and not sip.isdeleted(self.panel) and not sip.isdeleted(self.table):
            y = self.table.rowViewportPosition(self.row) + self.original
            self.panel.setGeometry(0, y, self.table.viewport().width(), self.height - 1)

    def open(self, row, height, reveal=True):
        self.close()
        self.row = row
        self.original = self.table.rowHeight(row)
        self.height = height
        self.table.setRowHeight(row, self.original + height)
        if reveal:
            bar = self.table.verticalScrollBar()
            top = self.table.rowViewportPosition(row)
            overflow = top + self.original + height - self.table.viewport().height()
            bar.setValue(bar.value() + min(top, max(0, overflow)))
        self.position()
        self.panel.show()
        self.panel.raise_()

    def close(self):
        if self.row >= 0:
            row, self.row = self.row, -1
            # A model reset can arrive while the table is being destroyed,
            # after Qt has already deleted the viewport and its child panel.
            if not sip.isdeleted(self.panel):
                self.panel.hide()
            if not sip.isdeleted(self.table):
                self.table.setRowHeight(row, self.original)
