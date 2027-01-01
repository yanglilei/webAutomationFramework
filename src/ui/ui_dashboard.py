"""Device overview and shortcuts to the existing business pages."""
from html import escape
import json
from pathlib import Path

from PyQt5.QtCore import Qt, QTimer, pyqtSignal, QRectF
from PyQt5.QtGui import QPainter, QPainterPath, QColor
from PyQt5.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from src.frame.dao.async_db_task_scheduler import AsyncTaskScheduler
from src.frame.dao.db_manager import db
from src.frame.services.batch_service import BATCH_STATUS_LABELS
from src.frame.services import local_feedback
from src.ui.widgets.desktop_style import (
    ACCENT, BORDER, CONTROLS, MUTED, SELECTED, desktop_theme, set_tone, use_theme,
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


class CapacityBar(QWidget):
    """All segments use the same denominator as the free count."""
    def __init__(self):
        super().__init__()
        self.setFixedHeight(10)
        self.parts = ()
        self.setAccessibleName("设备名额分配")

    def set_parts(self, parts):
        if self.parts != parts:
            self.parts = parts
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(self.rect()), 5, 5)
        painter.setClipPath(clip)
        total = max(1, sum(count for count, color in self.parts))
        begin = 0
        for count, color in self.parts:
            end = begin + count
            if count:
                left = round(self.width()*begin/total)
                right = round(self.width()*end/total)
                painter.fillRect(left, 0, right-left, self.height(), QColor(color))
                if left:
                    painter.fillRect(left, 0, 2, self.height(), Qt.white)
            begin = end
        painter.end()


class SummaryRow(QPushButton):
    """A keyboard-accessible row with a plain-text title and status."""

    def __init__(self):
        super().__init__()
        self.setObjectName("summaryRow")
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setFixedHeight(54)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 4, 10, 4)
        text = QVBoxLayout()
        text.setSpacing(1)
        self.title = _text()
        self.detail = _text(muted=True)
        self.status = _text()
        self.status.setObjectName("summaryStatus")
        self.status.setAlignment(Qt.AlignCenter)
        self.status.setFixedHeight(24)
        for label in (self.title, self.detail, self.status):
            label.setWordWrap(False)
            label.setAttribute(Qt.WA_TransparentForMouseEvents)
        for label in (self.title, self.detail):
            label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            text.addWidget(label)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        self.progress.setMinimumWidth(0)
        self.progress.hide()
        text.addWidget(self.progress)
        layout.addLayout(text, 1)
        layout.addWidget(self.status)
        self.hide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        if hasattr(self, "full_detail"):
            for label, value in ((self.title, self.full_title), (self.detail, self.full_detail)):
                label.setText(label.fontMetrics().elidedText(value, Qt.ElideMiddle, max(0, label.width()-2)))

    def display(self, title, detail, status, tone="", progress=None):
        self.full_title = title
        self.title.setText(title)
        self.progress.setVisible(progress is not None)
        if progress is not None:
            self.progress.setValue(progress)
        self.full_detail = detail
        self.detail.setText(detail)
        self.status.setText(status)
        set_tone(self.status, tone)
        summary = f"{title} · {detail} · {status}"
        self.setAccessibleName(summary)
        self.setToolTip(escape(summary))
        self.show()
        QTimer.singleShot(0, self._fit)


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
        self.usage.setTextFormat(Qt.RichText)
        self.usage.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        summary.addWidget(self.available, 2)
        summary.addWidget(self.usage, 3)
        self.edit_capacity = QPushButton("容量设置")
        self.edit_capacity.setProperty("link", True)
        self.edit_capacity.clicked.connect(self.open_capacity)
        summary.addWidget(self.edit_capacity)
        capacity.layout().addLayout(summary)
        self.meter = CapacityBar()
        capacity.layout().addWidget(self.meter)
        self.limit_note = _text()
        self.limit_note.setProperty("tone", "warning")
        self.limit_note.hide()
        capacity.layout().addWidget(self.limit_note)
        layout.addWidget(capacity)

        self.feedback_alert = QFrame()
        self.feedback_alert.setObjectName("timeoutNotice")
        alert_layout = QHBoxLayout(self.feedback_alert)
        alert_layout.setContentsMargins(14, 8, 14, 8)
        self.feedback_alert_text = _text()
        self.feedback_alert_text.setProperty("tone", "warning")
        self.feedback_alert_button = self._link("查看超时账号", "local", "timeouts")
        alert_layout.addWidget(self.feedback_alert_text, 1)
        alert_layout.addWidget(self.feedback_alert_button)
        self.feedback_alert.hide()
        layout.addWidget(self.feedback_alert)

        columns = QHBoxLayout()
        columns.setSpacing(14)
        local = _card()
        self.local_heading_icon = self._heading(local, "本地批次", self._link("全部批次", "local", "batches"))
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
        self.crm_heading_icon = self._heading(remote, "CRM 托管", self._link("设备连接", "crm", "device"))
        self.status = _text()
        self.state = _text()
        self.state.setProperty("heading", True)
        self.hint = _text(muted=True)
        for label in (self.status, self.state, self.hint):
            remote.layout().addWidget(label)
        self.delivery_summary = self._link("去处理", "crm", "deliveries")
        remote.layout().addWidget(self.delivery_summary)
        self.remote_rows = [SummaryRow() for _ in range(4)]
        for item in self.remote_rows:
            item.clicked.connect(lambda _, button=item: self.open_remote(button))
            remote.layout().addWidget(item)
        remote.layout().addStretch()
        actions = QHBoxLayout()
        actions.addWidget(self._link("查看当前任务", "crm", "overview"))
        actions.addWidget(self._link("下发模板", "crm", "deliveries"))
        remote.layout().addLayout(actions)
        columns.addWidget(local, 1)
        columns.addWidget(remote, 1)
        layout.addLayout(columns, 1)
        for panel in (local, remote):
            panel.layout().setSpacing(6)
            panel.setMinimumWidth(0)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        use_theme(self, CONTROLS + f"""
            QLabel#available {{ color: {ACCENT}; font-weight: 600; font-size: 19px; }}
            QProgressBar {{ background: {SELECTED}; border: none; border-radius: 4px; }}
            QProgressBar::chunk {{ background: {ACCENT}; border-radius: 4px; }}
            QPushButton#summaryRow {{ padding: 0; border: 1px solid {BORDER}; border-radius: 7px; }}
            QPushButton#summaryRow:hover {{ background: #f5f9ff; border-color: #aebdce; }}
            QPushButton#summaryRow QProgressBar, QPushButton#summaryRow QProgressBar::chunk {{ border-radius: 2px; }}
            QPushButton#summaryRow:focus {{ border-color: {ACCENT}; }}
            QPushButton#summaryRow QLabel {{ background: transparent; font-size: 13px; }}
            QPushButton#summaryRow QLabel[muted="true"] {{ color: {MUTED}; font-size: 12px; }}
            QPushButton#summaryRow QLabel#summaryStatus {{
                background: #eef2f7; color: {MUTED}; border-radius: 5px; padding: 0 7px; font-size: 12px;
            }}
            QPushButton#summaryRow QLabel#summaryStatus[tone="active"] {{ color: {ACCENT}; background: {SELECTED}; }}
            QPushButton#summaryRow QLabel#summaryStatus[tone="error"] {{ color: #9c3024; background: #fff0ef; }}
            QPushButton#summaryRow QLabel#summaryStatus[tone="success"] {{ color: #116742; background: #e5f7ef; }}
            QFrame#timeoutNotice {{ background: #fff8eb; border: 1px solid #f3d6a5; border-radius: 8px; }}
            QPushButton[link="true"] {{ color: {ACCENT}; border: none; padding: 5px; }}
            QPushButton[link="true"]:focus {{ background: {SELECTED}; }}
        """)
        self._refresh_heading_icons()
        desktop_theme().changed.connect(self._refresh_heading_icons)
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
        icon = QLabel()
        line.addWidget(icon)
        label = _text(title)
        label.setProperty("heading", True)
        link.setProperty("link", True)
        line.addWidget(label, 1)
        line.addWidget(link)
        panel.layout().addLayout(line)
        return icon

    def _refresh_heading_icons(self):
        from src.ui.widgets.workspace import _icon

        self.local_heading_icon.setPixmap(_icon("local").pixmap(20, 20))
        self.crm_heading_icon.setPixmap(_icon("crm").pixmap(20, 20))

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
        attention = records[0].get("attention_count", 0) if records else 0
        self.recent.setText((f"有 {attention} 批待核对 · 到全部批次处理" if attention else "最近创建") if records else "暂无批次，可从右上角快速创建。" if success
                            else "暂时无法读取批次，请稍后重试。")
        set_tone(self.recent, "warning" if attention else "")
        for index, button in enumerate(self.rows):
            if index >= len(records):
                button.hide()
                continue
            batch = records[index]
            status = BATCH_STATUS_LABELS.get(batch["execute_status"], "待核对")
            if batch["execute_status"] in (1, 3):
                from src.frame.services.local_schedule import LABELS
                status = LABELS.get(batch.get("dispatch_state"), status)
            detail = batch["batch_no"]
            if batch.get("roster_plan"):
                try:
                    plan = json.loads(batch["roster_plan"])
                    source = plan.get("source") or {}
                    file_name = Path(source.get("workbook_addr", "")).name
                    from openpyxl.utils.cell import coordinate_from_string
                    rows = [coordinate_from_string(source[k])[1] for k in ("username_start_cell", "username_end_cell")]
                    if batch.get("batch_count", 0) > 1 and batch.get("first_member"):
                        rows = [batch["first_member"], batch["last_member"]]
                    if file_name and rows:
                        detail = f"{file_name} · 原表第 {min(rows)}～{max(rows)} 行"
                except (KeyError, TypeError, ValueError):
                    pass
            if detail == batch["batch_no"]:
                detail = "批次 " + detail[-12:]
            if batch.get("created_local"):
                detail += " · " + batch["created_local"][5:16]
            if batch["total_user"] and batch["execute_status"] == 2:
                detail += f' · 成功 {batch["success_user"]}/{batch["total_user"]}'
            if batch["fail_user"]:
                detail += f' · 失败 {batch["fail_user"]}'
            button.setProperty("batchId", batch["id"])
            title = batch["task_tmpl_name"]
            if batch.get("batch_count", 0) > 1:
                title = f"第 {batch['ordinal']} 批 · {title}"
            progress = None
            if batch["total_user"] and batch["execute_status"] == 1 and batch.get("dispatch_state") not in ("queued","paused","confirm","review"):
                ended = batch["success_user"] + batch["fail_user"]
                title = f"{title}   {ended}/{batch['total_user']}"
                progress = round(100*ended/batch["total_user"])
            button.display(title, detail, status,
                           "error" if batch["fail_user"] else "active" if batch["execute_status"] == 1
                           else "success" if batch["execute_status"] == 2 and batch["success_user"] else "", progress)

    def open_remote(self, button):
        identifier = button.property("crmIdentifier")
        self.requested.emit("crm", "overview")
        page = self.connection
        for category in ("all", "issues"):
            page.choose_filter(category)
            for row, record in enumerate(page.visible_rows):
                if record["identifier"] == identifier:
                    page.expand_task_row(row, 0)
                    return
        page.choose_filter("all")

    def open_capacity(self):
        from src.ui.widgets.capacity_dialog import CapacityDialog
        dialog = CapacityDialog(self.connection, self)
        if dialog.exec_():
            self.refresh_status()
            self.window().refresh_capacity()
        dialog.deleteLater()

    def _toggle_intake(self):
        self.connection.pause_button.click()
        self.refresh_status()

    def refresh_status(self):
        page = self.connection
        remote, _, local_slots, total = page.occupancy()
        used = len(remote) + local_slots
        self.available.setText(f"可用名额   {max(0, total - used)} / {total}")
        from src.frame.services import resource_pool
        held = resource_pool.usage()["reserved"]
        local = max(0, local_slots-held)
        free = max(0, total-used)
        limits = page.limits
        notes = []
        if used - held > total:
            notes.append(f"已超出上限 {used-held-total} 个，等待现有任务结束")
        suspended = resource_pool.suspended_logins()
        if suspended:
            notes.append(f"{suspended} 个账号等待名额，保留的浏览器仍占名额，可调高容量")
        if limits.problem:
            notes.append(limits.problem)
        elif limits.state.conflict:
            notes.append("两端容量曾分别修改，已取较小值，请在容量设置中核对")
        elif limits.legacy:
            notes.append("当前 CRM 不支持双向容量同步，请升级管理端")
        elif limits.state.pending and page.bound:
            notes.append("本机容量已调整，等待同步至 CRM")
        self.limit_note.setText("  ·  ".join(notes))
        self.limit_note.setVisible(bool(notes))
        colors = (desktop_theme().color(ACCENT), "#10967d", "#d99530", "#e3eaf4")
        legend = [("本地占用", local), ("CRM 占用", len(remote)), ("预留", held)]
        self.usage.setText("　 ".join(f'<span style="color:{color}">●</span> {label} <b>{count}</b>'
                                    for (label, count), color in zip(legend, colors)))
        self.meter.set_parts(tuple(zip((local, len(remote), held, free), colors)))
        self.meter.setAccessibleDescription(f"本地 {local}，CRM {len(remote)}，预留 {held}，可用 {free}")
        try:
            timed_out = local_feedback.timeout_records()
        except Exception:
            timed_out = []
        if timed_out:
            batches = len({row["batch_no"] for row in timed_out})
            longest = max(row.get("timeout_minutes", 0) for row in timed_out)
            self.feedback_alert_text.setText(
                f"{len(timed_out)} 个本地账号反馈超时 · 涉及 {batches} 个批次 · 最长等待 {longest} 分钟")
            self.feedback_alert.show()
        else:
            self.feedback_alert.hide()
        self.status.setText(page.status.text())
        summary = page.delivery_summary()
        self.delivery_summary.setText(summary + "    去处理 ›")
        self.delivery_summary.setVisible(bool(summary))
        set_tone(self.status, page.status.property("tone") or "")
        self.intake.setVisible(page.bound)
        self.intake.setText(page.pause_button.text())
        self.intake.setEnabled(page.pause_button.isEnabled())
        for i, button in enumerate(self.remote_rows):
            if not page.bound or i >= len(page.remote_summary):
                button.hide()
                continue
            title, identifier, status, progress = page.remote_summary[i]
            button.setProperty("crmIdentifier", identifier)
            tone = "error" if status in ("执行失败", "设备失联", "待复核") else "active"
            button.display(title, f"{identifier} · {progress}", status, tone)
        if not page.bound:
            self.state.setText("本地任务可独立使用")
            self.hint.setText("需要接收 CRM 任务时，请在「设备连接」中完成绑定。")
        else:
            self.state.setText(f"本机托管 {len(remote)} 项任务")
            self.hint.setText(page.hint.text())
