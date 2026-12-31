"""Read-only CRM versions and explicit local copies."""
from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtWidgets import (QScrollArea, QStackedLayout, QWidget, QHBoxLayout, QCheckBox, QDialog, QDialogButtonBox, QHeaderView, QLabel,
                             QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout)

from src.frame.base.ui.base_table_widget import BaseTableWidget, QueryField, TableHeader
from src.frame.common.exceptions import BusinessException
from src.frame.services.crm_local_copy import binding, copy_received, list_received
from src.frame.services.task_type_catalog import type_labels
from src.frame.services.template_service import TemplateService
from src.ui.widgets.desktop_style import style_table_filters
from src.ui.widgets.crm_widgets import badge, card, label, Elided


def reminder(item):
    if item.get("state") in ("confirm", "parameters"):
        return item["state"]
    if (item.get("state") == "failed" and not item.get("checked")
            and item.get("reason") in ("dependency", "storage")):
        return "failed"
    return None


class CopyJob(QThread):
    progress = pyqtSignal(str)

    def __init__(self, rows, enable, identity, parent):
        super().__init__(parent)
        self.rows, self.enable, self.identity = rows, enable, identity
        self.copied, self.failed = [], []

    def run(self):
        for index, row in enumerate(self.rows, 1):
            if self.isInterruptionRequested():
                break
            self.progress.emit(f"正在复制 {index} / {len(self.rows)}")
            try:
                self.copied.append(copy_received(row, self.enable, self.identity))
            except BusinessException as exc:
                self.failed.append((row, str(exc)))
            except (ValueError, KeyError, ImportError):
                self.failed.append((row, "请核对版本、插件依赖及本机配置"))
            except OSError:
                self.failed.append((row, "请检查组件文件及目录权限"))
            except Exception:
                self.failed.append((row, "本地保存失败，请核对后重试"))


class DeliveryPage(BaseTableWidget):
    batch_delete_label = None
    changed = pyqtSignal()
    process = pyqtSignal(str)
    view_copies = pyqtSignal(list)

    def __init__(self, profile, parent):
        self.profile = profile
        self.identity = None
        self.job = None
        self.generation = 0
        super().__init__(is_need_search=True, is_support_add=False, is_support_open_context_menu=False)
        self.setParent(parent)
        self.hint = QLabel()
        self.hint.setProperty("muted", True)
        self.main_layout.insertWidget(0, self.hint)
        self.online = False
        self.device_name = ""
        self.entries = None
        self.catalog = QWidget()
        self.catalog.setLayout(self.main_layout)
        back = QPushButton("返回下发记录")
        back.clicked.connect(lambda: self.views.setCurrentIndex(0))
        self.main_layout.insertWidget(0, back, 0, Qt.AlignLeft)
        self.views = QStackedLayout(self)
        self.views.setContentsMargins(0, 14, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.NoFrame)
        self.scroll.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget {background:transparent;}")
        self.views.addWidget(self.scroll)
        self.views.addWidget(self.catalog)
        self.update_instructions({})
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        style_table_filters(self.query_widgets.values(), self.btn_query)
        self.query_widgets["name"].returnPressed.connect(self.refresh)
        self.query_widgets["legacy"].currentIndexChanged.connect(self.refresh)

    def set_connection(self, online, name):
        if (online, name) != (self.online, self.device_name):
            self.online, self.device_name = online, name
            self.build_cards()

    def update_instructions(self, entries):
        if self.entries != entries:
            self.entries = entries
            self.build_cards()

    def build_cards(self):
        host = QWidget()
        layout = QVBoxLayout(host)
        layout.setContentsMargins(0, 14, 0, 0)
        layout.setSpacing(14)
        if not self.online:
            layout.addWidget(label("CRM 未连接，重连后可处理安装。", muted=True))
        labels = {"confirm":"待确认", "parameters":"待补参数", "sending":"等待回执",
                  "busy":"等待卸载", "failed":"安装失败", "removed":"已卸载",
                  "installed":"已安装", "rejected":"已拒绝", "inactive":"已失效", "missing":"本机已移除"}
        for pending, title in ((True, "本机待处理"), (False, "下发记录")):
            records = [r for r in self.entries.values() if bool(reminder(r)) == pending]
            panel = card()
            box = QVBoxLayout(panel)
            box.setContentsMargins(16, 14, 16, 14)
            box.setSpacing(12)
            head = QHBoxLayout()
            caption = label(title)
            caption.setProperty("heading", True)
            head.addWidget(caption)
            head.addStretch()
            if not pending:
                copies = QPushButton("复制到本地")
                copies.setObjectName("crmLink")
                copies.clicked.connect(self.open_catalog)
                head.addWidget(copies)
            head.addWidget(badge(self.device_name if pending else f"其余 {len(records)} 条", "neutral"))
            box.addLayout(head)
            if not records:
                empty = label("本机暂无待处理的模板" if pending else "暂无下发记录", muted=True)
                empty.setAlignment(Qt.AlignCenter)
                empty.setMinimumHeight(72)
                box.addWidget(empty)
            for item in records:
                state = item["state"]
                line = QHBoxLayout()
                info = QVBoxLayout()
                info.addWidget(Elided(f"{item['name']}   V{item['number']}", "account"))
                detail = self.description(item)
                if detail:
                    info.addWidget(Elided(detail, "", True))
                line.addLayout(info, 1)
                line.addWidget(badge(labels.get(state, "未知"), "warn" if pending else "ok" if state == "installed"
                                     else "error" if state == "failed" else "neutral"), 0, Qt.AlignVCenter)
                action = QPushButton({"confirm":"核对安装", "parameters":"补填参数", "failed":"排查原因"}.get(
                    reminder(item), "查看详情"))
                if pending:
                    action.setProperty("role", "primary")
                    action.setEnabled(self.online or state == "failed")
                    action.clicked.connect(lambda _, nonce=item["nonce"]: self.process.emit(nonce))
                else:
                    action.setObjectName("crmLink")
                    action.clicked.connect(lambda _, r=item, d=detail, s=labels.get(state): self.show_record(r, d, s))
                line.addWidget(action)
                box.addLayout(line)
            layout.addWidget(panel)
        layout.addStretch()
        offset = self.scroll.verticalScrollBar().value()
        self.scroll.setWidget(host)
        self.scroll.verticalScrollBar().setValue(offset)

    def open_catalog(self):
        self.views.setCurrentIndex(1)
        self.refresh()

    def show_record(self, item, detail, state):
        box = QMessageBox(self)
        box.setTextFormat(Qt.PlainText)
        box.setWindowTitle("下发记录")
        box.setText(f"{item['name']}  V{item['number']} · {state}\n{detail}")
        box.exec_()

    @staticmethod
    def description(item):
        state = item["state"]
        info = {"busy":"已停止接收该版本的新任务，资源释放后将自动重试卸载。",
                "parameters":"补齐本机参数后可安装。参数仅保存在本机。",
                "confirm":"选择具体下发记录后确认安装，也可以稍后处理。",
                "sending":"正在同步处理结果，请等待 CRM 回执。"}
        text = info.get(state, "" if state else "暂无下发记录")
        if state == "busy" and item.get("tasks"):
            text += " 关联任务 " + "、".join(f"#{task}" for task in item["tasks"])
        if state == "failed":
            reason = {"dependency":"缺少运行依赖", "storage":"本机存储或写入异常",
                      "configuration":"配置校验失败", "integrity":"模板包校验失败",
                      "version":"客户端版本不匹配"}.get(item.get("reason"), "安装失败")
            text = reason + ("。排查后请联系 CRM 管理员重新下发，标记仅移除提醒。" if reminder(item)
                             else "。请联系 CRM 管理员重新下发。")
        return text

    def first_load_data(self):
        # The connection profile is not available until the first heartbeat.
        pass

    def get_headers(self):
        return [TableHeader(title, key) for title, key in (
            ("模板名称", "name"), ("项目", "project_name"), ("任务类型", "type_label"),
            ("版本", "version_label"), ("安装状态", "state_label"))]

    def get_query_fields(self):
        return [QueryField("select", "来源", "legacy", [("当前设备", False), ("旧版关联", True)]),
                QueryField("text", "搜索", "name", placeholder="模板名 / 项目 / 域名")]

    def add_widget_to_toolbar(self):
        self.copy_button = QPushButton("复制到本地")
        self.copy_button.setProperty("role", "primary")
        self.copy_button.clicked.connect(self.confirm_copy)
        self.unlink = QPushButton("解除历史关联")
        self.unlink.clicked.connect(self.unlink_history)
        self.unlink.hide()
        return [self.unlink, self.copy_button]

    def get_row_key(self, record):
        return record["legacy"], record["id"], record["nonce"], record["revision"]

    def is_rich_text(self, text):
        return False

    def build_query_condition(self):
        return dict(super().build_query_condition(), identity=self.identity)

    def get_records(self, condition, page=1, page_size=10):
        identity = condition["identity"]
        search = condition.get("name", "")
        mode = condition.get("legacy")
        rows, total = [], 0
        if mode is not True:
            rows, total = list_received(identity, search, page, page_size)
        if mode is not False:
            offset = max(0, (page - 1) * page_size - total)
            old, count = list_received(identity, search, size=page_size-len(rows),
                                       legacy=True, offset=offset)
            rows.extend(old)
            total += count
        states = {"installed": "已安装", "pending": "待确认", "inactive": "已失效", "removed": "已撤回"}
        labels = type_labels()
        for row in rows:
            row["version_label"] = f"V{row['number']}" if row["number"] else row["revision"]
            row["state_label"] = states.get(row["state"], "历史关联")
            row["type_label"] = labels.get(row["business_type"], row["business_type"])
        return rows, total

    def render_table(self, status, msg, table_data):
        super().render_table(status, msg, table_data)
        self.unlink.setVisible(any(r["legacy"] and not r["nonce"] for r in self.current_page_records))

    def reset(self):
        self.views.setCurrentIndex(0)
        self.generation += 1
        if self.job:
            self.job.requestInterruption()
        self.identity = None
        self._table_request_seq += 1
        self.clear_selection()
        self.page_num = 1
        self.render_table(True, "", ([], 0))
        self.hint.setText("请在「设备连接」中绑定 CRM。")

    def on_catalog_change(self, _states):
        if not self.isVisible():
            return
        if self.identity != binding(self.profile()):
            self.refresh()
        else:
            self.async_refresh_table()

    def refresh(self):
        identity = binding(self.profile())
        if identity != self.identity:
            self.reset()
            self.identity = identity
        self.clear_selection()
        self.page_num = 1
        if not self.job:
            self.hint.setText("下发原版由 CRM 管理。复制到本地后可编辑并用于快速创建。" if identity
                              else "请在「设备连接」中绑定 CRM。当前仅可查看本机旧版关联。")
        self.async_refresh_table()

    def search_with_progress(self, *args):
        self.refresh()

    def unlink_history(self):
        rows = self.get_selected_rows()
        if len(rows) != 1 or not rows[0]["legacy"] or rows[0]["nonce"]:
            QMessageBox.information(self, "解除历史关联", "请单选一份没有安装记录的历史关联模板。")
            return
        service = TemplateService()
        try:
            item = service.legacy_origin(rows[0]["id"])
            if QMessageBox.question(self, "解除历史关联",
                    f"确认 CRM 已不再管理「{item['name']}」并将其恢复为本地模板？关联批次保持不变。",
                    QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) == QMessageBox.Yes:
                service.unlink_legacy_origin(item)
                self.refresh()
                self.changed.emit()
        except BusinessException as exc:
            QMessageBox.warning(self, "无法解除关联", str(exc))

    def confirm_copy(self):
        if self.job:
            return
        rows = sorted(self.get_selected_rows(), key=self.get_row_key)
        if not rows:
            QMessageBox.information(self, "复制到本地", "请先勾选需要复制的模板。")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("复制到本地")
        dialog.resize(680, 380)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(f"已选 {len(rows)} 份模板。每份新建独立副本，重名时自动编号。"))
        preview = QTableWidget(len(rows), 3)
        preview.setHorizontalHeaderLabels(["原模板", "版本", "预计本地名称"])
        preview.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        preview.setEditTriggers(QTableWidget.NoEditTriggers)
        with TemplateService().dao.get_db_connection() as conn:
            reserved = set()
            for i, row in enumerate(rows):
                name = TemplateService._next_copy_name(conn, row["name"], reserved)
                reserved.add(name)
                for col, value in enumerate((row["name"], row["version_label"], name)):
                    preview.setItem(i, col, QTableWidgetItem(str(value)))
        layout.addWidget(preview)
        enable = QCheckBox("复制完成后自动启用")
        enable.setChecked(True)
        layout.addWidget(enable)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("确认复制")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        generation = self.generation
        if dialog.exec_() == QDialog.Accepted and generation == self.generation:
            self.start_copy(rows, enable.isChecked())
        dialog.deleteLater()

    def start_copy(self, rows, enable):
        if self.job:
            return
        self.copy_button.setEnabled(False)
        self.unlink.setEnabled(False)
        # The UI updates identity on rebind/disconnect. The worker reads only
        # this immutable value and never calls a widget from its own thread.
        self.job = CopyJob(rows, enable, lambda: self.identity, self)
        self.job.generation = self.generation
        self.job.progress.connect(self.update_progress)
        self.job.finished.connect(self.finish_copy)
        self.job.start()

    def update_progress(self, message):
        if self.job and self.job.generation == self.generation:
            self.hint.setText(message)

    def finish_copy(self):
        job, self.job = self.job, None
        job.deleteLater()
        self.copy_button.setEnabled(True)
        self.unlink.setEnabled(True)
        self.clear_selection()
        if job.copied:
            self.changed.emit()
        if job.generation != self.generation:
            return
        summary = f"复制成功 {len(job.copied)} 份，失败 {len(job.failed)} 份"
        self.hint.setText(summary)
        box = QMessageBox(QMessageBox.Information, "复制结果", summary, QMessageBox.Close, self)
        box.setTextFormat(Qt.PlainText)
        state = "已启用" if job.enable else "已停用"
        lines = [f"{name} · {state}" for _, name in job.copied]
        lines.extend(f"{r['name']} · {error}" for r, error in job.failed)
        box.setInformativeText("\n".join(lines[:5]))
        if len(lines) > 5:
            box.setDetailedText("\n".join(lines))
        retry = box.addButton("仅重试失败项", QMessageBox.ActionRole) if job.failed else None
        view = box.addButton("查看本地副本", QMessageBox.ActionRole) if job.copied else None
        box.exec_()
        if retry and box.clickedButton() == retry and job.generation == self.generation:
            self.start_copy([row for row, _ in job.failed], job.enable)
        elif view and box.clickedButton() == view:
            self.view_copies.emit([pk for pk, _ in job.copied])
        box.deleteLater()

    def shutdown(self):
        if self.job:
            self.generation += 1
            self.job.requestInterruption()
            self.job.wait()
