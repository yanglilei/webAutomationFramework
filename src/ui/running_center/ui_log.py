"""结构化运行日志页。日志详情按行展开，实时记录不会覆盖用户正在查看的位置。"""
from datetime import datetime

from PyQt5.QtCore import QDate, QTimer, Qt
from PyQt5.QtGui import QColor
from src.ui.widgets.inline_detail import InlineDetail
from PyQt5.QtWidgets import (QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit,
                             QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
                             QDateEdit, QHeaderView)

from src.frame.common.qt_log_redirector import qt_logger
from src.ui.widgets.desktop_style import BORDER, CONTROLS, use_theme


class LogPage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        use_theme(self, CONTROLS + f"""
            QFrame#logDetail {{ background: #ffffff; border: 1px solid {BORDER}; border-radius: 8px; }}
        """)
        self._paused = False
        self._paused_at = 0
        self._entries = []
        self._task_id = ""
        self._generation = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 14)
        layout.setSpacing(10)
        heading = QHBoxLayout()
        self.live = QPushButton("实时日志")
        self.archive = QPushButton("历史记录")
        for button in (self.live, self.archive):
            button.setCheckable(True)
            button.setProperty("mode", True)
            heading.addWidget(button)
        self.live.setChecked(True)
        self.live.clicked.connect(self.follow)
        self.archive.clicked.connect(lambda: self.locate(""))
        self.context = QLabel()
        self.context.setProperty("muted", True)
        heading.addWidget(self.context)
        heading.addStretch()
        self.count = QLabel()
        self.count.setProperty("muted", True)
        heading.addWidget(self.count)
        layout.addLayout(heading)
        self.period = QWidget()
        dates = QHBoxLayout(self.period)
        dates.setContentsMargins(0, 0, 0, 0)
        self.start_day = QDateEdit(QDate.currentDate())
        self.end_day = QDateEdit(QDate.currentDate())
        for text, field in (("起始日期", self.start_day), ("结束日期", self.end_day)):
            field.setCalendarPopup(True)
            field.setDisplayFormat("yyyy-MM-dd")
            field.setAccessibleName(text)
            dates.addWidget(QLabel(text))
            dates.addWidget(field)
        apply_dates = QPushButton("按日期查询")
        apply_dates.clicked.connect(lambda: self.locate(self._task_id, dated=True))
        reset_dates = QPushButton("最近记录")
        reset_dates.clicked.connect(lambda: self.locate(self._task_id, keep=True))
        dates.addWidget(apply_dates)
        dates.addWidget(reset_dates)
        dates.addStretch()
        layout.addWidget(self.period)
        self.period.hide()
        filters = QHBoxLayout()
        self.scope = QComboBox()
        self.scope.addItems(["全部级别", "警告及错误", "仅错误"])
        self.scope.setAccessibleName("日志级别")
        self.query = QLineEdit()
        self.query.setPlaceholderText("搜索内容、批次、节点或账号")
        self.query.setAccessibleName("日志搜索")
        self.query.setClearButtonEnabled(True)
        self.pause = QPushButton("暂停滚动")
        self.clear = QPushButton("清空实时列表")
        self.clear.setToolTip("仅清空当前显示，保留本机历史记录")
        self.scope.currentIndexChanged.connect(self.refresh)
        self.query.textChanged.connect(self.refresh)
        self.pause.clicked.connect(self.toggle_pause)
        self.clear.clicked.connect(self.clear_records)
        filters.addWidget(self.scope)
        filters.addWidget(self.query, 1)
        filters.addWidget(self.pause)
        filters.addWidget(self.clear)
        layout.addLayout(filters)
        self.table = QTableWidget(0, 5)
        self.table.setProperty("neutralFocusBorder", True)
        self.table.setAccessibleName("结构化运行日志")
        self.table.setHorizontalHeaderLabels(["时间", "级别", "账号 / 来源", "日志摘要", "详情"])
        self.table.verticalHeader().hide()
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        header = self.table.horizontalHeader()
        self.table.setShowGrid(False)
        self.table.verticalHeader().setDefaultSectionSize(36)
        for col, width in enumerate((94, 94, 122)):
            header.setSectionResizeMode(col, QHeaderView.Fixed)
            self.table.setColumnWidth(col, width)
        header.setSectionResizeMode(3, QHeaderView.Stretch)
        header.setSectionResizeMode(4, QHeaderView.Fixed)
        self.table.setColumnWidth(4, 76)
        self.table.cellClicked.connect(self.toggle_detail)
        layout.addWidget(self.table, 1)
        self.detail = QFrame()
        self.detail.setObjectName("logDetail")
        detail_layout = QVBoxLayout(self.detail)
        detail_layout.setContentsMargins(12, 8, 12, 8)
        self.detail_title = QLabel()
        self.detail_title.setProperty("heading", True)
        self.detail_text = QPlainTextEdit()
        self.detail_text.setReadOnly(True)
        self.detail_text.setMaximumHeight(130)
        detail_layout.addWidget(self.detail_title)
        detail_layout.addWidget(self.detail_text)
        self.detail.hide()
        self.expanded = InlineDetail(self.table, self.detail)
        self.table.verticalScrollBar().valueChanged.connect(self._scrolled)
        self._refreshing = False
        self._visible = []
        self.empty = QLabel("暂无日志  ·  任务启动后会自动显示运行记录", self.table.viewport())
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setProperty("muted", True)
        self.empty.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.table.viewport().installEventFilter(self)
        self.timer = QTimer(self)
        self.timer.setInterval(600)
        self.timer.timeout.connect(self._poll)

    def follow(self):
        self._generation += 1
        self._task_id = ""
        self.live.setChecked(True)
        self.archive.setChecked(False)
        self.period.hide()
        self._paused = False
        self.context.clear()
        self.query.clear()
        self.scope.setCurrentIndex(0)
        self.pause.setText("暂停滚动")
        self.pause.show()
        self.clear.show()
        self.refresh()

    def locate(self, task_id, dated=False, keep=False):
        start = end = None
        if dated:
            first, last = self.start_day.date(), self.end_day.date()
            if first > last:
                self.context.setText("起始日期不能晚于结束日期")
                return
            start = first.startOfDay().toSecsSinceEpoch()
            end = last.addDays(1).startOfDay().toSecsSinceEpoch()
        self.period.show()
        self._generation += 1
        generation = self._generation
        self._task_id = task_id
        self._paused = True
        self.live.setChecked(False)
        self.archive.setChecked(True)
        self.pause.hide()
        self.clear.hide()
        self.context.setText("正在读取本机记录…")
        self._entries = []
        if task_id and not dated and not keep:
            self.query.clear()
            self.scope.setCurrentIndex(0)
        self.refresh()

        def loaded(ok, message, records):
            if self._generation != generation:
                return
            recent = [e for e in qt_logger.records() if (not task_id or e.get("task_id") == task_id)
                      and (not dated or start <= e["created"] < end)]
            if ok:
                last = records[-1]["created"] if records else 0
                self._entries = (records + [e for e in recent if e["created"] > last])[-2000:]
            else:
                self._entries = recent
            caption = ("该账号本轮执行" if task_id else "本机最近记录") if ok else "仅本次运行可用"
            if dated:
                caption = "选定日期" if ok else "选定日期 · 本次运行"
            if self._entries:
                oldest = datetime.fromtimestamp(self._entries[0]["created"]).strftime("%m-%d %H:%M")
                caption += f" · 本页最早 {oldest}"
            self.context.setText(caption)
            self.refresh()

        if qt_logger.history is None:
            loaded(False, "", [])
        else:
            from src.frame.dao.async_db_task_scheduler import AsyncTaskScheduler
            AsyncTaskScheduler().submit_task(qt_logger.history.read, task_id, "", start, end, finished_callback=loaded)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def eventFilter(self, obj, event):
        if event.type() == event.Resize:
            self.empty.setGeometry(obj.rect())
        return False

    def _poll(self):
        if self._paused and self.live.isChecked():
            added = qt_logger.total_records - self._paused_at
            self.pause.setText(f"回到最新 · 新增 {added} 条" if added else "回到最新")
        if not self._paused:
            entries = qt_logger.records()
            if len(entries) != len(self._entries) or (entries and entries[-1] is not self._entries[-1]):
                self.refresh()

    def _scrolled(self, value):
        if not self._refreshing and value < self.table.verticalScrollBar().maximum() and not self._paused:
            self.toggle_pause()

    def clear_records(self):
        qt_logger.clear_records()
        self._paused_at = qt_logger.total_records
        self._entries = []
        self.refresh()

    def toggle_pause(self):
        self._paused = not self._paused
        self._paused_at = qt_logger.total_records
        self.pause.setText("回到最新" if self._paused else "暂停滚动")
        if not self._paused:
            self.refresh()

    def _filtered(self):
        query = self.query.text().strip().casefold()
        level = self.scope.currentIndex()
        entries = self._entries
        result = []
        for entry in entries:
            if level == 1 and entry["level"] not in ("WARNING", "ERROR", "CRITICAL"):
                continue
            if level == 2 and entry["level"] not in ("ERROR", "CRITICAL"):
                continue
            haystack = " ".join(str(entry.get(k, "")) for k in ("message", "logger", "username", "module", "batch", "action", "detail")).casefold()
            if query and query not in haystack:
                continue
            result.append(entry)
        return result

    def refresh(self):
        self._refreshing = True
        if not self._paused:
            self._entries = qt_logger.records()
        self.expanded.close()
        entries = self._filtered()
        previous = self._visible
        self._visible = entries
        self.empty.setText("没有匹配记录，请调整筛选条件" if self._entries else "暂无日志  ·  任务启动后会自动显示运行记录")
        if not entries and self.archive.isChecked():
            self.empty.setText("可查范围内暂无匹配日志，历史记录可能已轮换")
        self.empty.setVisible(not entries)
        self.count.setText(f"显示 {len(entries)} / {len(self._entries)} 条")
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(len(entries))
            for row, entry in enumerate(entries):
                if row < len(previous) and previous[row] is entry:
                    continue
                moment = datetime.fromtimestamp(entry["created"]).strftime("%m-%d %H:%M" if self.archive.isChecked() else "%H:%M:%S")
                source = entry["username"] if entry["username"] != "FRAMEWORK" else entry["module"]
                values = (moment, entry["level"], source, entry["message"].split("\n")[0], "展开")
                for column, value in enumerate(values):
                    item = self.table.item(row, column)
                    if item is None:
                        item = QTableWidgetItem()
                        self.table.setItem(row, column, item)
                    item.setText(value)
                    item.setToolTip(value)
                    if column == 1:
                        item.setForeground(QColor({"ERROR":"#b42318", "CRITICAL":"#b42318",
                                                   "WARNING":"#985300"}.get(value, "#53657a")))
                    if column == 4:
                        item.setForeground(QColor("#185caa"))
            if not self._paused and entries:
                self.table.scrollToBottom()
        finally:
            self.table.setUpdatesEnabled(True)
            self._refreshing = False

    def toggle_detail(self, row, column):
        if row < 0 or row >= len(self._visible):
            return
        if self.expanded.row == row:
            self.expanded.close()
            return
        if not self._paused:
            self.toggle_pause()
        entry = self._visible[row]
        stamp = datetime.fromtimestamp(entry["created"]).strftime("%Y-%m-%d %H:%M:%S")
        self.detail_title.setText(f"{stamp}  ·  {entry['level']}  ·  {entry['module']}:{entry['line']}")
        lines = []
        if entry.get("batch"):
            lines.append(f"批次 {entry['batch']}  ·  执行轮次 {entry['action']}")
        if entry["level"] in ("WARNING", "ERROR", "CRITICAL") and entry.get("task_id"):
            context = [e["message"] for e in self._entries if e["created"] < entry["created"]
                       and all(e.get(k) == entry.get(k) for k in ("batch", "action", "task_id", "username"))]
            lines.extend(context[-4:])
        lines.append(entry["message"])
        if entry["detail"] != entry["message"]:
            lines.append(entry["detail"])
        self.detail_text.setPlainText("\n".join(lines))
        height = min(190, 90 + 20 * self.detail_text.blockCount())
        self.expanded.open(row, height)
