import difflib
import json
from collections import Counter
from typing import Callable, List, Optional, Tuple

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QHeaderView,
                             QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit,
                             QPushButton, QVBoxLayout, QWidget)

from src.frame.services import batch_roster, local_schedule
from src.ui.running_center import ui_roster, batch_cards as cards
from src.frame.services.batch_service import BATCH_STATUS_LABELS, BatchService
from src.frame.services.snapshot_service import sync_conflicts
from src.frame.services.execution_service import task_manager
from src.frame.common import constants

from src.frame.base.ui.base_table_widget import BaseTableWidget, TableHeader, QueryField
from src.frame.dao.db_manager import db
from src.frame.services.task_type_catalog import TaskTypeTable
from src.ui.running_center.ui_batch_config import BatchConfigDialog
from src.ui.widgets.desktop_style import CONTROLS, desktop_theme, set_tone, use_theme


class UITaskBatch(TaskTypeTable, BaseTableWidget):
    """
    任务批次表
    """

    feedback_requested = pyqtSignal(str)
    retry_requested = pyqtSignal(int, list)
    start_requested = pyqtSignal(list)
    close_requested = pyqtSignal(list)
    retained_changed = pyqtSignal(bool)

    def __init__(self, run_mode: Optional[int] = None):
        self.run_mode = run_mode
        self.expansion = {}
        self.start_enabled = True
        self.retained = set()
        self._card_keys = {}
        self.failed_only = QCheckBox("仅看失败")
        self.timeout_only = QCheckBox("反馈超时")
        self.task_batch_dao = db.task_batch_dao
        self.execute_status_mapping = BATCH_STATUS_LABELS.copy()
        self.run_mode_mapping = {1: "全自动任务", 2: "半自动任务"}
        self._located_batch_id = None
        self._located_batch_no = ""
        self._focus_located_batch = False
        super().__init__(is_need_search=True, is_support_clear_all=False, is_support_export=False, is_support_add=False)
        self.watch_task_types()

    def init_ui(self):
        super().init_ui()
        use_theme(self, CONTROLS + cards.STYLE)
        desktop_theme().changed.connect(self._restore_style)
        self.main_layout.setContentsMargins(0, 13, 0, 0)
        self.main_layout.setSpacing(12)
        self.table.setObjectName("batchList")
        self.table.setAccessibleName("任务批次列表")
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
        self.table.setColumnWidth(0, 32)
        self.table.setColumnHidden(0, True)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.setSelectionMode(self.table.NoSelection)
        self.table.setEditTriggers(self.table.NoEditTriggers)
        self.table.cellDoubleClicked.disconnect(self.on_cell_double_clicked)
        self.table.setContextMenuPolicy(Qt.NoContextMenu)
        self.feedback = QFrame()
        self.feedback.setProperty("card", True)
        feedback_layout = QHBoxLayout(self.feedback)
        feedback_layout.setContentsMargins(10, 6, 10, 6)
        self.feedback_label = QLabel()
        self.feedback_label.setTextFormat(Qt.PlainText)
        self.feedback_label.setWordWrap(True)
        feedback_layout.addWidget(self.feedback_label, 1)
        self.leave_location = QPushButton("返回批次列表")
        self.leave_location.clicked.connect(self._leave_batch_location)
        feedback_layout.addWidget(self.leave_location)
        self.main_layout.insertWidget(1, self.feedback)
        self.feedback.hide()
        self.detail_panel = ui_roster.RosterDetailPanel(self)
        self.detail_panel.close_requested.connect(self._close_details)
        self.detail_panel.feedback_requested.connect(self.feedback_requested)
        self.detail_panel.retry_requested.connect(self._retry_from_details)
        self.detail_panel.hide()
        from src.ui.widgets.inline_detail import InlineDetail
        self.expanded = InlineDetail(self.table, self.detail_panel)
        self.failed_only.toggled.connect(self._query)
        self.timeout_only.toggled.connect(self._query)
        self.batch_delete_prompt = "确认删除已勾选的 {count} 个批次？Excel 任务须勾选整组且全部未启动。"
        self.refresh_running = QTimer(self)
        self.refresh_running.setInterval(3000)
        self.refresh_running.timeout.connect(self._refresh_running)
        self.refresh_running.start()

    def _control_options(self):
        menu = self.control_menu
        menu.clear()
        rows = self.get_selected_rows()

        def option(label, op):
            action = menu.addAction(label)
            action.triggered.connect(lambda: self._control(rows, label, op))
        if rows and all(r.get("interrupted_at") and r["execute_status"] == 1 for r in rows):
            if all(r["dispatch_state"] in ("confirm", "paused") for r in rows):
                option("确认恢复排队", "recover")
                option("取消未启动批次", "close")
            elif all(r["dispatch_state"] == "review" for r in rows):
                option("已核对，结束中断记录", "close")
        elif len(rows) == 1 and rows[0]["execute_status"] == 1:
            state = rows[0].get("dispatch_state")
            if state in ("queued", "paused"):
                option("取消本批", "cancel")
            if state == "running":
                option("停止本批", "stop")
            group = [r for r in self.current_page_records if r["group_no"] == rows[0].get("group_no")]
            if len(group) == rows[0].get("group_size", 0) and len(group) > 1:
                option("暂停后续批次", "pause")
                option("恢复后续批次", "resume")
                option("停止整组", "stop_group")
        if not menu.actions() or menu.actions()[-1].isSeparator():
            menu.addAction("请勾选一个调度中批次或同类中断记录").setEnabled(False)

    def _control(self, rows, label, op, confirmed=None):
        from src.frame.common.activate_manager import ActivationManager
        if op in ("recover", "resume") and constants.IS_NEED_ACTIVATION and not ActivationManager().is_activate():
            QMessageBox.warning(self, label, "请先激活软件")
            return
        msg = "\n".join(f"{r['task_tmpl_name']} · {r['batch_no']} · {r['total_user']} 人" for r in rows)
        scope = {"cancel":"仅取消本批。后续批次将继续排队。", "stop":"仅停止本批。后续批次将继续排队。",
                 "pause":"暂停本组尚未启动的批次并释放预留。已运行的账号继续执行。",
                 "resume":"本组已暂停的批次将重新等待名额。", "recover":"复查原名单后重新排队。",
                 "stop_group":"停止本组已提交的所有运行批次并取消后续排队。",
                 "close":"请先核对原执行结果，结束后不再自动执行。"}
        if confirmed is None and QMessageBox.question(
                self, label, msg + "\n\n" + scope[op] + "\n确认继续？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        manager = task_manager()
        actions = {r["id"]: r["dispatch_action"] for r in rows}

        def apply():
            if op == "close":
                local_schedule.close_interruption(db, actions)
            elif op == "recover":
                try:
                    manager.start_ids(list(actions), recover=actions, confirmed=confirmed)
                except batch_roster.StartConflict as exc:
                    return exc
            else:
                manager.schedule_command(rows[0]["batch_no"], rows[0]["action_id"], op)

        def finished(ok, message, result):
            self._dispatch_enabled(True)
            if isinstance(result, batch_roster.StartConflict):
                if QMessageBox.question(self, label, str(result), QMessageBox.Yes | QMessageBox.No,
                                        QMessageBox.No) == QMessageBox.Yes:
                    self._control(rows, label, op, result.conflicts)
                return
            if ok:
                self.clear_selection()
                QTimer.singleShot(250, self.async_refresh_table)
            else:
                QMessageBox.warning(self, label, message)

        if not self.control.isEnabled():
            return
        self._dispatch_enabled(False)
        self.async_task_scheduler.submit_task(apply, finished_callback=finished)

    def _dispatch_enabled(self, enabled):
        self.control.setEnabled(enabled)
        for button in self.table.findChildren(QPushButton):
            if button.property("dispatch"):
                button.setEnabled(enabled)

    def _refresh_running(self):
        if self.isVisible() and (self.timeout_only.isChecked() or self.retained != set(task_manager().retained_windows())
                                 or any(row["execute_status"] == 1 for row in self.current_page_records)):
            self.async_refresh_table()

    def _create_query_ui(self):
        line = QHBoxLayout()
        line.setSpacing(10)
        search = self.query_widgets["batch_no"] = QLineEdit()
        search.setObjectName("batchSearch")
        search.setPlaceholderText("项目、文件名或批次")
        search.setAccessibleName("搜索项目、模板、文件或批次")
        search.setClearButtonEnabled(True)
        search.setMinimumWidth(165)
        search.setMaximumWidth(240)
        search.setMinimumHeight(35)
        search.returnPressed.connect(self._query)
        search.textChanged.connect(lambda value: self._query() if not value else None)
        line.addWidget(search, 1)
        self.btn_query = cards.action("", self._query, "small", "search", "查询")
        line.addWidget(self.btn_query)
        state = self.query_widgets["execute_status"] = cards.StateFilter()
        state.setObjectName("batchState")
        state.setAccessibleName("批次状态")
        state.setMinimumHeight(35)
        state.setFixedWidth(123)
        state.addItem("全部状态", None)
        for name, code in self.get_query_fields()[-1].options:
            state.addItem(name, code)
        state.currentIndexChanged.connect(self._query)
        line.addWidget(state)
        line.addStretch(1)
        line.addWidget(self.failed_only)
        line.addWidget(self.timeout_only)
        self.expand_menu = cards.action("智能展开", style="small", symbol="down")
        menu = QMenu(self.expand_menu)
        menu.addAction("智能展开", self._restore_expansion)
        menu.addAction("全部展开", lambda: self._expand_page(True))
        menu.addAction("全部收起", lambda: self._expand_page(False))
        self.expand_menu.setMenu(menu)
        line.addWidget(self.expand_menu)
        self.multi = cards.action("批量操作", style="small")
        self.multi.setCheckable(True)
        self.multi.toggled.connect(self._toggle_bulk)
        line.addWidget(self.multi)
        return line

    def _query(self):
        self.page_num = 1
        self.table.verticalScrollBar().setValue(0)
        self.async_refresh_table()

    def _toggle_bulk(self, enabled):
        self.multi.setText("退出批量" if enabled else "批量操作")
        self.expand_menu.setEnabled(not enabled)
        self.table.setColumnHidden(0, not enabled)
        self.bulk.setVisible(enabled)
        if not enabled:
            self.clear_selection()
        self._render_groups()

    def create_toolbar_layout(self):
        line = QHBoxLayout()
        self.bulk = QWidget()
        bar = self.bulk_actions = QHBoxLayout(self.bulk)
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(6)
        select = QPushButton("批量选择")
        options = QMenu(select)
        options.addAction("全选本页", self.select_all_current_page)
        options.addAction("反选本页", self.invert_selection_current_page)
        options.addAction("清空选择", self.clear_selection)
        select.setMenu(options)
        bar.addWidget(select)
        self.lbl_selected = QLabel("已选 0 条")
        bar.addWidget(self.lbl_selected)
        bar.addStretch()
        self.control = QPushButton("调度与恢复")
        self.control_menu = QMenu(self.control)
        self.control.setMenu(self.control_menu)
        self.control_menu.aboutToShow.connect(self._control_options)
        bar.addWidget(self.control)
        bar.addWidget(cards.action("同步配置", self.sync_config))
        bar.addWidget(cards.action("批量删除", self.batch_delete, "stop"))
        line.addWidget(self.bulk)
        self.bulk.hide()
        return line

    def create_pagination_ui(self):
        line = QHBoxLayout()
        self.pagination = QWidget()
        pager = super().create_pagination_ui()
        pager.setContentsMargins(0, 0, 0, 0)
        pager.takeAt(pager.count() - 1)
        pager.insertStretch(1)
        self.le_page_num.setMaximumWidth(70)
        self.pagination.setLayout(pager)
        line.addWidget(self.pagination)
        self.pagination.hide()
        return line

    def update_pagination(self, total_count):
        super().update_pagination(total_count)
        self.pagination.setVisible(total_count > self.page_size or self.page_size != 10)

    def get_headers(self) -> List[TableHeader]:
        return [TableHeader("ID", "id", False), TableHeader("批次", "batch_no")]

    def build_query_condition(self) -> dict:
        if self._located_batch_id is not None:
            return {"batch_id": self._located_batch_id, "run_mode": self.run_mode}
        ret = super().build_query_condition()
        ret["run_mode"] = self.run_mode
        ret["failed"] = self.failed_only.isChecked()
        if self.timeout_only.isChecked():
            ret["feedback_timeout"] = True
        if ret.get("execute_status") in local_schedule.LABELS:
            ret["dispatch_state"] = ret["execute_status"]
            ret["execute_status"] = 1
        return ret

    def get_records(self, condition: dict, page=1, page_size=0) -> Tuple[List[dict], int]:
        records, count = self.task_batch_dao.local_page(condition, page, page_size or 10)
        from src.frame.services.local_feedback import timeout_records
        timeout_batches = Counter(r["batch_no"] for r in timeout_records())
        for record in records:
            if record["plan"]:
                record.update(ui_roster.roster_summary(record))
            record["feedback_timeout"] = timeout_batches[record["batch_no"]]
        return records, count

    def get_add_one_callable(self) -> Callable:
        return self.task_batch_dao.add_one

    def view_feedback(self):
        rows = self.get_selected_rows()
        if len(rows) != 1:
            QMessageBox.information(self, "查看反馈", "请选择一个批次")
            return
        self.feedback_requested.emit(rows[0]["batch_no"])

    def configure_selected(self, *, duplicate):
        rows = self.get_selected_rows()
        if len(rows) != 1:
            QMessageBox.warning(self, "提示", "请勾选一个任务批次")
            return
        self.configure_batch(rows[0]["id"], duplicate=duplicate)

    def configure_batch(self, batch_id, *, duplicate):
        try:
            if duplicate and constants.IS_NEED_ACTIVATION:
                from src.frame.common.activate_manager import ActivationManager
                if not ActivationManager().is_activate():
                    QMessageBox.warning(self, "提示", "请先激活软件")
                    return
            with db.get_db_connection() as conn:
                group = batch_roster.get_group(conn, batch_id)
            if group:
                saved_id = ui_roster.edit_group(self, group, duplicate)
                if saved_id:
                    self.clear_selection()
                    if duplicate:
                        self.show_batch(saved_id, self.task_batch_dao.get_by_id(saved_id)["batch_no"])
                    else:
                        self.async_refresh_table()
                return
            service = BatchService()
            draft = service.load_draft(batch_id, duplicate=duplicate)
            dialog = BatchConfigDialog(service, draft, duplicate=duplicate, parent=self)
            try:
                if dialog.exec_() == QDialog.Accepted:
                    self.clear_selection()
                    saved = self.task_batch_dao.get_by_id(dialog.batch_id)
                    message = "任务配置已保存。"
                    if duplicate and saved and self.run_mode in (None, saved["run_mode"]):
                        self.show_batch(saved["id"], saved["batch_no"])
                    else:
                        self.async_refresh_table()
                    if saved:
                        tab = self.run_mode_mapping.get(saved["run_mode"], "")
                        if duplicate:
                            message = f"新任务 {saved['batch_no']} 已加入「{tab}」待运行列表。"
                        elif self.run_mode not in (None, saved["run_mode"]):
                            message = f"任务配置已保存，任务已移至「{tab}」列表。"
                    QMessageBox.information(self, "保存成功", message)
            finally:
                dialog.deleteLater()
        except Exception as exc:
            QMessageBox.warning(self, "无法打开任务配置", str(exc))

    def sync_config(self):
        rows = self.get_selected_rows()
        if not rows:
            QMessageBox.warning(self, "提示", "请选择待运行批次")
            return
        service = BatchService()
        ids = [row["id"] for row in rows]
        manager = task_manager()
        options = ["保留批次独立修改（推荐）", "采用最新配置并清除独立修改"]
        choice, accepted = QInputDialog.getItem(self, "同步方式", "请选择独立修改的处理方式", options, 0, False)
        if not accepted:
            return
        keep = choice == options[0]
        try:
            with manager._registry_lock:
                manager.assert_available([row["batch_no"] for row in rows])
                proposals = service.preview_sync(ids, keep_overrides=keep)
            dialog = QDialog(self)
            dialog.setWindowTitle("批次配置同步确认")
            dialog.resize(850, 600)
            layout = QVBoxLayout(dialog)
            view = QPlainTextEdit()
            view.setReadOnly(True)
            lines = []
            for batch_id, old, new in proposals:
                lines.append(f"批次 ID {batch_id}")
                if old is None:
                    lines.append("旧版配置：保留已有的全局参数，使用当前模板及节点补齐未保存的历史配置。")
                elif keep and (old["overrides"] or old["node_overrides"]):
                    lines.append("已保留独立覆盖；如最新默认值与独立覆盖冲突，以批次独立修改为准。")
                    conflicts = sync_conflicts(old,new)
                    if conflicts:
                        lines.append("默认值已变化，保留批次覆盖：" + "、".join(conflicts))
                before = json.dumps(old or {}, ensure_ascii=False, indent=2, sort_keys=True).splitlines()
                after = json.dumps(new, ensure_ascii=False, indent=2, sort_keys=True).splitlines()
                lines.extend(difflib.unified_diff(before, after, fromfile="原快照", tofile="同步后", lineterm=""))
            view.setPlainText("\n".join(lines))
            layout.addWidget(view)
            buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
            buttons.accepted.connect(dialog.accept)
            buttons.rejected.connect(dialog.reject)
            layout.addWidget(buttons)
            if dialog.exec_() != QDialog.Accepted:
                return
            with manager._registry_lock:
                manager.assert_available([row["batch_no"] for row in rows])
                service.sync(proposals, keep_overrides=keep)
            self.async_refresh_table()
        except Exception as exc:
            QMessageBox.warning(self, "同步失败", str(exc))

    def get_update_callable(self) -> Callable:
        return self.update_pending_batch

    def update_pending_batch(self, batch_id, values):
        manager = task_manager()
        with manager._registry_lock:
            batch = self.task_batch_dao.get_by_id(batch_id)
            if not batch or batch["execute_status"] != 0:
                raise ValueError("仅待运行批次可编辑")
            manager.assert_available([batch["batch_no"]])
            return self.task_batch_dao.update_by_id(batch_id, {k:v for k,v in values.items()
                                                               if k in ("priority", "remark")})

    def get_delete_data_callable(self) -> Callable:
        return self.delete_available_batches

    def delete_available_batches(self, ids):
        manager = task_manager()
        with manager._registry_lock:
            rows = self.task_batch_dao.get_by_ids(ids)
            manager.assert_available([r["batch_no"] for r in rows])
            if any(r["execute_status"] == 1 for r in rows):
                raise ValueError("运行中的批次不可删除")
            return self.task_batch_dao.delete_by_ids(ids)

    def get_query_fields(self) -> List[QueryField]:
        return [QueryField('text', '搜索', 'batch_no'),
                QueryField('select', '状态', 'execute_status',
                            options=[(label, status) for status, label in self.execute_status_mapping.items()] +
                                    [(local_schedule.LABELS[s], s) for s in ("queued","paused","confirm","review")])]

    def _show_feedback(self, message, tone=""):
        self.feedback_label.setText(message)
        set_tone(self.feedback_label, tone)
        self.leave_location.setVisible(self._located_batch_id is not None)
        self.feedback.setVisible(bool(message))

    def _reset_batch_rows(self):
        self.clear_selection()
        self.page_num = 1
        self.table.clearSelection()
        self._close_details()
        self._clear_cards()
        super().render_table(True, "", ([], 0))

    def _clear_cards(self):
        # Qt defers removal of old index widgets. Hide them before painting card gaps.
        for index in range(self.table.rowCount()):
            for column in (0, 2):
                cell = self.table.cellWidget(index, column)
                if cell:
                    cell.hide()
        self._card_keys.clear()
        self.table.setRowCount(0)

    def _set_search_enabled(self, enabled):
        for control in (*self.query_widgets.values(), self.btn_query, self.failed_only, self.timeout_only,
                        self.le_page_num, self.cmb_page_size):
            control.setEnabled(enabled)
        if enabled:
            self.validate_page_num()
        else:
            self.btn_go.setEnabled(False)

    def show_batch(self, batch_id, batch_no):
        self._located_batch_id = batch_id
        self._located_batch_no = batch_no
        self._focus_located_batch = True
        self._reset_batch_rows()
        self._set_search_enabled(False)
        self._show_feedback(f"正在定位批次 {batch_no}…")
        self.leave_location.setFocus(Qt.OtherFocusReason)
        self.async_refresh_table()

    def _leave_batch_location(self):
        self._located_batch_id = None
        self._located_batch_no = ""
        self._focus_located_batch = False
        self._reset_batch_rows()
        self._set_search_enabled(True)
        self._show_feedback("正在加载批次…")
        self.query_widgets["batch_no"].setFocus(Qt.OtherFocusReason)
        self.async_refresh_table()

    def _restore_expansion(self):
        self.expand_menu.setText("智能展开")
        self.expansion.clear()
        self._render_groups()

    def _expand_page(self, expanded):
        self.expand_menu.setText("全部展开" if expanded else "全部收起")
        self.expansion.update({r["group_no"]: expanded for r in self.current_page_records if r["group_no"]})
        self._render_groups()

    def _toggle_group(self, key, expanded):
        self.expand_menu.setText("手动展开")
        self.expansion[key] = not expanded
        self._render_groups()

    def _details(self, record, reveal=True):
        if self.expanded.row >= 0 and self.detail_panel.record["id"] == record["id"]:
            self._close_details()
            return
        for index, item in enumerate(self.current_page_records):
            if item["id"] == record["id"] and not self.table.isRowHidden(index):
                cell = self.table.cellWidget(index, 2)
                if not cell or not cell.findChild(QPushButton, "batchDetail"):
                    return
                self.detail_panel.set_record(item)
                # A one-account batch should not leave a tall, empty nested table.
                footer = 0 if self.detail_panel.history.isHidden() else 52
                height = min(320, 122 + footer + self.detail_panel.table.rowCount() * 34)
                self.expanded.open(index, min(height, max(208, self.table.viewport().height()-78)), reveal)
                self._detail_icon(index, True)
                return

    def _detail_icon(self, index, opened):
        cell = self.table.cellWidget(index, 2)
        button = cell.findChild(QPushButton, "batchDetail") if cell else None
        if button:
            button.setText("收起" if opened else "详情")
            button.setIcon(cards.icon("up" if opened else "down", desktop_theme().color(cards.PRIMARY)))

    def _close_details(self):
        if self.expanded.row >= 0:
            self._detail_icon(self.expanded.row, False)
        self.expanded.close()

    def _retry_from_details(self, batch_id, rows):
        self._close_details()
        if constants.IS_NEED_ACTIVATION:
            from src.frame.common.activate_manager import ActivationManager
            if not ActivationManager().is_activate():
                QMessageBox.warning(self, "提示", "请先激活软件")
                return
        self.retry_requested.emit(batch_id, rows)

    def _restore_style(self):
        self._card_keys.clear()
        self._render_groups()

    def set_start_enabled(self, enabled):
        self.start_enabled = enabled
        for button in self.table.findChildren(QPushButton, "batchStart"):
            button.setEnabled(enabled)

    def _remove_pending(self, rows):
        ids = [r["id"] for r in rows]
        scope = f"整组 {len(ids)} 个批次" if len(ids) > 1 else "此批次"
        if QMessageBox.question(self, "删除待运行任务", f"确认删除{scope}？原名单文件不受影响。",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self._pending_delete_ids = ids
            self.do_delete(ids)

    def add_actions(self, layout, records, group, child=False):
        row = records[0]
        code = row["execute_status"]
        state = row["dispatch_state"]
        complete = len(records) >= row.get("group_size", 0)
        pending = [r for r in records if r["execute_status"] == 0]
        live = [r for r in records if r["execute_status"] == 1]

        def control(targets, title, op, style="link", symbol=None):
            button = cards.action(title, lambda: self._control(targets, title, op), style, symbol)
            button.setProperty("dispatch", True)
            button.setEnabled(self.control.isEnabled())
            layout.addWidget(button)

        if not group:
            if row["plan"]:
                detail = cards.action("详情", lambda: self._details(row), "link", "down")
                detail.setObjectName("batchDetail")
                layout.addWidget(detail)
            else:
                layout.addWidget(cards.action("执行反馈", lambda: self.feedback_requested.emit(row["batch_no"]), "link"))
        if group and complete and live and len({r["action_id"] for r in live}) == 1 and not any(
                r["interrupted_at"] for r in live):
            states = {r["dispatch_state"] for r in live}
            if "paused" in states:
                control(live, "恢复后续批次", "resume", "normal", "play")
            elif "queued" in states:
                control(live, "暂停后续批次", "pause", "normal", "pause")
            if states & {"queued", "running", "paused"}:
                control(live, "停止整组", "stop_group", "stop")
        elif not group and code == 1:
            if row["interrupted_at"]:
                if state in ("confirm", "paused"):
                    control(records, "恢复排队", "recover")
                    control(records, "取消", "close", "stop")
                elif state == "review":
                    control(records, "结束中断", "close")
            elif state == "running":
                control(records, "停止本批", "stop", "stop")
            elif state in ("queued", "paused"):
                control(records, "取消本批", "cancel", "small")
        retained = [r for r in records if r["batch_no"] in self.retained]
        if retained and (not group or not live):
            layout.addWidget(cards.action("关闭保留窗口", lambda: self.close_requested.emit(retained), "link"))
        if pending and not child and complete:
            if len(pending) == len(records) and all(r["action_id"] is None for r in records):
                layout.addWidget(cards.action("", lambda: self._remove_pending(records), "small", "trash",
                                              "删除整组" if group else "删除本批"))
                layout.addWidget(cards.action("编辑", lambda: self.configure_batch(row["id"], duplicate=False),
                                              "normal", "edit"))
            if not live:
                start = cards.action("开始运行" if len(pending) == len(records) else "运行剩余批次",
                                     lambda: self.start_requested.emit(pending), "start", "play")
                start.setEnabled(self.start_enabled)
                start.setObjectName("batchStart")
                layout.addWidget(start)
        if not child and not live and not pending:
            layout.addWidget(cards.action("复制创建", lambda: self.configure_batch(row["id"], duplicate=True),
                                          "normal", "add", "复制整组" if row.get("group_size",0) > 1 else "复制创建"))

    def _render_groups(self):
        self._close_details()
        groups = {}
        for i, record in enumerate(self.current_page_records):
            groups.setdefault(record["group_no"] or record["id"], []).append(i)
        manager = task_manager()
        messages = manager.schedule_messages()
        self.retained = set(manager.retained_windows())
        self.retained_changed.emit(any(r["batch_no"] in self.retained for r in self.current_page_records))
        for key, rows in groups.items():
            records = [self.current_page_records[i] for i in rows]
            for record in records:
                record["schedule"] = messages.get(record["batch_no"], "")
            active = any(r["execute_status"] in (0, 1) or r["fail_user"] for r in records)
            expanded = self.expansion.get(key, active)
            if self._focus_located_batch and len(rows) > 1:
                self.expansion[key] = expanded = True
            if self.multi.isChecked():
                expanded = True
            for index, i in enumerate(rows):
                hidden = index > 0 and not expanded
                self.table.setRowHidden(i, hidden)
                if hidden:
                    if i in self.selected_rows:
                        self._set_row_selected(i, False)
                    continue
                # Leave unchanged card widgets and keyboard focus intact between live updates.
                snapshot = tuple(r.copy() for r in records) if not index else records[index].copy()
                signature = (snapshot, index, expanded, self.multi.isChecked(), len(rows),
                             tuple(r["batch_no"] in self.retained for r in records) if not index
                             else records[index]["batch_no"] in self.retained, self._located_batch_id)
                if self._card_keys.get(i) == signature:
                    continue
                previous = self.table.cellWidget(i, 2)
                if previous:
                    previous.hide()
                cell = cards.card_row(self, records, index, expanded)
                self.table.setCellWidget(i, 2, cell)
                self.table.setRowHeight(i, cell.height())
                self._card_keys[i] = signature
        self.current_page_rows = {i for i in range(self.table.rowCount()) if not self.table.isRowHidden(i)}

    def render_table(self, status, msg, table_data):
        if not status:
            self._reset_batch_rows()
            self._focus_located_batch = False
            self._show_feedback(f"无法加载批次：{msg}", "error")
            return
        position = self.table.verticalScrollBar().value(), self.table.horizontalScrollBar().value()
        expanded = self.detail_panel.record if self.expanded.row >= 0 else None
        self._close_details()
        if [r["id"] for r in table_data[0]] != [r["id"] for r in self.current_page_records]:
            self._clear_cards()
        super().render_table(status, msg, table_data)
        for i in range(self.table.rowCount()):
            self.table.item(i, 2).setText("")
        self._render_groups()
        if expanded:
            self._details(expanded, reveal=False)
        self.table.verticalScrollBar().setValue(position[0])
        self.table.horizontalScrollBar().setValue(position[1])
        if self._located_batch_id is None:
            filters = self.build_query_condition()
            filtered = any(filters.get(k) is not None for k in ("batch_no", "execute_status", "feedback_timeout"))
            empty = "没有符合当前条件的批次。" if filtered or filters["failed"] else "暂无任务，点击右上角「快速创建」添加任务。"
            self._show_feedback("" if table_data[1] else empty)
            return
        if not self.current_page_records:
            self._focus_located_batch = False
            self._show_feedback(f"找不到批次 {self._located_batch_no}，它可能已删除或移到其他列表。", "warning")
            return
        self._show_feedback(f"已定位批次 {self._located_batch_no}")
        if self._focus_located_batch and self.isVisible():
            self.table.setCurrentCell(self._located_row(), 2)
            self.table.setFocus(Qt.OtherFocusReason)
            target = self.current_page_records[self._located_row()]
            if target.get("plan") and self.expanded.row < 0:
                self._details(target)
        self._focus_located_batch = False

    def _located_row(self):
        return next((i for i, row in enumerate(self.current_page_records) if row["id"] == self._located_batch_id), 0)
