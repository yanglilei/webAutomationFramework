"""CRM connection and managed operation status."""
import socket
import time
from pathlib import Path

from PyQt5.QtCore import QLockFile, QTimer, Qt, pyqtSignal
from PyQt5.QtWidgets import (QTabWidget, QDialog, QDialogButtonBox, QFormLayout, QHeaderView,
                             QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
                             QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from src.frame.services.crm_agent import ConnectionWorker, DeviceProfile
from src.frame.services.task_type_catalog import type_labels
from src.ui.ui_crm_deliveries import DeliveryPage
from src.frame.services.execution_service import task_manager
from src.frame.services.remote_execution import start_remote
from src.utils.sys_path_utils import SysPathUtils
from src.ui.widgets.desktop_style import CONTROLS, TABS, set_tone, use_theme


class CrmConnectionPage(QWidget):
    attention = pyqtSignal(str)

    def __init__(self, version):
        super().__init__()
        use_theme(self, CONTROLS + TABS)
        self.version = str(version)
        self.manager = task_manager()
        directory = Path(SysPathUtils.get_data_file_dir())
        self.profile = DeviceProfile(directory / "crm_device.bin")
        self.lock = QLockFile(str(directory / "crm_agent.lock"))
        self.lock.setStaleLockTime(0)
        self.worker = None
        self.remote_summary = []
        self.bound = False
        self.admin_accepts = True
        self.device_name = socket.gethostname()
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
        layout.setContentsMargins(22, 20, 22, 16)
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
        layout.addWidget(self.status)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.overview_page, self.setup_page = overview, setup = QWidget(), QWidget()
        self.tabs.addTab(overview, "本机运行")
        self.tabs.addTab(setup, "设备连接")
        self.tabs.setCurrentWidget(setup)
        overview_layout = QVBoxLayout(overview)
        overview_layout.setSpacing(14)
        self.overview = QLabel("等待设备连接")
        self.overview.setTextFormat(Qt.PlainText)
        self.overview.setWordWrap(True)
        self.overview.setProperty("heading", True)
        overview_layout.addWidget(self.overview)
        self.tasks = QTableWidget(0, 4)
        self.tasks.setHorizontalHeaderLabels(["任务 / 批次", "来源", "状态", "执行进度"])
        self.tasks.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.tasks.verticalHeader().hide()
        self.tasks.verticalHeader().setDefaultSectionSize(42)
        self.tasks.setAlternatingRowColors(True)
        self.tasks.setShowGrid(False)
        self.tasks.setEditTriggers(QTableWidget.NoEditTriggers)
        self.tasks.setSelectionBehavior(QTableWidget.SelectRows)
        overview_layout.addWidget(self.tasks, 1)
        self.empty = QLabel("当前没有运行任务")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setProperty("muted", True)
        self.empty.hide()
        overview_layout.addWidget(self.empty, 1)
        self.hint = QLabel("请先在“设备连接”中完成绑定")
        self.hint.setWordWrap(True)
        self.hint.setProperty("muted", True)
        overview_layout.addWidget(self.hint)
        settings = QVBoxLayout(setup)
        settings.addLayout(form)
        connection = QHBoxLayout()
        connection.addWidget(self.connect_button)
        connection.addStretch()
        connection.addWidget(self.disconnect_button)
        settings.addLayout(connection)
        settings.addStretch()
        self.deliveries = DeliveryPage(self.connection_template_profile, self)
        self.tabs.addTab(self.deliveries, "下发模板")
        self.tabs.currentChanged.connect(self._refresh_delivery_tab)
        timer = QTimer(self)
        timer.timeout.connect(self.refresh_tasks)
        timer.start(1000)
        try:
            saved = self.profile.load()
            if saved.get("token"):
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

    def _refresh_delivery_tab(self, index):
        if self.tabs.widget(index) is self.deliveries:
            self.deliveries.refresh()

    def connection_status(self, text):
        changed = text != self.status.text()
        self.status.setText(text)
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
        if not worker or not worker.isRunning():
            return
        if worker.paused_intake.is_set():
            worker.paused_intake.clear()
        else:
            worker.paused_intake.set()
        self.pause_button.setEnabled(False)
        self.pause_button.setText("等待同步…")

    def sync_intake(self, name, paused, admin_accepts):
        worker = self.worker
        if not worker or not worker.isRunning() or paused != worker.paused_intake.is_set():
            return
        if not self.bound:
            self.tabs.setCurrentIndex(0)
        self.bound = True
        self.device_name = name
        self.admin_accepts = admin_accepts
        self.pause_button.setText("恢复接单" if paused else "暂停接新单")
        self.pause_button.setEnabled(admin_accepts)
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
        return remote, local, local_slots, worker.capacity if worker else resource_pool.capacity

    def refresh_tasks(self):
        worker = self.worker
        if not worker:
            return
        remote, local, local_slots, capacity = self.occupancy()
        used = len(remote) + local_slots
        self.overview.setText(f"{self.device_name}    ·    占用 {used} / {capacity}    ·    "
                              f"CRM 任务 {len(remote)} 项    ·    本地占用 {local_slots} 个名额")
        if not worker.isRunning():
            hint = "连接已断开，请到设备连接检查连接"
        elif "正在重连" in self.status.text():
            hint = "正在恢复连接，超时失联的任务请在 CRM 工作台确认"
        elif not self.admin_accepts:
            hint = "管理员已暂停接单，请在 CRM 设备管理中恢复"
        elif worker.paused_intake.is_set():
            hint = "已暂停接收新任务，现有任务将继续运行并回传"
        elif not worker.automatic_bindings:
            hint = "等待 CRM 下发审核通过的运行包"
        else:
            hint = "任务由 CRM 统一管理，切换到本地任务不会中断执行" if used else "暂无任务，等待 CRM 自动派发"
        self.hint.setText(hint)
        rows = []
        labels = type_labels() if remote else {}
        for run in remote:
            status = "已结束" if run.finished.is_set() else ("暂停中" if run.pause_requested.is_set()
                      else "停止中" if run.stop_requested.is_set() else "执行中" if run.started.is_set() else "准备执行")
            template = run.assignment["template"]
            title = template.get("display_name") or labels.get(template["operation"], template["key"])
            if run.assignment.get("template_name"):
                title = f"{run.assignment['template_name']} V{run.assignment['template_version']}"
            held = getattr(run, "observation", {}).get("held")
            if held and not run.finished.is_set() and not run.stop_requested.is_set():
                minutes = int((time.monotonic() - run.held_since) / 60)
                outcome = "成功" if held == "success" else "失败"
                status = f"{outcome} · 保留窗口 {minutes} 分钟"
                if minutes >= 30:
                    status += " · 使用完请关闭窗口"
            rows.append((title, f"CRM #{run.assignment['task_id']}", status, "等待回传" if run.finished.is_set() else getattr(run, "node_progress", "准备中")))
        self.remote_summary = rows[:4]
        for run in local:
            status = "已结束" if run.finished.is_set() else ("暂停中" if run.pause_requested.is_set()
                      else "停止中" if run.stop_requested.is_set() else "执行中")
            done, failed = run.counts()
            rows.append((run.batch_no, "本地", status, f"{done} / {run.total} · 失败 {failed}"))
        self.tasks.setVisible(bool(rows))
        self.empty.setVisible(not rows)
        self.tasks.setRowCount(len(rows))
        for i, row in enumerate(rows):
            for j, value in enumerate(row):
                item = self.tasks.item(i, j)
                if item is None or item.text() != value:
                    self.tasks.setItem(i, j, QTableWidgetItem(value))

    def confirm_delivery(self, spec):
        worker = self.sender()
        if worker is not self.worker or not worker.connection_profile:
            return
        dialog = QDialog(self)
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
            title = {"browser_exe_position":"浏览器程序路径", "driver_path":"驱动程序路径",
                     "login_url":"登录地址", "workspace_url":"工作区地址"}.get(key, key)
            field.setPlaceholderText("HTTP 或 HTTPS 地址" if key.endswith("_url") else "本机文件完整路径")
            caption = QLabel(scope+" · "+title)
            caption.setTextFormat(Qt.PlainText)
            layout.addRow(caption, field)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("确认安装")
        buttons.button(QDialogButtonBox.Cancel).setText("拒绝安装")
        def accept():
            if any(not field.text().strip() for field in fields.values()):
                QMessageBox.warning(dialog, "缺少配置", "请填写所有设备专属配置。")
                return
            dialog.accept()
        buttons.accepted.connect(accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        accepted = dialog.exec_() == QDialog.Accepted
        if worker is self.worker:
            worker.deliveries.decide(spec["nonce"], accepted,
                {k:v.text().strip() for k,v in fields.items()} if accepted else {})
        dialog.deleteLater()

    def start_worker(self, pairing=None):
        if self.worker and self.worker.isRunning():
            return
        if not self.lock.tryLock(0):
            self.status.setText("此电脑已有小怪兽 CRM 连接实例")
            return
        self.deliveries.reset()
        self.worker = ConnectionWorker(self.profile, self.manager, self.version, pairing=pairing)
        self.manager.managed_worker = self.worker
        self.status.setText("正在连接 CRM…")
        self.worker.status.connect(self.connection_status)
        self.worker.delivery_prompt.connect(self.confirm_delivery)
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
        self.deliveries.reset()
        self.pause_button.setEnabled(False)
        self.pause_button.setText("暂停接新单")
        self.tabs.setCurrentIndex(1)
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
