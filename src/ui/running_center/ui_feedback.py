"""运行中心的本地反馈页。按任务实例更新，界面不会读取远程设备的独立运行库。"""
from PyQt5.QtCore import QTimer, QSignalBlocker, QDateTime, Qt
from PyQt5.QtWidgets import (QAbstractItemView, QComboBox, QHeaderView, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from src.frame.dao.async_db_task_scheduler import AsyncTaskScheduler
from src.frame.services.local_feedback import page
from src.ui.widgets.desktop_style import CONTROLS, use_theme


LABELS = {"in_progress":"进行中", "completed":"已完成", "abnormal":"异常",
          "learning":"学习中", "all_courses_completed":"全部专题已完成", "course_completed":"本专题完成",
          "qualified":"已合格", "not_qualified":"未合格", "no_courses":"无专题", "score_available":"已出分"}


class FeedbackPage(QWidget):
    """仅在可见时异步刷新当前页。用户切换筛选后丢弃旧请求，禁止交叉覆盖。"""
    def __init__(self):
        super().__init__()
        use_theme(self, CONTROLS)
        self.number = 1
        self.loading = False
        self.batch, self.status = QComboBox(), QComboBox()
        self.batch.setAccessibleName("批次")
        self.batch.addItem("全部批次", "")
        self.account = QLineEdit()
        self.account.setPlaceholderText("搜索脱敏账号")
        self.status.setAccessibleName("业务状态")
        self.status.addItem("全部业务状态", "")
        self.status.addItem("反馈超时", "__timeout__")
        for key, name in LABELS.items():
            self.status.addItem(name, key)
        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        layout.addLayout(bar)
        for widget in (self.batch, self.account, self.status):
            bar.addWidget(widget)
        reset = QPushButton("重置筛选")
        reset.clicked.connect(lambda: self.locate(""))
        bar.addWidget(reset)
        self.table = QTableWidget(0, 7)
        self.table.setProperty("neutralFocusBorder", True)
        self.table.setHorizontalHeaderLabels(["批次号","模板","账号","执行状态","业务状态","最新反馈","反馈节点 / 采集时间"])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(56)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.horizontalHeader().setMinimumSectionSize(64)
        for i, width in enumerate((105,94,84,72,90,160,145)):
            self.table.setColumnWidth(i,width)
        self.table.horizontalHeader().setSectionResizeMode(5,QHeaderView.Stretch)
        self.table.cellDoubleClicked.connect(self.details)
        layout.addWidget(self.table)
        footer = QHBoxLayout()
        layout.addLayout(footer)
        self.notice = QLabel()
        footer.addWidget(self.notice,1)
        self.prev, self.next = QPushButton("上一页"), QPushButton("下一页")
        for button, delta in ((self.prev,-1),(self.next,1)):
            button.setEnabled(False)
            button.clicked.connect(lambda _, n=delta: self.turn(n))
            footer.addWidget(button)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.refresh)
        self.batch.currentIndexChanged.connect(self.changed)
        self.status.currentIndexChanged.connect(self.changed)
        self.account.textChanged.connect(self.changed)

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()
        self.refresh()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def locate(self, number):
        with QSignalBlocker(self.batch), QSignalBlocker(self.account), QSignalBlocker(self.status):
            self.account.clear()
            self.status.setCurrentIndex(0)
            if self.batch.findData(number) < 0:
                self.batch.addItem(number, number)
            self.batch.setCurrentIndex(self.batch.findData(number))
        self.changed()

    def changed(self):
        self.number = 1
        self.refresh()

    def turn(self, delta):
        self.number = max(1,self.number + delta)
        self.refresh()

    def filters(self):
        return self.batch.currentData(),self.account.text().strip(),self.status.currentData(),self.number

    def refresh(self):
        if self.loading or not self.isVisible():
            return
        self.loading = True
        self.request = self.filters()
        AsyncTaskScheduler().submit_task(page, *self.request, finished_callback=self.loaded)

    def loaded(self, ok, message, result):
        self.loading = False
        if not self.isVisible():
            return
        if self.request != self.filters():
            self.refresh()
            return
        if not ok:
            self.notice.setText("反馈读取失败，已保留上次内容，稍后重试")
            return
        batches, rows = result
        if self.request[0] and self.request[0] not in batches:
            batches.insert(0,self.request[0])
        if not self.batch.view().isVisible() and batches != getattr(self,"options",None):
            self.options = batches
            with QSignalBlocker(self.batch):
                self.batch.clear()
                self.batch.addItem("全部批次","")
                for number in batches:
                    self.batch.addItem(number,number)
                self.batch.setCurrentIndex(self.batch.findData(self.request[0]))
        self.prev.setEnabled(self.number>1)
        self.next.setEnabled(len(rows)>50)
        empty = "暂无匹配记录，可重置筛选" if any(self.request[:3]) else "暂无执行记录"
        self.notice.setText(f"第 {self.number} 页 · 双击查看完整反馈" if rows else empty)
        self.table.setRowCount(min(50,len(rows)))
        for i, row in enumerate(rows[:50]):
            moment = QDateTime.fromString(row["sampled_at"],Qt.ISODateWithMs)
            at = moment.toLocalTime().toString("yyyy-MM-dd HH:mm:ss") if moment.isValid() else ""
            status = LABELS.get(row["status"],row["status"] or ("暂无反馈" if row["execution"]=="运行中" else "—"))
            if row.get("feedback_timeout"):
                status = "反馈超时 · " + status
            values = (row["batch_no"],row["task_tmpl_name"],row["account"],row["execution"],status,
                      row["message"] or "—", (row["step"]+"\n"+at).strip() or "—")
            for j,value in enumerate(values):
                item = self.table.item(i,j)
                if item is None:
                    item = QTableWidgetItem()
                    self.table.setItem(i,j,item)
                if item.text() != value:
                    item.setText(value)
                    item.setToolTip(value)

    def details(self, row, column):
        dialog = QMessageBox(self)
        dialog.setWindowTitle("最新反馈")
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText("\n".join(self.table.item(row,j).text() for j in (1,2,4,5,6)))
        dialog.exec_()
