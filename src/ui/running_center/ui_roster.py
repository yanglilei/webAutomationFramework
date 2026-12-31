"""原表行、执行历史与单批失败重试。"""
import json
from pathlib import Path

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFrame, QHeaderView, QHBoxLayout, QLabel,
                             QMessageBox, QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem,
                             QVBoxLayout, QWidget)
from openpyxl.utils.cell import coordinate_from_string

from src.frame.dao.db_manager import db
from src.frame.services import batch_roster, local_feedback
from src.frame.services.execution_service import task_manager


def roster_summary(record):
    source = json.loads(record["plan"])["source"]
    members = json.loads(record["members"])
    first, last = [coordinate_from_string(source[k])[1] for k in ("username_start_cell", "username_end_cell")]
    file_name = Path(source["workbook_addr"]).name
    bounds = f"第 {first}～{last} 行" if first != last else f"第 {first} 行"
    label = f"{file_name} · {source['sheet_name']} · {bounds}"
    account = members[0][2] if len(members) == 1 else ""
    if account:
        label += " · " + account
    rows = batch_roster.ranges(m[0] for m in members)
    display_rows = rows.replace(":", "～")
    return dict(file_name=file_name, account_label=account, group_bounds=bounds, source_label=label,
                source_rows=rows, row_bounds=f"第 {display_rows} 行" if rows else "无有效行",
                range_label=f"{file_name}\n原行 {display_rows}", range_tip=f"{label}\n本批原行 {rows}")


def describe(record):
    info = roster_summary(record)
    return info["source_label"], info["source_rows"]


class RosterDetailPanel(QFrame):
    """批次列表中的行下详情。保留原表行、实时结果和单批失败重试。"""
    retry_requested = pyqtSignal(int, list)
    close_requested = pyqtSignal()
    feedback_requested = pyqtSignal(str)
    log_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.record = None
        self.failures = {}
        self.setProperty("card", True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        heading = QHBoxLayout()
        self.title = QLabel()
        self.title.setProperty("heading", True)
        heading.addWidget(self.title, 1)
        self.filter = QComboBox()
        self.filter.setAccessibleName("按账号状态筛选")
        self.filter.addItems(["全部", "运行中", "反馈超时", "失败", "已停止", "成功"])
        self.filter.currentIndexChanged.connect(self.filter_rows)
        heading.addWidget(self.filter)
        self.old_logs = QComboBox()
        self.old_logs.setAccessibleName("查看历史轮次日志")
        self.old_logs.setMaximumWidth(150)
        self.old_logs.activated[int].connect(self.open_prior_log)
        heading.addWidget(self.old_logs)
        self.retry = QPushButton("重试勾选的失败账号")
        self.retry.setProperty("role", "primary")
        self.retry.clicked.connect(self.confirm_retry)
        self.retry.hide()
        close = QPushButton("收起详情")
        close.clicked.connect(self.close_requested)
        heading.addWidget(self.retry)
        feedback = QPushButton("执行反馈")
        feedback.setProperty("inlineLink", True)
        feedback.clicked.connect(lambda: self.feedback_requested.emit(self.record["batch_no"]))
        heading.addWidget(feedback)
        heading.addWidget(close)
        layout.addLayout(heading)
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(["重试", "原行", "账号", "状态", "当前步骤与反馈", "最后反馈", "操作", "日志"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        for column, width in ((0, 48), (1, 48), (3, 86), (5, 94), (6, 82), (7, 52)):
            self.table.horizontalHeader().setSectionResizeMode(column, QHeaderView.Fixed)
            self.table.setColumnWidth(column, width)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.setShowGrid(False)
        self.table.setMinimumHeight(86)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        layout.addWidget(self.table)
        self.history = QPlainTextEdit()
        self.history.setObjectName("attempts")
        self.history.setReadOnly(True)
        self.history.setFixedHeight(46)
        self.history.setPlaceholderText("执行历史")
        layout.addWidget(self.history)

    def open_prior_log(self, index):
        task_id = self.old_logs.itemData(index)
        self.old_logs.setCurrentIndex(0)
        if task_id:
            self.log_requested.emit(task_id)

    def filter_rows(self):
        selected = self.filter.currentText()
        count = 0
        for index in range(self.table.rowCount()):
            cell = self.table.item(index, 3)
            state = cell.text() if cell else ""
            visible = (selected == "全部" or selected == state
                       or (selected == "运行中" and state == "反馈超时"))
            self.table.setRowHidden(index, not visible)
            count += int(visible)
        total = self.table.rowCount()
        self.title.setText(f"账号明细  ·  {total} 人" if count == total else f"账号明细  ·  {count}/{total} 人")

    def set_record(self, record):
        same = self.record and self.record["id"] == record["id"] and self.record["action_id"] == record["action_id"]
        unchecked = {i for i, box in self.failures.items() if box.checkState() != Qt.Checked} if same else set()
        position = self.table.verticalScrollBar().value() if same else 0
        if not same:
            self.filter.setCurrentIndex(0)
        self.record = record
        members = json.loads(record["members"])
        self.title.setText(f"账号明细  ·  {len(members)} 人")
        self.title.setToolTip(describe(record)[0])
        with db.get_db_connection() as conn:
            attempts = conn.execute(f"""SELECT a.action_id,a.sheet_row,a.result,a.task_id,
                    r.step,r.message,r.execution,time(r.sampled_at,'localtime') feedback_time,
                    ({local_feedback.ELAPSED_SQL}) >= ? timed_out
                FROM tb_local_attempt a LEFT JOIN tb_latest_feedback r ON r.task_id=a.task_id
                WHERE a.batch_id=? ORDER BY a.action_id,a.sheet_row""",
                (local_feedback.load_timeout_minutes(conn),record["id"])).fetchall()
            latest = batch_roster.latest(conn, record["id"])
            prior = conn.execute("""SELECT sheet_row,task_id,datetime(finished_at,'localtime') ended
                FROM tb_local_account_history WHERE batch_id=? ORDER BY id""",(record["id"],)).fetchall()
        queue = task_manager().replay_queue(record["batch_no"]) if record["execute_status"] == 1 else None
        waiting = queue.waiting() if queue else {}
        history, recent = {}, {}
        for attempt in attempts:
            history.setdefault(attempt["action_id"], {})[attempt["sheet_row"]] = attempt
            recent[attempt["sheet_row"]] = attempt
        log_options = [(f"第 {r['sheet_row']} 行 · {r['ended']} 停止", r["task_id"]) for r in prior]
        for n, attempt in enumerate(history.values(), 1):
            for i, r in attempt.items():
                if r["task_id"] and recent[i] is not r:
                    log_options.append((f"第 {i} 行 · 第 {n} 轮", r["task_id"]))
        if log_options != getattr(self, "_log_options", None):
            self._log_options = log_options
            self.old_logs.clear()
            self.old_logs.addItem("历史日志")
            for label, task_id in log_options:
                self.old_logs.addItem(label, task_id)
            self.old_logs.setVisible(bool(log_options))
        self.table.setRowCount(0)
        self.table.setRowCount(len(members))
        self.table.setColumnHidden(0, record["execute_status"] != 2 or not any(v == 0 for v in latest.values()))
        self.failures = {}
        for index, (row, _, account) in enumerate(members):
            value = latest.get(row)
            current = recent.get(row)
            state = {0: "失败", 1: "成功", 2: "已停止"}.get(value, "待运行")
            if current and current["execution"] == "已停止":
                state = "已停止"
            active = (current and record["execute_status"] == 1 and current["action_id"] == record["action_id"]
                      and current["result"] is None)
            if active:
                state = current["execution"] or "等待启动"
                if current["timed_out"]:
                    state = "反馈超时"
                if current["execution"] == "运行中" and record.get("dispatch_state") == "running":
                    button = QPushButton("停止")
                    button.setProperty("inlineLink", True)
                    button.clicked.connect(lambda _, r=row, tid=current["task_id"]: self.stop_one(r, tid))
                    self.table.setCellWidget(index, 6, button)
            elif row not in latest and record["execute_status"] != 0:
                state = "已跳过" if not current else "未完成"
            if (queue and current and state == "已停止" and value in (0, 2)
                    and current["action_id"] == record["action_id"]):
                cancel = waiting.get(row) == current["task_id"]
                if cancel:
                    state = "排队中"
                button = QPushButton("取消等待" if cancel else "重新执行")
                button.setProperty("inlineLink", True)
                button.clicked.connect(lambda _, r=row, tid=current["task_id"], c=cancel:
                                       self.request_replay(r, tid, c))
                self.table.setCellWidget(index, 6, button)
            if value == 0 and record["execute_status"] == 2:
                check = QTableWidgetItem()
                check.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
                check.setCheckState(Qt.Unchecked if row in unchecked else Qt.Checked)
                self.table.setItem(index, 0, check)
                self.failures[row] = check
            if value in (0, 2) and record["execute_status"] == 2:
                button = QPushButton("重新执行")
                button.setProperty("inlineLink", True)
                button.clicked.connect(lambda _, r=row: self.confirm_retry(rows=[r]))
                self.table.setCellWidget(index, 6, button)
            if current and current["task_id"]:
                logs = QPushButton("查看")
                logs.setProperty("inlineLink", True)
                logs.clicked.connect(lambda _, tid=current["task_id"]: self.log_requested.emit(tid))
                self.table.setCellWidget(index, 7, logs)
            step = " · ".join(filter(None, [current["step"], current["message"]])) if current else ""
            at = current["feedback_time"] if current else ""
            for col, text in enumerate((str(row), account, state, step or "—", at or "—"), 1):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                if col == 3 and text in ("反馈超时", "失败"):
                    from PyQt5.QtGui import QColor
                    item.setForeground(QColor("#975600" if text == "反馈超时" else "#aa261e"))
                self.table.setItem(index, col, item)
        self.filter_rows()
        self.table.verticalScrollBar().setValue(position)
        lines = []
        for n, attempt in enumerate(history.values()):
            name = f"第 {n} 次重试" if n else "首次执行"
            values = [r["result"] for r in attempt.values()]
            failed = batch_roster.ranges(i for i, r in attempt.items() if r["result"] == 0)
            lines.append(f"{name} · {len(values)} 人 · 成功 {values.count(1)} · 失败 {values.count(0)}"
                         + (f"（原行 {failed}）" if failed else "")
                         + (f" · 停止 {values.count(2)}" if 2 in values else ""))
        plan = json.loads(record["plan"])
        if plan["blanks"]:
            lines.append("空行跳过 · " + batch_roster.ranges(plan["blanks"]))
        for key, reason in (("missing", "缺项"), ("busy", "已提交"), ("pending", "待运行重复")):
            lines.extend(f"{reason} · 第 {i} 行 · {why}" for i, why in plan[key].items())
        lines.extend(json.loads(record["skipped"]))
        lines.extend(f"原表第 {r['sheet_row']} 行 · {r['ended']} 已停止，随后重新执行" for r in prior)
        self.history.setVisible(bool(lines))
        self.history.setPlainText("\n".join(lines))
        self.retry.setVisible(bool(self.failures))

    def request_replay(self, row, task_id, cancel):
        from src.frame.common import constants
        queue = task_manager().replay_queue(self.record["batch_no"])
        if not cancel:
            if constants.IS_NEED_ACTIVATION:
                from src.frame.common.activate_manager import ActivationManager
                if not ActivationManager().is_activate():
                    QMessageBox.warning(self, "提示", "请先激活软件")
                    return
            if QMessageBox.question(self, "重新执行", f"重新读取原表第 {row} 行？名额不足时将自动排队。",
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
        if not queue or not queue.change(row, task_id, cancel):
            QMessageBox.information(self, "执行已变化", "该批次或账号状态已经变化，请刷新后核对。")
        else:
            self.set_record(self.record)

    def stop_one(self, row, task_id):
        batch = self.record["batch_no"]
        if QMessageBox.question(self, "停止账号", f"停止原表第 {row} 行？其他账号继续运行。",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            if not task_manager().stop_local_account(batch, task_id):
                QMessageBox.information(self, "无法停止", "该执行已结束或当前节点不支持停止，请刷新后核对。")

    def confirm_retry(self, checked=False, *, rows=None):
        batch_id = self.record["id"]
        rows = rows or [row for row, item in self.failures.items() if item.checkState() == Qt.Checked]
        if not rows:
            QMessageBox.information(self, "失败重试", "请先勾选失败账号。")
            return
        if QMessageBox.question(self, "失败重试", f"从原表重新读取第 {batch_roster.ranges(rows)} 行并重试？",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self.retry_requested.emit(batch_id, rows)


def edit_group(parent, group, duplicate):
    from src.ui.config_center.ui_quick_create import QuickCreatePage

    class Editor(QDialog):
        def reject(self):
            if not form.submitting:
                super().reject()

    dialog = Editor(parent)
    dialog.setWindowTitle("复制创建" if duplicate else "编辑待运行任务")
    dialog.resize(970, 705)
    form = QuickCreatePage()
    QVBoxLayout(dialog).addWidget(form)
    form.batch_open_requested.connect(lambda _: dialog.accept())
    try:
        form.load_group(group, duplicate)
        if dialog.exec_() == QDialog.Accepted:
            return form.last_batch_id
    finally:
        form.review_timer.stop()
        form.review_revision += 1
        dialog.deleteLater()


class RosterDialog(QDialog):
    def __init__(self, record, parent):
        super().__init__(parent)
        self.setWindowTitle("批次详情与执行历史")
        self.resize(725, 545)
        layout = QVBoxLayout(self)
        label, rows = describe(record)
        title = QLabel()
        title.setTextFormat(Qt.PlainText)
        title.setWordWrap(True)
        title.setText(f"{record['batch_no']}  ·  {label}\n创建时纳入的原表行    {rows}")
        layout.addWidget(title)
        with db.get_db_connection() as conn:
            conn.execute("BEGIN")
            attempts = conn.execute("""SELECT a.action_id,a.sheet_row,a.result,a.started_at,a.finished_at,
                    f.step,f.message,f.status FROM tb_local_attempt a
                LEFT JOIN tb_latest_feedback f ON f.task_id=a.task_id
                WHERE a.batch_id=? ORDER BY a.action_id,a.sheet_row""", (record["id"],)).fetchall()
            latest = batch_roster.latest(conn, record["id"])
        members = json.loads(record["members"])
        history = {}
        for attempt in attempts:
            history.setdefault(attempt["action_id"], {})[attempt["sheet_row"]] = attempt
        table = self.table = QTableWidget(len(members), 4)
        table.setHorizontalHeaderLabels(["重试", "原表行", "脱敏账号", "最新结果"])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        table.verticalHeader().hide()
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setAlternatingRowColors(True)
        self.failures = {}
        for index, (row, _, account) in enumerate(members):
            value = latest.get(row)
            state = {0:"失败", 1:"成功", 2:"已停止"}.get(value, "待运行")
            current = history.get(record["action_id"], {}).get(row)
            if record["execute_status"] == 1 and current and current["result"] is None:
                state = "重试中" if len(history) > 1 else "已提交"
            elif row not in latest and record["execute_status"] != 0:
                state = "已跳过" if not any(row in h for h in history.values()) else "未完成"
            if value == 0 and record["execute_status"] == 2:
                check = QTableWidgetItem()
                check.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
                check.setCheckState(Qt.Checked)
                table.setItem(index, 0, check)
                self.failures[row] = check
            for col, text in enumerate((str(row), account, state), 1):
                table.setItem(index, col, QTableWidgetItem(text))
        layout.addWidget(table, 1)
        lines = []
        for n, attempt in enumerate(history.values()):
            name = f"第 {n} 次重试" if n else "首次执行"
            values = [r["result"] for r in attempt.values()]
            failed = batch_roster.ranges(i for i, r in attempt.items() if r["result"] == 0)
            lines.append(f"{name} · {next(iter(attempt.values()))['started_at']} UTC · {len(values)} 人"
                         f" · 成功 {values.count(1)} · 失败 {values.count(0)}" + (f"（原行 {failed}）" if failed else ""))
            for row, result in attempt.items():
                if result["result"] == 0:
                    reason = " · ".join(str(result[key]) for key in ("step", "status", "message") if result[key])
                    if reason:
                        lines.append(f"第 {row} 行 · 最后反馈 · {reason}")
        plan = json.loads(record["plan"])
        if plan["blanks"]:
            lines.append("空行跳过 · " + batch_roster.ranges(plan["blanks"]))
        for key, reason in (("missing","缺项"), ("busy","已提交"), ("pending","待运行重复")):
            lines.extend(f"{reason} · 第 {i} 行 · {why}" for i, why in plan[key].items())
        lines.extend(json.loads(record["skipped"]))
        log = QPlainTextEdit()
        log.setReadOnly(True)
        log.setPlainText("\n".join(lines) or "暂无执行历史或跳过记录")
        log.setMaximumHeight(130)
        layout.addWidget(log)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        if self.failures:
            retry = QPushButton("重试勾选的失败账号")
            buttons.addButton(retry, QDialogButtonBox.ActionRole)
            retry.clicked.connect(self.confirm)
        layout.addWidget(buttons)

    def confirm(self):
        self.rows = [row for row, item in self.failures.items() if item.checkState() == Qt.Checked]
        if not self.rows:
            QMessageBox.information(self, "失败重试", "请先勾选失败账号。")
            return
        if QMessageBox.question(self, "失败重试", f"从原表重新读取第 {batch_roster.ranges(self.rows)} 行并重试？",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self.accept()
