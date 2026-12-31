from PyQt5.QtCore import QEvent, QPoint, QSortFilterProxyModel, Qt
from PyQt5.QtWidgets import QComboBox, QFrame, QLabel, QLineEdit, QListView, QVBoxLayout

from .desktop_style import SEARCHABLE_COMBO_POPUP, use_theme


class SearchableComboBox(QComboBox):
    def __init__(self, item_name):
        super().__init__()
        self.setToolTip(f"展开后输入{item_name}筛选")

        # Windows 的 Qt.Popup 不会取得输入法焦点，搜索面板需要可激活的窗口。
        self._popup = QFrame(self, Qt.Tool | Qt.FramelessWindowHint)
        self._popup.setObjectName("searchableComboPopup")
        self._popup.setFrameShape(QFrame.StyledPanel)
        self._popup.setAutoFillBackground(True)
        self._popup.setAttribute(Qt.WA_TranslucentBackground)
        layout = QVBoxLayout(self._popup)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        self._search = QLineEdit()
        self._search.setPlaceholderText(f"输入{item_name}筛选")
        self._search.setClearButtonEnabled(True)
        layout.addWidget(self._search)

        self._filtered = QSortFilterProxyModel(self)
        self._filtered.setSourceModel(self.model())
        self._filtered.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self._results = QListView()
        self._results.setModel(self._filtered)
        self._results.setEditTriggers(QListView.NoEditTriggers)
        self._results.setFocusPolicy(Qt.NoFocus)
        layout.addWidget(self._results, 1)
        self._no_results = QLabel("没有匹配的结果")
        self._no_results.setAlignment(Qt.AlignCenter)
        layout.addWidget(self._no_results, 1)

        self._search.textChanged.connect(self._filter)
        self._search.returnPressed.connect(lambda: self._select(self._results.currentIndex()))
        self._results.clicked.connect(self._select)
        self._popup.installEventFilter(self)
        self._search.installEventFilter(self)
        use_theme(self._popup, SEARCHABLE_COMBO_POPUP)

    def showPopup(self):
        self._search.clear()
        self._filter("")
        selected = self._filtered.mapFromSource(self.model().index(self.currentIndex(), 0))
        if selected.isValid():
            self._results.setCurrentIndex(selected)

        bounds = self.screen().availableGeometry()
        origin = self.mapToGlobal(QPoint(0, 0))
        width = min(self.width(), bounds.width())
        below = bounds.bottom() + 1 - origin.y() - self.height()
        above = origin.y() - bounds.top()
        open_above = below < 260 and above > below
        height = min(260, above if open_above else below)
        x = min(max(origin.x(), bounds.left()), bounds.right() + 1 - width)
        y = origin.y() - height if open_above else origin.y() + self.height()
        self._popup.setGeometry(x, y, width, height)
        self._popup.show()
        self._popup.activateWindow()
        self._results.scrollTo(self._results.currentIndex())
        self._search.setFocus(Qt.PopupFocusReason)

    def hidePopup(self):
        self._popup.hide()
        super().hidePopup()

    def eventFilter(self, watched, event):
        if watched is self._popup and event.type() == QEvent.WindowDeactivate:
            self.hidePopup()
        if watched is self._search and event.type() == QEvent.KeyPress:
            if event.key() == Qt.Key_Escape:
                self._dismiss_popup()
                return True
            if event.key() in (Qt.Key_Down, Qt.Key_Up):
                step = 1 if event.key() == Qt.Key_Down else -1
                row = self._results.currentIndex().row() + step
                index = self._filtered.index(row, 0)
                if index.isValid():
                    self._results.setCurrentIndex(index)
                    self._results.scrollTo(index)
                return True
        return super().eventFilter(watched, event)

    def _dismiss_popup(self):
        self.hidePopup()
        self.window().activateWindow()
        self.setFocus(Qt.PopupFocusReason)

    def _filter(self, text):
        self._filtered.setFilterFixedString(text.strip())
        has_results = self._filtered.rowCount() > 0
        self._results.setVisible(has_results)
        self._no_results.setVisible(not has_results)
        self._results.setCurrentIndex(self._filtered.index(0, 0))

    def _select(self, index):
        if index.isValid():
            self.setCurrentIndex(self._filtered.mapToSource(index).row())
            self._dismiss_popup()
