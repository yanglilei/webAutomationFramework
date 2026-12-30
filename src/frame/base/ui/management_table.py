"""通用管理列表的查询控件、分页和按记录 ID 勾选。"""

from PyQt5.QtCore import QEvent, QSignalBlocker, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QSpinBox, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
    QHeaderView, QTableWidget, QTableWidgetItem, QWidget,
)

from src.ui.widgets.desktop_style import BORDER, CONTROLS, style_table_filters, use_theme


CHECK_INDICATOR_SIZE = 20
MANAGEMENT_TABLE_STYLE = CONTROLS + f"""
    QTableWidget#managementTable:focus {{ border-color: {BORDER}; }}
    QTableWidget#managementTable::indicator, QCheckBox#selectTablePage::indicator {{
        width: {CHECK_INDICATOR_SIZE}px; height: {CHECK_INDICATOR_SIZE}px;
    }}
    QWidget#managementRowActions QPushButton {{ padding: 2px 6px; }}
"""


def add_filter_buttons(layout, fields, query, reset):
    query_button = QPushButton("查询")
    query_button.setAutoDefault(False)
    query_button.clicked.connect(query)
    reset_button = QPushButton("重置")
    reset_button.setAutoDefault(False)
    reset_button.clicked.connect(reset)
    layout.addWidget(query_button)
    layout.addWidget(reset_button)
    fields = tuple(fields)
    style_table_filters(fields, query_button)
    style_table_filters((), reset_button)
    for field in fields:
        if isinstance(field, QLineEdit):
            field.returnPressed.connect(query)
    return query_button


def page_count(total, size):
    return max(1, (total + size - 1) // size)


class TablePagination(QHBoxLayout):
    page_requested = pyqtSignal(int)
    size_requested = pyqtSignal(int)

    def __init__(self, unit="条"):
        super().__init__()
        self.unit = unit
        self.total = QLabel()
        self.total.setProperty("muted", "true")
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.status.hide()
        self.addWidget(self.total)
        self.addWidget(self.status, 1)
        self.retry = QPushButton("重试")
        self.retry.setAutoDefault(False)
        self.retry.hide()
        self.retry.clicked.connect(self._retry)
        self.retry_action = None
        self.addWidget(self.retry)
        self.addStretch()
        self.addWidget(QLabel("每页"))
        self.page_size = QComboBox()
        self.page_size.setAccessibleName("每页条数")
        for size in (10, 20, 30, 50, 100):
            self.page_size.addItem(str(size), size)
        self.page_size.currentIndexChanged.connect(
            lambda _: self.size_requested.emit(self.page_size.currentData())
        )
        self.addWidget(self.page_size)
        self.previous = self._add_button("上一页", -1)
        self.page_input = QSpinBox()
        self.page_input.setKeyboardTracking(False)
        self.page_input.setAccessibleName("跳转页码")
        self.page_input.setToolTip("输入页码后按回车跳转")
        self.page_input.valueChanged.connect(self.page_requested)
        self.addWidget(QLabel("第"))
        self.addWidget(self.page_input)
        self.pages = QLabel()
        self.addWidget(self.pages)
        self.next = self._add_button("下一页", 1)
        self.update_page(1, 10, 0)

    def _add_button(self, text, delta):
        button = QPushButton(text)
        button.setAutoDefault(False)
        button.clicked.connect(lambda: self.page_requested.emit(self.page + delta))
        self.addWidget(button)
        return button

    def update_page(self, page, size, total):
        self.page = page
        pages = page_count(total, size)
        with QSignalBlocker(self.page_input), QSignalBlocker(self.page_size):
            self.page_input.setRange(1, pages)
            self.page_input.setValue(page)
            self.page_size.setCurrentIndex(self.page_size.findData(size))
        self.page_input.setEnabled(pages > 1)
        self.total.setText(f"共 {total} {self.unit}")
        self.pages.setText(f"/ {pages} 页")
        self.previous.setEnabled(page > 1)
        self.next.setEnabled(page < pages)

    def set_status(self, text, retry=None):
        self.status.setText(text)
        self.status.setVisible(bool(text))
        self.retry_action = retry
        self.retry.setVisible(retry is not None)

    def _retry(self):
        if self.retry_action is not None:
            self.retry_action()


class _CheckDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        if index.data(Qt.CheckStateRole) is None:
            return super().paint(painter, option, index)
        check = QStyleOptionViewItem(option)
        self.initStyleOption(check, index)
        style = check.widget.style()
        style.drawPrimitive(QStyle.PE_PanelItemViewItem, check, painter, check.widget)
        check.rect = style.subElementRect(QStyle.SE_ItemViewItemCheckIndicator, check, check.widget)
        check.rect.moveCenter(option.rect.center())
        check.state &= ~(QStyle.State_On | QStyle.State_Off | QStyle.State_NoChange)
        check.state |= QStyle.State_On if check.checkState == Qt.Checked else QStyle.State_Off
        style.drawPrimitive(QStyle.PE_IndicatorItemViewItemCheck, check, painter, check.widget)

    def editorEvent(self, event, model, option, index):
        event_type = event.type()
        if event_type not in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.MouseButtonDblClick):
            return super().editorEvent(event, model, option, index)
        flags = index.flags()
        if (event.button() != Qt.LeftButton or not option.rect.contains(event.pos())
                or not (flags & Qt.ItemIsEnabled and flags & Qt.ItemIsUserCheckable)):
            return False
        if event_type == QEvent.MouseButtonRelease:
            state = Qt.Unchecked if index.data(Qt.CheckStateRole) == Qt.Checked else Qt.Checked
            return model.setData(index, state, Qt.CheckStateRole)
        return True


class ManagementTable(QTableWidget):
    checks_changed = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.checked_keys = set()
        self.setObjectName("managementTable")
        self.setItemDelegateForColumn(0, _CheckDelegate(self))
        self.setSelectionMode(QAbstractItemView.NoSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setAlternatingRowColors(True)
        self.setWordWrap(False)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(32)
        header = self.horizontalHeader()
        header.setMinimumSectionSize(32)
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(False)
        self.select_page = QCheckBox(header.viewport())
        self.select_page.setObjectName("selectTablePage")
        self.select_page.setAccessibleName("全选当前页")
        self.select_page.setToolTip("勾选或取消勾选当前页")
        self.select_page.setTristate(True)
        self.select_page.setFixedSize(CHECK_INDICATOR_SIZE + 2, CHECK_INDICATOR_SIZE + 2)
        self.select_page.clicked.connect(self.toggle_page)
        header.geometriesChanged.connect(self.position_page_check)
        header.sectionResized.connect(self.position_page_check)
        self.horizontalScrollBar().valueChanged.connect(self.position_page_check)
        self.itemChanged.connect(self._item_changed)
        use_theme(self, MANAGEMENT_TABLE_STYLE)
        self.update_page_check()

    def set_columns(self, labels):
        self.setColumnCount(len(labels))
        self.setHorizontalHeaderLabels(labels)
        self.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
        self.setColumnWidth(0, 40)
        self.setColumnWidth(self.columnCount() - 1, 108)
        self.position_page_check()

    def add_row_actions(self, row, *, view=None):
        cell = QWidget()
        cell.setObjectName("managementRowActions")
        actions = QHBoxLayout(cell)
        actions.setContentsMargins(3, 1, 3, 1)
        actions.setSpacing(4)
        target = self if view is None else view
        target.setIndexWidget(self.model().index(row, self.columnCount() - 1), cell)
        return actions

    def position_page_check(self):
        header = self.horizontalHeader()
        if not header.count():
            return
        position = header.sectionViewportPosition(0)
        width = header.sectionSize(0)
        box = self.select_page
        box.move(position + (width - box.width()) // 2, (header.height() - box.height()) // 2)

    def add_row_check(self, row, key):
        item = QTableWidgetItem()
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
        item.setData(Qt.UserRole, key)
        item.setCheckState(Qt.Checked if key in self.checked_keys else Qt.Unchecked)
        with QSignalBlocker(self):
            self.setItem(row, 0, item)

    def key_at(self, row):
        item = self.item(row, 0)
        return item.data(Qt.UserRole) if item else None

    def page_rows(self):
        for row in range(self.rowCount()):
            key = self.key_at(row)
            if key is not None:
                yield row, key

    def update_page_check(self):
        visible = {key for _, key in self.page_rows()}
        selected = visible & self.checked_keys
        state = Qt.Unchecked
        if selected:
            state = Qt.Checked if selected == visible else Qt.PartiallyChecked
        self.select_page.setEnabled(bool(visible))
        self.select_page.setCheckState(state)
        self.position_page_check()

    def set_checks(self, keys):
        keys = set(keys)
        self.checked_keys.clear()
        self.checked_keys.update(keys)
        with QSignalBlocker(self):
            for row, key in self.page_rows():
                item = self.item(row, 0)
                item.setCheckState(Qt.Checked if key in self.checked_keys else Qt.Unchecked)
        self.update_page_check()
        self.checks_changed.emit()

    def toggle_page(self):
        visible = {key for _, key in self.page_rows()}
        if visible <= self.checked_keys:
            self.set_checks(self.checked_keys - visible)
        else:
            self.set_checks(self.checked_keys | visible)

    def _item_changed(self, item):
        if item.column() != 0:
            return
        key = item.data(Qt.UserRole)
        if key is None:
            return
        if item.checkState() == Qt.Checked:
            self.checked_keys.add(key)
        else:
            self.checked_keys.discard(key)
        self.update_page_check()
        self.checks_changed.emit()


def next_table_sort(order, field):
    return field, order == (field, False)


def show_table_sort(table, column, descending=False):
    header = table.horizontalHeader()
    header.setSortIndicatorShown(column is not None)
    if column is not None:
        header.setSortIndicator(column, Qt.DescendingOrder if descending else Qt.AscendingOrder)
