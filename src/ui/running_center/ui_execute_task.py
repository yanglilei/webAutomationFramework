from typing import Optional, List

from PyQt5.QtWidgets import QPushButton, QVBoxLayout, QHBoxLayout, QMessageBox, QWidget

from src.frame.base.ui.base_ui import BaseTabWidget, TabWidgetInfo
from src.ui.widgets.desktop_style import CONTROLS, TABS, use_theme
from src.frame.common.activate_manager import ActivationManager
from src.frame.common.qt_log_redirector import LOG
from src.frame.dao.async_db_task_scheduler import AsyncTaskScheduler
from src.frame.dao.db_manager import db
from src.frame.services.execution_service import task_manager
from src.frame.services.batch_roster import StartConflict
from src.ui.running_center.ui_scheduled_task import UIScheduledTask
from src.ui.running_center.ui_task_batch import UITaskBatch


class FullAutomaticTaskPage(QWidget):
    """卡片操作与批量操作共用同一提交、查重和激活检查。"""
    run_mode = 1

    def __init__(self):
        super().__init__()
        self.async_task_executor = AsyncTaskScheduler()
        self.task_manager = task_manager()
        self.activation_manager = ActivationManager()
        self.activation_manager.activation_status_changed.connect(self.on_activation_status_changed)
        self._active = True
        self._submitting = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        table = self.tbl_task_batch = UITaskBatch(self.run_mode)
        layout.addWidget(table)
        self.btn_start = QPushButton("开始运行")
        self.btn_start.setProperty("role", "primary")
        self.btn_start.clicked.connect(self.on_start_clicked)
        self.btn_free = QPushButton("关闭保留窗口")
        self.btn_free.clicked.connect(lambda: self.on_free_resource())
        self.btn_free.hide()
        table.bulk_actions.addWidget(self.btn_free)
        table.bulk_actions.addWidget(self.btn_start)
        table.start_requested.connect(self.start_rows)
        table.close_requested.connect(self.on_free_resource)
        table.retained_changed.connect(self.btn_free.setVisible)
        table.retry_requested.connect(self.retry_rows)

    def on_activation_status_changed(self, status, msg):
        self._active = bool(status)
        self._update_start()

    def _update_start(self):
        enabled = self._active and not self._submitting
        self.btn_start.setEnabled(enabled)
        self.tbl_task_batch.set_start_enabled(enabled)

    def on_start_clicked(self):
        rows = self.tbl_task_batch.get_selected_rows()
        if not rows:
            QMessageBox.warning(self, "提示", "请选择要运行的批次")
            return
        self.start_rows(rows)

    def start_rows(self, rows):
        if not self.btn_start.isEnabled():
            return
        rows = list(rows)
        rows.sort(key=lambda row: (row.get("group_no") or "", row.get("ordinal") or row["id"]))
        self._submit([row["id"] for row in rows])

    def retry_rows(self, batch_id, rows):
        if self.btn_start.isEnabled():
            self._submit([batch_id], rows)

    def _submit(self, ids, retry=None, confirmed=None):
        self._submitting = True
        self._update_start()
        self.async_task_executor.submit_task(self.start_task_batches, ids, retry, confirmed,
                                             finished_callback=self.on_start_task_batches)

    def has_running_task(self) -> bool:
        return self.task_manager.is_running

    def start_task_batches(self, batch_ids, retry=None, confirmed=None):
        try:
            self.task_manager.start_ids(batch_ids, retry_rows=retry, confirmed=confirmed)
            return True, "成功"
        except StartConflict as exc:
            return False, str(exc), batch_ids, retry, exc.conflicts
        except Exception as exc:
            return False, str(exc)

    def on_start_task_batches(self, status, msg, payloads):
        self._submitting = False
        self._update_start()
        if status and len(payloads) == 5:
            if QMessageBox.question(self, "重复账号复核", payloads[1], QMessageBox.Yes | QMessageBox.No,
                                    QMessageBox.No) == QMessageBox.Yes:
                self._submit(*payloads[2:])
            return
        if not status or not payloads[0]:
            QMessageBox.warning(self, "未提交任务", payloads[1] if status else msg)
            return
        self.tbl_task_batch.clear_selection()
        self.tbl_task_batch.async_refresh_table()
        self.tbl_task_batch._show_feedback("已提交，执行结果可在批次详情中查看。", "success")

    def on_free_resource(self, rows=None):
        if rows is None:
            rows = self.tbl_task_batch.get_selected_rows()
        retained = self.task_manager.retained_windows()
        targets = [r["batch_no"] for r in rows if r["batch_no"] in retained]
        if not targets:
            self.tbl_task_batch.async_refresh_table()
            QMessageBox.information(self, "关闭保留窗口", "当前没有等待关闭的窗口。")
            return
        if QMessageBox.warning(self, "关闭保留窗口",
                               f"确认关闭 {len(targets)} 个批次保留的浏览器窗口？未保存的网页内容会丢失。",
                               QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self.btn_free.setEnabled(False)
        self.async_task_executor.submit_task(self.task_manager.free_resource, targets, retained=retained,
                                             finished_callback=self.on_free_resource_finished)

    def on_free_resource_finished(self, status, msg, payloads):
        self.btn_free.setEnabled(True)
        self.tbl_task_batch.async_refresh_table()
        if status:
            QMessageBox.information(self, "关闭保留窗口", payloads)
        else:
            QMessageBox.critical(self, "关闭失败", msg)


class SemiAutomaticTaskPage(FullAutomaticTaskPage):
    run_mode = 2

    def __init__(self):
        super().__init__()
        self.btn_startup = self.btn_start
        self.btn_startup.setText("启动任务")


class ScheduledTaskPage(QWidget):
    """定时任务页面"""

    def __init__(self):
        super().__init__()
        # 释放资源按钮
        self.btn_free = None
        # 全自动模式
        self.run_mode = 1
        # 开启批次运行按钮
        self.btn_start: Optional[QPushButton] = None
        # 强制终止按钮
        self.btn_force_terminate: Optional[QPushButton] = None
        # 表格
        self.tbl_scheduled_task: Optional[UITaskBatch] = None
        # 异步任务执行器
        self.async_task_executor: AsyncTaskScheduler = AsyncTaskScheduler()
        # 任务管理器
        self.task_manager = task_manager()
        # 激活管理器
        self.activation_manager = ActivationManager()
        self.activation_manager.activation_status_changed.connect(self.on_activation_status_changed)
        # 初始化UI
        self.init_ui()

    def init_ui(self):
        main_layout = QVBoxLayout()
        ##### 按钮区域 #####
        ly_buttons = QHBoxLayout()
        self.btn_start = QPushButton("启动任务")
        self.btn_force_terminate = QPushButton("停止任务")
        self.btn_free = QPushButton("释放资源")
        ly_buttons.addWidget(self.btn_start)
        ly_buttons.addWidget(self.btn_force_terminate)
        ly_buttons.addWidget(self.btn_free)

        self.btn_start.clicked.connect(self.on_start_clicked)
        self.btn_force_terminate.clicked.connect(self.on_force_terminate_clicked)
        self.btn_free.clicked.connect(self.on_free_resource)
        ##### 表格区域 #####
        self.tbl_scheduled_task = UIScheduledTask()

        ##### 添加到主布局 #####
        main_layout.addLayout(ly_buttons)
        main_layout.addWidget(self.tbl_scheduled_task)
        self.setLayout(main_layout)

    def on_activation_status_changed(self, status, msg):
        self.btn_start.setEnabled(status)

    def on_start_clicked(self):
        self.btn_start.setEnabled(False)
        # 1.校验
        rows = self.tbl_scheduled_task.get_selected_rows()
        if not rows:
            QMessageBox.warning(self, "提示", "请选择要运行的批次")
            return
        batch_ids = [row.get("id") for row in rows]
        # 异步查询后执行批次
        self.async_task_executor.submit_task(self.start_task_batches, batch_ids,
                                             finished_callback=self.on_start_task_batches)

    def has_running_task(self) -> bool:
        return self.task_manager.is_running

    def start_task_batches(self, batch_ids):
        try:
            self.task_manager.start_ids(batch_ids)
            return True, "成功"
        except Exception as exc:
            LOG.exception("启动任务批次失败")
            return False, str(exc)

    def on_start_task_batches(self, status, msg, payloads):
        self.btn_start.setEnabled(True)
        LOG.debug(f"任务批次启动结果：{status}，{msg}，{payloads}")
        if status:
            if not payloads[0]:
                QMessageBox.critical(self, "错误", f"任务启动失败：{payloads[1]}")
            else:
                QMessageBox.information(self, "提示", "任务启动成功，具体请查看运行日志！")
        else:
            QMessageBox.critical(self, "错误", f"任务启动失败：{msg}")

    def on_force_terminate_clicked(self):
        """
        停止任务
        """
        rows = self.tbl_scheduled_task.get_selected_rows()
        if not rows:
            QMessageBox.warning(self, "提示", "请选择要强制终止的批次")
            return

        for row in rows:
            batch_no = row.get("batch_no")
            self.async_task_executor.submit_task(self.task_manager.terminate_task, batch_no)
            # self.task_manager.terminate_task(batch_no)
        QMessageBox.information(self, "提示", "已发送强制终止信号，请刷新任务状态！")

    def on_free_resource(self):
        """
        释放资源
        :return:
        """
        rows = self.tbl_scheduled_task.get_selected_rows()
        if not rows:
            QMessageBox.warning(self, "提示", "请选择要释放的批次")
            return
        else:
            val = QMessageBox.warning(self, "提示", "请确认是否要释放资源？", QMessageBox.Yes | QMessageBox.No)
            if val != QMessageBox.Yes:
                return

            batch_ids = [row["id"] for row in rows]
            self.btn_free.setText("正在释放…")
            self.btn_free.setEnabled(False)
            self.async_task_executor.submit_task(self._release_selected_batches, batch_ids,
                                                 finished_callback=self.on_free_resource_finished)

    def _release_selected_batches(self, batch_ids):
        # 与本页启动入口使用相同的任务批次 ID，表格中没有 batch_no 列。
        batches = (db.task_batch_dao.get_by_id(batch_id) for batch_id in batch_ids)
        numbers = [batch["batch_no"] for batch in batches if batch and batch.get("batch_no")]
        if not numbers:
            return "所选批次当前没有待释放的资源。"
        return self.task_manager.free_resource(numbers)

    def on_free_resource_finished(self, status, msg, payloads):
        """
        释放资源完成
        :param status:
        :param msg:
        :param payloads:
        :return:
        """
        self.btn_free.setText("释放资源")
        self.btn_free.setEnabled(True)
        if status:
            QMessageBox.information(self, "提示", payloads)
        else:
            QMessageBox.critical(self, "错误", f"释放资源失败：{msg}")


class UIExecuteTask(BaseTabWidget):
    """执行任务页面"""

    def __init__(self):
        self.running_status = False
        self.full_automation_task_page: Optional[FullAutomaticTaskPage] = None
        self.semi_automation_task_page: Optional[SemiAutomaticTaskPage] = None
        self.scheduled_task_page: Optional[ScheduledTaskPage] = None

        super().__init__()
        use_theme(self, CONTROLS + TABS)

    def add_tab_widgets(self) -> List[TabWidgetInfo]:
        self.full_automation_task_page = FullAutomaticTaskPage()
        self.semi_automation_task_page = SemiAutomaticTaskPage()
        self.scheduled_task_page = ScheduledTaskPage()
        return [TabWidgetInfo("全自动", self.full_automation_task_page),
                TabWidgetInfo("半自动", self.semi_automation_task_page),
                TabWidgetInfo("定时任务", self.scheduled_task_page)
                ]

    def has_running_task(self):
        return self.semi_automation_task_page.has_running_task() or self.full_automation_task_page.has_running_task()
