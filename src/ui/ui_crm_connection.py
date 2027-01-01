"""CRM connection and managed operation status."""
import socket
from datetime import datetime
import time
from pathlib import Path

from PyQt5.QtCore import QLockFile, QTimer, Qt, pyqtSignal
from PyQt5.QtWidgets import (QTabWidget, QDialog, QDialogButtonBox, QFormLayout, QFrame,
                             QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton,
                             QScrollArea, QSizePolicy, QTableWidgetItem, QVBoxLayout, QWidget)

from src.ui.widgets.crm_widgets import STYLE, CapacityCard, Elided, TaskTable, badge, card, cell, icon, label
from src.frame.services.crm_agent import ConnectionWorker, DeviceProfile
from src.frame.services.task_type_catalog import type_labels
from src.ui.ui_crm_deliveries import DeliveryPage, reminder
from src.frame.services.execution_service import task_manager
from src.frame.services.remote_execution import start_remote
from src.utils.sys_path_utils import SysPathUtils
from src.ui.widgets.desktop_style import CONTROLS, set_tone, use_theme


def feedback_label(value):
    return {"read_failed":"反馈读取失败", "execution_failed":"执行失败", "invalid_data":"反馈格式异常",
            "login_elsewhere":"账号在其他设备登录", "login_abnormal":"登录异常", "success":"成功",
            "learning":"学习中", "in_progress":"进行中", "failed":"失败", "running":"执行中", "completed":"已完成", "pending":"待执行",
            "unknown":"未知", "error":"异常", "review":"待复核"}.get(value, value or "—")


def progress_text(point):
    percent = (point.get("details") or {}).get("percent", point.get("percent"))
    if type(percent) in (int, float) and 0 <= percent <= 100:
        prefix = "学习进度" if point.get("status") == "learning" else "进度"
        return f"{prefix} {percent}%"
    return feedback_label(point.get("status") or point.get("stage"))


def platform_feedback(run):
    point = (getattr(run, "observation", {}) or {}).get("point") or {}
    value = point.get("text") or point.get("message") or progress_text(point)
    return value if value and value != "—" else "未上报"


def sample_time(value):
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime("%m-%d %H:%M:%S")
    except (AttributeError, TypeError, ValueError, OverflowError):
        return ""


class CrmConnectionPage(QWidget):
    attention = pyqtSignal(str)
    state_changed = pyqtSignal()
    open_local = pyqtSignal()

    def __init__(self, version):
        super().__init__()
        use_theme(self, CONTROLS + STYLE)
        self.version = str(version)
        self.manager = task_manager()
        directory = Path(SysPathUtils.get_data_file_dir())
        self.profile = DeviceProfile(directory / "crm_device.bin")
        from src.frame.services.device_capacity import DeviceCapacity
        self.limits = DeviceCapacity(directory, self.profile.path.exists())
        self.lock = QLockFile(str(directory / "crm_agent.lock"))
        self.lock.setStaleLockTime(0)
        self.worker = None
        self.remote_summary = []
        self.bound = False
        self.admin_accepts = True
        self.last_sync = ""
        self.device_name = socket.gethostname()
        self.device_number = "—"
        self.address = QLineEdit()
        self.address.setPlaceholderText("https://crm.example.com")
        self.name = QLineEdit(socket.gethostname())
        self.code = QLineEdit()
        self.code.setEchoMode(QLineEdit.Password)
        self.status = QLabel("未绑定")
        self.connect_button = QPushButton("绑定并连接")
        self.connect_button.clicked.connect(self.connect_device)
        self.disconnect_button = QPushButton("断开并停止任务…")
        self.disconnect_button.setEnabled(False)
        self.disconnect_button.clicked.connect(self.stop_worker)
        form = QFormLayout()
        form.addRow("CRM 地址", self.address)
        form.addRow("设备名称", self.name)
        form.addRow("一次性绑定码", self.code)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 14)
        layout.setSpacing(12)
        heading = QHBoxLayout()
        title = QLabel("CRM 托管")
        title.setProperty("pageTitle", True)
        self.disconnect_button.setProperty("role", "danger")
        self.connect_button.setProperty("role", "primary")
        self.pause_button = QPushButton("暂停接新单")
        self.pause_button.setEnabled(False)
        self.pause_button.setToolTip("只影响新派发的 CRM 任务，当前任务继续运行")
        self.pause_button.clicked.connect(self.toggle_intake)
        heading.addWidget(title)
        heading.addStretch()
        heading.addWidget(self.pause_button)
        layout.addLayout(heading)
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("crmTabs")
        self.tabs.tabBar().setObjectName("crmBar")
        self.tabs.tabBar().setDrawBase(False)
        self.tabs.setElideMode(Qt.ElideNone)
        layout.addWidget(self.tabs, 1)
        self.overview_page, self.history_page, self.setup_page = QWidget(), QWidget(), QWidget()
        for widget, title in ((self.overview_page, "当前任务"), (self.history_page, "历史任务"),
                              (self.setup_page, "设备连接")):
            self.tabs.addTab(widget, title)
            box = QVBoxLayout(widget)
            box.setContentsMargins(0, 14, 0, 0)
            box.setSpacing(14)
        self.tabs.setCurrentWidget(self.setup_page)
        self.capacity = CapacityCard(self.open_local, compact=True)
        self.overview_page.layout().addWidget(self.capacity)
        self.hint = label(muted=True)
        self.hint.setWordWrap(True)
        self.hint.hide()
        self.task_card = card()
        self.visible_rows = []
        self.overview_page.layout().addWidget(self.hint)
        self.overview_page.layout().addWidget(self.task_card, 1)
        task_layout = QVBoxLayout(self.task_card)
        task_layout.setContentsMargins(1, 1, 1, 1)
        task_layout.setSpacing(0)
        filters = QFrame()
        filters.setObjectName("crmFilters")
        bar = QHBoxLayout(filters)
        bar.setContentsMargins(11, 10, 11, 10)
        bar.setSpacing(4)
        self.filters = {}
        self.category, self.page, self.history = "all", 1, False
        self.last_counts = {}
        for key, text in (("all","全部"), ("running","运行中"), ("paused","已暂停"), ("waiting","等待回传"),
                          ("completed","已完成"), ("stopped","已停止"), ("handled","已处理"), ("issues","待处理异常")):
            if key == "issues":
                bar.addStretch()
            button = QPushButton(text)
            button.setObjectName("crmFilter")
            button.setCheckable(True)
            button.clicked.connect(lambda _, k=key: self.choose_filter(k))
            bar.addWidget(button)
            self.filters[key] = (button, text)
        task_layout.addWidget(filters)
        self.tasks = TaskTable()
        self.tasks.cellDoubleClicked.connect(self.expand_task_row)
        task_layout.addWidget(self.tasks, 1)
        self.empty = label("正在同步 CRM 任务记录", muted=True)
        self.empty.setAlignment(Qt.AlignCenter)
        task_layout.addWidget(self.empty, 1)
        self.tasks.hide()
        self.pager = QFrame()
        self.pager.setObjectName("crmPager")
        pager = QHBoxLayout(self.pager)
        pager.setContentsMargins(14, 11, 14, 11)
        self.total_label = label(muted=True)
        pager.addWidget(self.total_label)
        pager.addStretch()
        self.previous, self.next_page = QPushButton(), QPushButton()
        self.page_label = label()
        for button, key, text, delta in ((self.previous, "left", "上一页", -1), (self.next_page, "right", "下一页", 1)):
            button.setObjectName("pageArrow")
            button.setAccessibleName(text)
            button.setToolTip(text)
            button.setFixedSize(36, 26)
            button.setIcon(icon(key))
            button.clicked.connect(lambda _, d=delta: self.change_scope(d))
        pager.addWidget(self.previous)
        pager.addWidget(self.page_label)
        pager.addWidget(self.next_page)
        task_layout.addWidget(self.pager)
        self.pager.hide()
        self.task_detail = QFrame()
        self.task_detail.setObjectName("crmTaskDetail")
        detail_layout = QVBoxLayout(self.task_detail)
        detail_layout.setContentsMargins(12, 8, 12, 8)
        detail_heading = QHBoxLayout()
        self.task_detail_title = QLabel()
        self.task_detail_title.setProperty("heading", True)
        detail_heading.addWidget(self.task_detail_title, 1)
        detail_close = QPushButton("收起详情")
        from src.ui.widgets.inline_detail import InlineDetail
        self.expanded = InlineDetail(self.tasks, self.task_detail)
        self.logs = QPushButton("查看本机日志")
        self.logs.setObjectName("crmLink")
        self.logs.clicked.connect(self.local_logs)
        detail_heading.addWidget(self.logs)
        detail_close.clicked.connect(self.close_detail)
        detail_heading.addWidget(detail_close)
        detail_layout.addLayout(detail_heading)
        self.task_detail_text = QPlainTextEdit()
        self.task_detail_text.setReadOnly(True)
        self.task_detail_text.setMaximumHeight(130)
        detail_layout.addWidget(self.task_detail_text)
        self.task_detail.hide()

        self.device_cards = {}
        device_scroll = QScrollArea()
        device_scroll.setFrameShape(QFrame.NoFrame)
        device_scroll.setWidgetResizable(True)
        device_scroll.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget {background:transparent;}")
        self.setup_page.layout().addWidget(device_scroll)
        content = QWidget()
        device_scroll.setWidget(content)
        settings = QVBoxLayout(content)
        settings.setContentsMargins(0, 0, 0, 0)
        settings.setSpacing(14)
        pair = QHBoxLayout()
        pair.setSpacing(14)
        for name, symbol, names in (("本机设备", "pc", ("设备名称", "设备编号", "绑定状态")),
                                    ("接单状态", "cloud", ("CRM 管理员设置", "本机设置", "CRM 占用名额"))):
            panel = card()
            rows = QVBoxLayout(panel)
            rows.setContentsMargins(16, 14, 16, 14)
            rows.setSpacing(10)
            values = []
            for index, key in enumerate((name, *names)):
                row = QHBoxLayout()
                caption = label(key, muted=bool(index))
                if not index:
                    caption.setProperty("heading", True)
                    image = QLabel()
                    image.setPixmap(icon(symbol).pixmap(16, 16))
                    row.addWidget(image)
                row.addWidget(caption)
                value = label()
                value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
                value.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
                row.addWidget(value, 1)
                values.append(value)
                rows.addLayout(row)
            note = label(muted=True)
            note.setWordWrap(True)
            rows.addWidget(note)
            self.device_cards[symbol] = (*values, note)
            pair.addWidget(panel, 1)
        settings.addLayout(pair)
        self.device_capacity = CapacityCard(self.open_local)
        settings.addWidget(self.device_capacity)
        self.binding_panel = card()
        config = QVBoxLayout(self.binding_panel)
        config.addWidget(self.status)
        self.form_widget = QWidget()
        self.form_widget.setLayout(form)
        config.addWidget(self.form_widget)
        connection = QHBoxLayout()
        connection.addWidget(self.connect_button)
        connection.addStretch()
        connection.addWidget(self.disconnect_button)
        config.addLayout(connection)
        settings.addWidget(self.binding_panel)
        settings.addStretch()
        self.pause_button.setObjectName("intake")
        self.pause_button.setIcon(icon("pause"))
        self.update_device(0)
        self.deliveries = DeliveryPage(self.connection_template_profile, self)
        self.tabs.addTab(self.deliveries, "下发模板")
        self.deliveries.process.connect(self.confirm_delivery)
        self.tabs.currentChanged.connect(self.tab_changed)
        timer = QTimer(self)
        timer.timeout.connect(self.refresh_tasks)
        timer.start(1000)
        try:
            saved = self.profile.load()
            if saved.get("token"):
                self.device_number = str(saved.get("device_id", "—"))
                self.bound = True
                self.tabs.setCurrentIndex(0)
                self.manager.management_required = True
                self.address.setText(saved["address"])
                self.start_worker()
        except Exception:
            self.manager.management_required = self.profile.path.exists()
            self.status.setText("无法读取设备绑定信息，请核对当前 Windows 用户")

    def connection_template_profile(self):
        return self.worker.connection_profile if self.worker and self.worker.isRunning() else None

    def tab_changed(self, index):
        page = self.tabs.widget(index)
        if page is self.deliveries:
            self.deliveries.views.setCurrentIndex(0)
            self.deliveries.refresh()
        elif page in (self.overview_page, self.history_page):
            self.history = page is self.history_page
            self.tasks.setColumnHidden(3, not self.history)
            self.tasks.fit()
            page.layout().addWidget(self.hint)
            page.layout().addWidget(self.task_card, 1)
            self.task_card.show()
            self.choose_filter("all")

    def choose_filter(self, key):
        self.category = key
        self.change_scope(0)

    def online(self):
        return bool(self.worker and self.worker.isRunning() and not self.worker.shutdown.is_set()
                    and self.status.text().startswith("已连接"))

    def update_device(self, remote):
        online = self.online()
        worker = self.worker
        running = bool(worker and worker.isRunning())
        self.form_widget.setVisible(not running)
        self.connect_button.setVisible(not running)
        self.disconnect_button.setVisible(running)
        profile = (worker.connection_profile if worker else None) or {}
        paused = worker and worker.paused_intake.is_set()
        self.link_state = "CRM 已连接" if online else "CRM 已断开" if self.bound else "CRM 未绑定"
        self.intake_state = ("未连接" if not online else "管理员已暂停" if not self.admin_accepts else
                             "同步中" if not self.pause_button.isEnabled() else "已暂停接新单" if paused else "正常接单")
        if profile.get("device_id"):
            self.device_number = str(profile["device_id"])
        pc = ("已连接" if online else "已断开", self.device_name, self.device_number,
              "已绑定" if self.bound else "未绑定",
              "本机已连接 CRM。设备重启后沿用当前绑定和接单设置。" if online else
              "设备绑定保留，重新连接后核对任务状态和回传结果。" if self.bound else "请使用一次性绑定码连接本机。")
        intake = (self.intake_state, ("允许接单" if self.admin_accepts else "已暂停接单") if self.last_sync else "—",
                  ("同步中" if self.intake_state == "同步中" else "已暂停接新单" if paused else "允许接单") if running else "—",
                  str(remote), "重连后可更改接单设置。" if not online else
                  "请在 CRM 设备管理中解除暂停。本机设置保留，已有任务继续执行。" if not self.admin_accepts else
                  "恢复后，CRM 可按可用名额继续派发。" if paused else "暂停接新单只影响后续派发，已有任务继续执行和回传。")
        for key, values in (("pc", pc), ("cloud", intake)):
            for widget, value in zip(self.device_cards[key], values):
                widget.setText(value)
            set_tone(self.device_cards[key][0], "success" if online and (key == "pc" or self.intake_state == "正常接单") else "warning")
        self.state_changed.emit()

    def connection_status(self, text):
        changed = text != self.status.text()
        self.status.setText(text)
        if not self.online():
            self.pause_button.setEnabled(False)
        if "正在重连" in text:
            set_tone(self.status, "warning")
        elif text.startswith("已连接"):
            set_tone(self.status, "success" if "请核对" not in text else "warning")
        else:
            set_tone(self.status, "error")
            if changed:
                self.attention.emit(text)

    def toggle_intake(self):
        worker = self.worker
        if not self.online() or not self.admin_accepts or not self.pause_button.isEnabled():
            return
        if worker.paused_intake.is_set():
            worker.paused_intake.clear()
        else:
            worker.paused_intake.set()
        self.pause_button.setEnabled(False)
        self.pause_button.setText("等待同步…")
        self.refresh_tasks()

    def sync_intake(self, name, paused, admin_accepts):
        worker = self.worker
        if not worker or not worker.isRunning() or paused != worker.paused_intake.is_set():
            return
        if not self.bound:
            self.tabs.setCurrentIndex(0)
        self.bound = True
        self.device_name = name
        self.last_sync = time.strftime("%H:%M:%S")
        self.admin_accepts = admin_accepts
        self.pause_button.setText("恢复接单" if paused else "暂停接新单")
        self.pause_button.setIcon(icon("play" if paused else "pause"))
        self.pause_button.setEnabled(admin_accepts and self.online())
        if not admin_accepts:
            self.pause_button.setText("CRM 已暂停接单")
        self.refresh_tasks()

    def occupancy(self):
        """工作台和托管页共用同一名额口径。"""
        from src.frame.services import resource_pool
        worker = self.worker
        remote = list(worker.active.values()) if worker else []
        local = list(worker.local_active.values()) if worker else []
        local_slots = resource_pool.snapshot()[0] + sum(r.slots for r in local)
        return remote, local, local_slots, self.limits.state.value

    def change_scope(self, delta):
        self.expanded.close()
        self.page = max(1, self.page + delta) if delta else 1
        self.refresh_tasks()

    def delivery_summary(self):
        if not self.worker or not self.worker.isRunning():
            return ""
        counts = list(map(reminder, self.worker.deliveries.snapshot().values()))
        return "  ·  ".join(f"{label} {counts.count(key)}" for key, label in (
            ("confirm","待确认"), ("parameters","待补参数"), ("failed","待排查")) if key in counts)

    def control_run(self, run, action):
        worker = self.worker
        attempt = run.assignment["attempt_id"]
        task = run.assignment["task_id"]
        if action == "cancel" and QMessageBox.question(
                self, "停止托管任务", f"确认停止 CRM #{task} 的本次执行？已执行的步骤无法撤销，其他任务继续运行。",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        if (worker is self.worker and self.online() and worker.active.get(attempt) is run
                and not run.finished.is_set() and not worker.shutdown.is_set()):
            worker.desktop.request(task, attempt, action)
            self.refresh_tasks()

    def refresh_tasks(self):
        from src.frame.services import resource_pool
        worker = self.worker
        remote, _, local_slots, total = self.occupancy()
        reserved = resource_pool.usage()["reserved"]
        for panel in (self.capacity, self.device_capacity):
            panel.update_counts(total, max(0, local_slots-reserved), len(remote), reserved)
        self.update_device(len(remote))
        if not worker:
            self.render_rows([], {}, "请先在设备连接中绑定 CRM")
            return
        desktop = worker.desktop
        entries = worker.deliveries.snapshot() if worker.isRunning() else {}
        for run in remote:
            nonce = getattr(run, "delivery_nonce", None)
            entry = entries.get(nonce)
            if entry and entry["state"] == "busy":
                entries[nonce] = dict(entry, tasks=entry.get("tasks", []) + [run.assignment["task_id"]])
        self.deliveries.update_instructions(entries)
        self.deliveries.set_connection(self.online(), self.device_name)
        hint = ""
        if not self.online():
            hint = self.status.text()
            if self.last_sync:
                hint += " · 最后同步 " + self.last_sync
        elif not self.admin_accepts:
            hint = "管理员已暂停接单，请在 CRM 设备管理中恢复。已有任务继续执行。"
        elif worker.paused_intake.is_set():
            hint = "已暂停接新单，已有任务继续执行并回传。"
        elif "请核对" in self.status.text():
            hint = self.status.text()
        if not desktop.enabled and self.online():
            hint = "CRM 暂未提供本机控制与异常查询，请在 CRM 查看任务"
        self.hint.setText("    ·    ".join(filter(None, (hint, desktop.last_result))))
        self.hint.setVisible(bool(self.hint.text()))
        labels = type_labels() if remote else {}
        active = [self.active_row(run, labels, desktop) for run in remote]
        active.sort(key=lambda row: row["task"], reverse=True)
        start = (self.page-1)*6
        first = desktop.first
        server_page = self.page
        if not self.history and (self.category in ("running", "paused", "waiting") or
                                 (first and first[2]["all"] <= start and not first[2].get("incomplete"))):
            server_page = 1
        desktop.view = (self.history, server_page, self.category if self.history else "all")
        view, records, counts = desktop.result
        if view != desktop.view:
            records, counts = (first[1:] if first and first[0] == desktop.view else ([], None))
        ready = counts is not None
        if ready:
            self.last_counts[self.history] = counts
        counts = counts or self.last_counts.get(self.history, {})
        if self.history and counts.get("legacy") and self.category != "all":
            self.choose_filter("all")
            return

        def completed(data):
            return [self.record_row(record) for record in data if record["attempt_id"] not in worker.active]

        server_rows = completed(records)
        summary = (completed(first[1]) if first else []) + active
        self.remote_summary = [(r["title"], r["identifier"], r["state"], r["feedback"]) for r in summary[:4]]
        if self.history:
            amounts = dict(counts)
            rows = server_rows
        else:
            # The CRM query pages only unresolved records. Fill the remaining slots
            # from live runs, which never appear in the CRM archive until receipt.
            issues = max(0, counts.get("all", 0) - (len(records)-len(server_rows)))
            amounts = {key: sum(r["group"] == key for r in active) for key in ("running","paused","waiting")}
            amounts.update(all=issues + len(active), issues=issues)
            if self.category == "issues":
                rows = server_rows if start < issues else []
            elif self.category == "all":
                if ready and not counts.get("incomplete") and len(server_rows) == issues:
                    rows = sorted(server_rows + active, key=lambda r: r["task"], reverse=True)[start:]
                else:
                    rows = (server_rows if start < issues else []) + active[max(0, start-issues):]
            else:
                rows = [r for r in active if r["group"] == self.category][start:]
            if counts.get("incomplete") and self.category in ("all", "issues"):
                amounts["incomplete"] = True
        count = amounts.get(self.category, 0)
        if ready and self.page > 1 and count <= start:
            self.page = max(1, (count+5)//6)
            self.refresh_tasks()
            return
        empty = ("暂无待处理异常" if self.category == "issues" else "暂无符合条件的任务")
        if not ready and not rows:
            empty = ("正在同步 CRM 任务记录" if self.online() and desktop.enabled else
                     "当前 CRM 版本未提供本机控制记录" if self.online() else "暂无已同步的任务记录")
        self.render_rows(rows[:6], amounts, empty)

    def active_row(self, run, labels, desktop):
        assignment = run.assignment
        attempt = assignment.get("attempt_id")
        done = run.finished.is_set()
        stopping = run.stop_requested.is_set()
        paused = attempt in desktop.paused
        state = ("等待回传" if done else "停止中" if stopping else
                 "已暂停" if paused and run.pause_requested.is_set() else "继续中" if paused else
                 "暂停中" if run.pause_requested.is_set() else "运行中" if run.started.is_set() else "准备执行")
        observation = getattr(run, "observation", {}) or {}
        held = observation.get("held")
        reason = feedback_label(observation["issue"]) if observation.get("issue") else ""
        if held and not done and not stopping:
            minutes = int((time.monotonic() - run.held_since) / 60)
            state = "保留窗口"
            reason = ("成功" if held == "success" else "失败") + f" · 保留窗口 {minutes} 分钟"
            if minutes >= 30:
                reason += " · 使用完请关闭窗口"
        pending = desktop.pending.get(attempt)
        if pending:
            state = {"pause":"暂停中", "resume":"继续中", "cancel":"停止中"}[pending["action"]]
            reason = "等待回执" if self.online() else "连接恢复后核对结果"
        commands = []
        if attempt and desktop.enabled and not pending and not done and not stopping:
            if not held and run.started.is_set() and paused == run.pause_requested.is_set():
                commands.append(("继续" if paused else "暂停", "resume" if paused else "pause"))
            commands.append(("停止", "cancel"))
        template = assignment["template"]
        name = assignment.get("template_name") or template.get("display_name") or labels.get(template["operation"], template["key"])
        group = "waiting" if done else "paused" if paused else "running"
        return self.make_row(run, assignment, name, assignment.get("template_version") or template.get("revision"),
                             getattr(run, "masked_account", ""), state, platform_feedback(run), reason, group, commands)

    def record_row(self, item):
        state = {"failed":"执行失败", "review":"待复核", "lost":"设备失联", "cancelled":"已停止",
                 "succeeded":"已完成"}.get(item["state"], "已结束")
        suffix = {"handled":"已处理", "reviewed":"已复核", "retried":"已重试"}.get(item["decision"])
        reason = feedback_label(item["issue"]) if item.get("issue") else ""
        if not suffix and state == "待复核" and not reason:
            reason = "平台结果需人工核对"
        if suffix:
            if state == "待复核" and suffix == "已复核":
                state = "已复核"
            elif state == "执行失败":
                state = "失败 · " + suffix
            else:
                reason = " · ".join(filter(None, (reason, suffix)))
        return self.make_row(item, item, item["name"], item.get("version"), item.get("masked_account"),
                             state, progress_text(item), reason, "issues", [])

    @staticmethod
    def make_row(subject, assignment, name, version, account, state, feedback, reason, group, commands):
        task = assignment["task_id"]
        identifier = f"CRM #{task}"
        details = f"#{task}" + (f" · V{version}" if version else "")
        return dict(subject=subject, task=task, identifier=identifier, title=f"{account} · {name}" if account else name,
                    account=account or name, subtitle=f"{name} · {details}" if account else details,
                    state=state, feedback=feedback, reason=reason, group=group, commands=commands,
                    archived=sample_time(assignment.get("archived")) or "—")

    def render_rows(self, rows, amounts, empty):
        keys = ("all", "completed", "stopped", "handled") if self.history else ("all","running","paused","waiting","issues")
        for key, (button, text) in self.filters.items():
            button.setVisible(key in keys and (not amounts.get("legacy") or key == "all"))
            button.setChecked(key == self.category)
            alert = key == "issues" and bool(amounts.get(key))
            if button.property("alert") != alert:
                button.setProperty("alert", alert)
                button.style().unpolish(button)
                button.style().polish(button)
            button.setText(f"{text}  {amounts.get(key, 0)}" + ("+" if amounts.get("incomplete") else ""))
        count = amounts.get(self.category, 0)
        pages = max(1, (count+5)//6)
        self.previous.setEnabled(self.page > 1)
        self.next_page.setEnabled(self.page < pages or bool(amounts.get("incomplete")))
        self.page_label.setText(f"{self.page} / {pages}" + ("+" if amounts.get("incomplete") else ""))
        self.total_label.setText(f"共 {count} 条" if not amounts.get("incomplete") else f"至少 {count} 条")
        self.pager.setVisible(pages > 1 or self.page > 1)
        self.empty.setText(empty)
        self.empty.setVisible(not rows)
        self.tasks.setVisible(bool(rows))
        selected = self.expanded.row
        if selected >= 0 and (selected >= len(rows) or self.subject(selected) != rows[selected]["subject"]):
            self.expanded.close()
        self.tasks.setRowCount(len(rows))
        self.visible_rows = rows
        for index, row in enumerate(rows):
            self.render_row(index, row)
        if self.expanded.row >= 0:
            subject = self.subject(self.expanded.row)
            if not isinstance(subject, dict):
                self._display_active(subject)

    def subject(self, row):
        return self.tasks.item(row, 0).data(Qt.UserRole)

    def render_row(self, index, row):
        subject = row["subject"]
        state = row["state"]
        variant = ("error" if state in ("执行失败","设备失联") else "ok" if state == "已完成" else
                   "neutral" if self.history or state == "已停止" else "blue" if state == "运行中" else "warn")
        for col, key in enumerate(("account", "state", "feedback", "archived", "commands")):
            if col == 3 and not self.history:
                continue
            expanded = index == self.expanded.row
            value = row[key]
            extra = (row["subtitle"], variant, row["reason"], "", (expanded, self.online()))[col]
            identity = (value, extra, id(subject) if col == 4 and not isinstance(subject, dict) else None)
            old = self.tasks.cellWidget(index, col)
            if old and old.identity == identity:
                if col == 0:
                    self.tasks.item(index, 0).setData(Qt.UserRole, subject)
                continue
            item = QTableWidgetItem("" if col == 4 else value)
            item.setData(Qt.UserRole, subject if col == 0 else None)
            item.setForeground(Qt.transparent)
            self.tasks.setItem(index, col, item)
            widget, box = cell(col in (1, 4))
            widget.identity = identity
            if col == 0:
                box.addWidget(Elided(value, "account"))
                box.addWidget(Elided(extra, "", True))
            elif col == 1:
                box.addWidget(badge(value, variant))
                box.addStretch()
            elif col == 2:
                box.addWidget(Elided(value, "crmText"))
                if extra:
                    box.addWidget(Elided(extra, "cause"))
            elif col == 3:
                box.addWidget(Elided(value, "", True))
            else:
                box.addStretch()
                detail = QPushButton("收起" if expanded else "详情")
                detail.setObjectName("crmLink")
                detail.setIcon(icon("up" if expanded else "down", "#235fe2"))
                detail.clicked.connect(lambda _, i=index: self.expand_task_row(i, 0))
                box.addWidget(detail)
                for text, op in value:
                    button = QPushButton(text)
                    button.setObjectName("crmLink")
                    button.setProperty("stop", op == "cancel")
                    button.setEnabled(self.online())
                    button.clicked.connect(lambda _, r=subject, a=op: self.control_run(r, a))
                    box.addWidget(button)
            if old:
                old.hide()
            self.tasks.setCellWidget(index, col, widget)

    def _display_active(self, subject):
        assignment = subject.assignment
        observation = getattr(subject, "observation", {}) or {}
        point = observation.get("point") or {}
        attempt = assignment.get("attempt")
        suffix = f"第 {attempt} 次执行" if attempt else "当前执行"
        self.task_detail_title.setText(f"CRM #{assignment.get('task_id', '')} · {suffix}")
        step = getattr(subject, "node_progress", "") or "准备中"
        lines = [f"账号  {getattr(subject, 'masked_account', '') or '已脱敏'}",
                 f"当前步骤  {step}", f"平台反馈  {platform_feedback(subject)}"]
        at = sample_time(point.get("at"))
        if at:
            lines.append(f"采集时间  {at}")
        if observation.get("issue"):
            lines.append(f"执行提示  {feedback_label(observation['issue'])}")
        if subject.finished.is_set():
            lines.append("本机执行已结束，等待 CRM 确认回传。")
        pending = self.worker.desktop.pending.get(assignment.get("attempt_id"))
        if pending:
            operation = {"pause":"暂停", "resume":"继续", "cancel":"停止"}[pending["action"]]
            lines.append(f"已请求{operation}，等待回执。" if self.online() else f"已请求{operation}，连接恢复后核对结果。")
        if not self.online() and self.last_sync:
            lines.append("离线 · 最后同步 " + self.last_sync)
        text = "\n".join(lines)
        if self.task_detail_text.toPlainText() != text:
            scroll = self.task_detail_text.verticalScrollBar()
            position = scroll.value()
            self.task_detail_text.setPlainText(text)
            scroll.setValue(position)

    def show_log(self, item):
        title = f"CRM #{item['task_id']} · 第 {item['number']} 次执行"
        lines = [item["name"], f"平台反馈  {progress_text(item)}"]
        for key, label in (("stage","执行阶段"), ("issue","异常"),
                           ("at","反馈时间"), ("ended","结束时间"), ("archived","归档时间")):
            if item.get(key):
                lines.append(f"{label}  {feedback_label(item[key])}")
        lines.extend(item.get("log", []))
        if not self.history:
            lines.append("等待 CRM 处理，查看详情或日志后仍会保留。")
        elif item.get("decision"):
            lines.append({"handled":"已处理", "reviewed":"已复核", "retried":"已重试"}.get(item["decision"], ""))
        self.task_detail_title.setText(title)
        self.task_detail_text.setPlainText("\n".join(lines))

    def close_detail(self):
        index = self.expanded.row
        self.expanded.close()
        if index >= 0:
            self.render_row(index, self.visible_rows[index])

    def expand_task_row(self, row, column):
        if row == self.expanded.row:
            self.close_detail()
            return
        self.close_detail()
        subject = self.subject(row)
        if isinstance(subject, dict):
            self.show_log(subject)
        else:
            self._display_active(subject)
        self.expanded.open(row, 180)
        self.render_row(row, self.visible_rows[row])
        self.task_detail.raise_()

    def local_logs(self):
        from src.frame.common.qt_log_redirector import qt_logger
        from src.frame.dao.async_db_task_scheduler import AsyncTaskScheduler
        from src.frame.services.remote_diagnostics import collect
        profile = self.connection_template_profile()
        if self.expanded.row < 0:
            return
        item = self.subject(self.expanded.row)
        assignment = item if isinstance(item, dict) else item.assignment
        if not qt_logger.history or not profile or not assignment.get("attempt_id"):
            QMessageBox.information(self, "本机日志", "暂无该轮次的本机日志。")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"本机日志 · CRM #{assignment['task_id']}")
        dialog.resize(530, 340)
        box = QVBoxLayout(dialog)
        output = QPlainTextEdit("读取中…")
        output.setReadOnly(True)
        box.addWidget(output)

        def loaded(ok, message, rows):
            from PyQt5 import sip
            if sip.isdeleted(output):
                return
            if not ok:
                output.setPlainText("读取本机日志失败。")
                return
            output.setPlainText("\n".join(
                f"{datetime.fromtimestamp(r['at']):%m-%d %H:%M:%S}  {r['level']}  {r['phase']} · {r['kind']}"
                for r in rows) or "暂无该轮次的本机日志。")

        AsyncTaskScheduler().submit_task(collect, qt_logger.history, profile, assignment, finished_callback=loaded)
        dialog.exec_()
        dialog.deleteLater()

    def confirm_delivery(self, nonce):
        worker = self.worker
        if not worker or not worker.connection_profile:
            return
        spec = worker.deliveries.snapshot().get(nonce)
        if not spec or not reminder(spec):
            return
        if spec["state"] == "failed":
            box = QMessageBox(QMessageBox.Warning, "排查原因", self.deliveries.description(spec), parent=self)
            mark = box.addButton("标记本机已排查", QMessageBox.AcceptRole)
            box.addButton("返回", QMessageBox.RejectRole)
            box.exec_()
            if box.clickedButton() is not mark or worker is not self.worker:
                return
            try:
                worker.deliveries.mark_checked(nonce)
            except Exception:
                QMessageBox.warning(self, "标记未保存", "请检查本机存储空间与写入权限。")
            self.refresh_tasks()
            return
        dialog = QDialog(self)
        if not self.online():
            dialog.deleteLater()
            return
        dialog.setWindowTitle("确认 CRM 模板安装")
        layout = QFormLayout(dialog)
        label = QLabel(f"{spec['name']}  V{spec['number']}\n包含审核通过的插件。原版本和独立副本将保留。")
        label.setTextFormat(Qt.PlainText)
        layout.addRow(label)
        fields = {}
        if spec["slots"]:
            layout.addRow(QLabel("以下配置仅保存在本机，请核对地址和路径。"))
        for scope, key in spec["slots"]:
            field = QLineEdit()
            fields[scope, key] = field
            title = {"driver_path":"驱动程序路径",
                     "login_url":"登录地址", "workspace_url":"工作区地址"}.get(key, key)
            field.setPlaceholderText("HTTP 或 HTTPS 地址" if key.endswith("_url") else "本机文件完整路径")
            caption = QLabel(scope+" · "+title)
            caption.setTextFormat(Qt.PlainText)
            layout.addRow(caption, field)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("确认安装")
        buttons.button(QDialogButtonBox.Cancel).setText("稍后处理")
        reject = buttons.addButton("拒绝安装", QDialogButtonBox.ActionRole)
        reject.setProperty("role", "danger")
        def decline():
            confirm = QMessageBox(QMessageBox.Warning, "拒绝安装", "拒绝后需联系 CRM 管理员重新下发。", parent=dialog)
            confirm.setTextFormat(Qt.PlainText)
            yes = confirm.addButton("确认拒绝", QMessageBox.DestructiveRole)
            back = confirm.addButton("返回", QMessageBox.RejectRole)
            confirm.setDefaultButton(back)
            confirm.exec_()
            if confirm.clickedButton() is yes:
                dialog.done(2)
        reject.clicked.connect(decline)
        def accept():
            if any(not field.text().strip() for field in fields.values()):
                QMessageBox.warning(dialog, "缺少配置", "请填写所有设备专属配置。")
                return
            dialog.accept()
        buttons.accepted.connect(accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        result = dialog.exec_()
        if result in (QDialog.Accepted, 2) and (worker is not self.worker or not self.online()):
            QMessageBox.warning(self, "连接已断开", "本次操作未提交，重连后请重新核对。")
        elif result in (QDialog.Accepted, 2) and worker.connection_profile:
            worker.deliveries.decide(nonce, result == QDialog.Accepted,
                {k:v.text().strip() for k,v in fields.items()} if result == QDialog.Accepted else {})
            self.refresh_tasks()
        dialog.deleteLater()

    def start_worker(self, pairing=None):
        if self.worker and self.worker.isRunning():
            return
        if not self.lock.tryLock(0):
            self.status.setText("此电脑已有小怪兽 CRM 连接实例")
            return
        self.deliveries.reset()
        self.worker = ConnectionWorker(self.profile, self.manager, self.version, pairing=pairing, limits=self.limits)
        self.manager.managed_worker = self.worker
        self.status.setText("正在连接 CRM…")
        self.worker.status.connect(self.connection_status)
        self.category = "all"
        self.last_counts.clear()
        self.last_sync = ""
        self.remote_summary = []
        self.tasks.setRowCount(0)
        self.page = 1
        self.worker.catalog_changed.connect(self.deliveries.on_catalog_change)
        self.worker.intake.connect(self.sync_intake)
        self.worker.start_execution.connect(self.launch)
        self.worker.finished.connect(self.disconnected)
        self.connect_button.setEnabled(False)
        self.disconnect_button.setEnabled(True)
        self.worker.start()

    def connect_device(self):
        if not self.address.text().strip():
            self.status.setText("请填写 CRM 地址")
            return
        code = self.code.text().strip()
        if not code:
            try:
                saved = self.profile.load()
                if not saved.get("token") or self.address.text().strip().rstrip("/") != saved["address"].strip().rstrip("/"):
                    self.status.setText("请输入一次性设备绑定码")
                    return
            except Exception:
                self.status.setText("无法读取或保存设备绑定信息")
                return
            self.start_worker()
            return
        self.start_worker((self.address.text(), code, self.name.text(), None))
        self.code.clear()

    def launch(self, run, binding, credentials):
        try:
            start_remote(run, binding, credentials)
        except Exception:
            run.finish(False)
        finally:
            credentials.clear()

    def disconnected(self):
        self.remote_summary = []
        self.deliveries.update_instructions({})
        self.tasks.setRowCount(0)
        self.deliveries.reset()
        self.pause_button.setEnabled(False)
        self.pause_button.setText("暂停接新单")
        self.tabs.setCurrentWidget(self.setup_page)
        self.update_device(0)
        if not self.disconnect_button.isEnabled():
            self.status.setText("已断开，请重新连接后再接收任务")
            set_tone(self.status, "warning")
        self.lock.unlock()
        self.connect_button.setEnabled(True)
        self.disconnect_button.setEnabled(False)
        try:
            self.manager.management_required = bool(self.profile.load().get("token"))
            if not self.manager.management_required:
                self.manager.managed_worker = None
        except Exception:
            self.manager.management_required = True

    def stop_worker(self):
        if self.worker and self.worker.isRunning():
            text = f"断开将停止 {len(self.worker.active)} 项 CRM 任务。本地任务继续运行。只想停止接单，请选择“暂停接新单”。"
            if QMessageBox.warning(self, "断开并停止", text, QMessageBox.Ok | QMessageBox.Cancel,
                                   QMessageBox.Cancel) != QMessageBox.Ok:
                return
            self.worker.stop()
            self.pause_button.setEnabled(False)
            self.disconnect_button.setEnabled(False)
            self.status.setText("正在停止接入及尚在运行的 CRM 批次")

    def shutdown(self):
        self.deliveries.shutdown()
        if self.worker and self.worker.isRunning():
            self.worker.stop()
            self.worker.wait()
