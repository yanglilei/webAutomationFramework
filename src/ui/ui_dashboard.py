"""Read-only workbench. All task actions go to the existing business pages."""
from html import escape

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from src.frame.dao.async_db_task_scheduler import AsyncTaskScheduler
from src.frame.dao.db_manager import db
from src.frame.services.batch_service import BATCH_STATUS_LABELS
from src.ui.widgets.desktop_style import (
    ACCENT, BORDER, CONTROLS, MUTED, SELECTED, set_tone, use_theme,
)


def _text(text="", *, muted=False):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setProperty("muted", muted)
    label.setWordWrap(True)
    return label


def _card():
    panel = QFrame()
    panel.setProperty("card", True)
    layout = QVBoxLayout(panel)
    layout.setContentsMargins(17, 12, 17, 14)
    layout.setSpacing(8)
    return panel


class SummaryRow(QPushButton):
    """A keyboard-accessible row with a plain-text title and status."""

    def __init__(self):
        super().__init__()
        self.setObjectName("summaryRow")
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setFixedHeight(57)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 4, 10, 4)
        text = QVBoxLayout()
        text.setSpacing(1)
        self.title = _text()
        self.detail = _text(muted=True)
        self.status = _text()
        for label in (self.title, self.detail, self.status):
            label.setWordWrap(False)
            label.setAttribute(Qt.WA_TransparentForMouseEvents)
        for label in (self.title, self.detail):
            label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            text.addWidget(label)
        layout.addLayout(text, 1)
        layout.addWidget(self.status)
        self.hide()

    def display(self, title, detail, status, tone=""):
        self.title.setText(title)
        self.detail.setText(detail)
        self.status.setText(status)
        set_tone(self.status, tone)
        summary = f"{title} · {detail} · {status}"
        self.setAccessibleName(summary)
        self.setToolTip(escape(summary))
        self.show()


class Dashboard(QWidget):
    requested = pyqtSignal(str, str)
    batch_requested = pyqtSignal(int)

    def __init__(self, connection):
        super().__init__()
        self.connection = connection
        self._loading = False
        self._previous = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(14)
        heading = QHBoxLayout()
        title = _text("工作台")
        title.setProperty("pageTitle", True)
        heading.addWidget(title, 1)
        self.intake = QPushButton()
        self.intake.clicked.connect(self._toggle_intake)
        heading.addWidget(self.intake)
        self.create = self._link("＋  快速创建", "local", "quick")
        self.create.setProperty("role", "primary")
        heading.addWidget(self.create)
        layout.addLayout(heading)

        capacity = _card()
        summary = QHBoxLayout()
        self.available = _text()
        self.available.setObjectName("available")
        self.usage = _text()
        self.usage.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        summary.addWidget(self.available, 2)
        summary.addWidget(self.usage, 3)
        capacity.layout().addLayout(summary)
        self.meter = QProgressBar()
        self.meter.setAccessibleName("设备名额占用")
        self.meter.setTextVisible(False)
        self.meter.setFixedHeight(8)
        capacity.layout().addWidget(self.meter)
        layout.addWidget(capacity)

        columns = QHBoxLayout()
        columns.setSpacing(14)
        local = _card()
        self._heading(local, "本地批次", self._link("全部批次", "local", "batches"))
        self.recent = _text("正在加载最近批次…", muted=True)
        local.layout().addWidget(self.recent)
        self.rows = []
        for _ in range(5):
            item = SummaryRow()
            item.clicked.connect(lambda _, button=item: self.batch_requested.emit(button.property("batchId")))
            self.rows.append(item)
            local.layout().addWidget(item)
        local.layout().addStretch()
        local.layout().addWidget(self._link("查看执行反馈", "local", "feedback"))

        remote = _card()
        self._heading(remote, "CRM 托管", self._link("设备连接", "crm", "device"))
        self.status = _text()
        self.state = _text()
        self.state.setProperty("heading", True)
        self.hint = _text(muted=True)
        for label in (self.status, self.state, self.hint):
            remote.layout().addWidget(label)
        self.remote_rows = [SummaryRow() for _ in range(4)]
        for item in self.remote_rows:
            item.clicked.connect(lambda: self.requested.emit("crm", "overview"))
            remote.layout().addWidget(item)
        remote.layout().addStretch()
        actions = QHBoxLayout()
        actions.addWidget(self._link("查看本机运行", "crm", "overview"))
        actions.addWidget(self._link("下发模板", "crm", "deliveries"))
        remote.layout().addLayout(actions)
        columns.addWidget(local, 1)
        columns.addWidget(remote, 1)
        layout.addLayout(columns, 1)
        use_theme(self, CONTROLS + f"""
            QLabel#available {{ color: {ACCENT}; font-weight: 600; font-size: 19px; }}
            QProgressBar {{ background: {SELECTED}; border: none; border-radius: 4px; }}
            QProgressBar::chunk {{ background: {ACCENT}; border-radius: 4px; }}
            QPushButton#summaryRow {{ padding: 0; border: 1px solid {BORDER}; }}
            QPushButton#summaryRow:focus {{ border-color: {ACCENT}; }}
            QPushButton#summaryRow QLabel {{ background: transparent; font-size: 13px; }}
            QPushButton#summaryRow QLabel[muted="true"] {{ color: {MUTED}; font-size: 12px; }}
            QPushButton#summaryRow QLabel[tone="active"] {{ color: {ACCENT}; }}
            QPushButton[link="true"] {{ color: {ACCENT}; border: none; padding: 5px; }}
            QPushButton[link="true"]:focus {{ background: {SELECTED}; }}
        """)
        self.reload_timer = QTimer(self)
        self.reload_timer.setInterval(10000)
        self.reload_timer.timeout.connect(self.reload_batches)

    def _link(self, text, section, view):
        button = QPushButton(text)
        button.clicked.connect(lambda: self.requested.emit(section, view))
        return button

    @staticmethod
    def _heading(panel, title, link):
        line = QHBoxLayout()
        label = _text(title)
        label.setProperty("heading", True)
        link.setProperty("link", True)
        line.addWidget(label, 1)
        line.addWidget(link)
        panel.layout().addLayout(line)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_status()
        self.reload_batches()
        self.reload_timer.start()

    def hideEvent(self, event):
        self.reload_timer.stop()
        super().hideEvent(event)

    def reload_batches(self):
        if not self._loading:
            self._loading = True
            AsyncTaskScheduler().submit_task(db.task_batch_dao.recent_summaries,
                                             finished_callback=self.show_batches)

    def show_batches(self, success, message, data):
        self._loading = False
        records = data if success else []
        if self._previous == (success, records):
            return
        self._previous = success, records
        self.recent.setText("最近创建" if records else "暂无批次，可从右上角快速创建。" if success
                            else "暂时无法读取批次，请稍后重试。")
        for index, button in enumerate(self.rows):
            if index >= len(records):
                button.hide()
                continue
            batch = records[index]
            status = BATCH_STATUS_LABELS.get(batch["execute_status"], "待核对")
            detail = batch["batch_no"]
            if batch["total_user"]:
                detail += f' · 成功 {batch["success_user"]}/{batch["total_user"]}'
            if batch["fail_user"]:
                detail += f' · 失败 {batch["fail_user"]}'
            button.setProperty("batchId", batch["id"])
            button.display(batch["task_tmpl_name"], detail, status,
                           "error" if batch["fail_user"] else "active" if batch["execute_status"] == 1 else "")

    def _toggle_intake(self):
        self.connection.pause_button.click()
        self.refresh_status()

    def refresh_status(self):
        page = self.connection
        remote, _, local_slots, total = page.occupancy()
        used = len(remote) + local_slots
        self.available.setText(f"可用名额   {max(0, total - used)} / {total}")
        self.usage.setText(f"本地占用 {local_slots}    ·    CRM 占用 {len(remote)}")
        self.meter.setRange(0, max(total, 1))
        self.meter.setValue(min(used, total))
        self.status.setText(page.status.text())
        set_tone(self.status, page.status.property("tone") or "")
        self.intake.setVisible(page.bound)
        self.intake.setText(page.pause_button.text())
        self.intake.setEnabled(page.pause_button.isEnabled())
        for i, button in enumerate(self.remote_rows):
            if not page.bound or i >= len(page.remote_summary):
                button.hide()
                continue
            title, identifier, status, progress = page.remote_summary[i]
            button.display(title, f"{identifier} · {progress}", status, "active")
        if not page.bound:
            self.state.setText("本地任务可独立使用")
            self.hint.setText("需要接收 CRM 任务时，请在「设备连接」中完成绑定。")
        else:
            self.state.setText(f"本机托管 {len(remote)} 项任务")
            self.hint.setText(page.hint.text())
