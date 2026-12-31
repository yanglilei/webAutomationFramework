"""小怪兽本地组件管理。登记只读取文件，执行由原任务入口负责。"""
import json
import re
import sqlite3
from operator import itemgetter
from pathlib import Path

from PyQt5.QtCore import Qt, QSignalBlocker
from PyQt5.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox,
    QPlainTextEdit, QPushButton, QStyle, QTableView, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget)

from src.frame.common.exceptions import BusinessException
from src.frame.base.ui.management_table import (
    MANAGEMENT_TABLE_STYLE, ManagementTable, TablePagination, add_filter_buttons, next_table_sort, page_count, show_table_sort,
)
from src.frame.dao.db_manager import db
from src.frame.services import component_library as library, template_package as wire
from src.frame.services.batch_service import BATCH_STATUS_LABELS
from src.ui.widgets.desktop_style import ACCENT, CONTROLS, SELECTED, desktop_theme, use_theme


COMPONENT_TYPES = {
    "login": "登录", "enter_course": "进入课程", "monitor": "学习监控", "score": "成绩查询",
    "choose_course": "选课", "exam": "考试", "upload": "上传作业", "download": "下载证书",
    "collect": "采集信息", "task": "通用任务",
}


def component_paths(row, base):
    development = row["development_path"]
    return str(base / development) if development else "组件包导入", str(base / row["component_path"])


def combo(options, value):
    widget = QComboBox()
    for key, label in options.items():
        widget.addItem(label, key)
    widget.setCurrentIndex(max(0, widget.findData(value)))
    return widget


def action(layout, title, callback):
    button = QPushButton(title)
    button.setAutoDefault(False)
    button.clicked.connect(lambda: callback())
    layout.addWidget(button)
    return button


class VersionDialog(QDialog):
    def __init__(self, parent, info, path=None):
        super().__init__(parent)
        self.setWindowTitle("登记组件版本")
        self.resize(950, 575)
        self.info, self.path = info, path
        self.allow_create_node = bool(info.get("allow_create_node"))
        spec = info.get("definition") or {}
        self.name = QLineEdit(info["name"])
        self.code = QLineEdit(spec.get("code", re.sub("[^A-Za-z0-9_]", "_", info["name"])))
        self.version = QLineEdit(spec.get("version", "1.0.0"))
        self.kind = combo(COMPONENT_TYPES, spec.get("kind", "monitor"))
        self.login_field = next(((i, field) for i, field in enumerate(spec.get("fields", []))
                                 if field["key"] == "login_url"), None)
        self.login_url = QLineEdit(self.login_field[1].get("default", "") if self.login_field else "")
        self.login_url.setPlaceholderText("https://网站域名/login")
        self.description = QLineEdit(spec.get("description",""))
        self.change = QLineEdit(spec.get("change",""))
        self.pins = QPlainTextEdit("\n".join(info["requires"]))
        self.pins.setMaximumHeight(58)
        self.pins.setPlaceholderText("每行一项，格式为 包名==版本号")
        layout = QVBoxLayout(self)
        form = QFormLayout()
        for label, widget in (("组件名称",self.name), ("组件编号",self.code), ("版本号",self.version),
                              ("组件类型",self.kind), ("默认登录地址",self.login_url),
                              ("组件说明",self.description), ("变更说明",self.change),
                              ("依赖版本",self.pins)):
            form.addRow(label,widget)
        from src.frame.services.feedback_contract import declaration
        try:
            feedback = declaration(info["source"].encode())
            summary = ("组件运行时可提交业务反馈" if not feedback else "无需业务反馈" if feedback.get("mode")=="none"
                       else "、".join(feedback.get("progress",[])+feedback.get("result",[]))+" · "+
                       "、".join(v["label"] for v in feedback.get("details",{}).values()))
        except ValueError:
            summary = "源码反馈声明无效，请修正后登记"
        preview = QLineEdit(summary)
        preview.setReadOnly(True)
        form.addRow("业务反馈",preview)
        def show_login_url():
            visible = self.kind.currentData() == "login"
            self.login_url.setVisible(visible)
            form.labelForField(self.login_url).setVisible(visible)
        self.kind.currentIndexChanged.connect(show_login_url)
        show_login_url()
        layout.addLayout(form)
        tools = QHBoxLayout()
        self.builtin = combo({key:key for key in wire.BUILTINS if key != "login_url"}, "poll_interval")
        tools.addWidget(self.builtin)
        action(tools, "调整内置参数", lambda: self.add_field({"key":self.builtin.currentData(),
               "label":self.builtin.currentText(),"kind":wire.BUILTINS[self.builtin.currentData()]}))
        action(tools, "添加自定义参数", lambda: self.add_field({}))
        action(tools, "移除选中行", lambda: self.table.removeRow(self.table.currentRow()))
        action(tools, "查看源码", self.preview)
        layout.addLayout(tools)
        self.table = QTableWidget(0,12)
        self.table.setHorizontalHeaderLabels(["参数编号","名称","类型","默认值","必填","模板覆盖","批次覆盖",
                                               "下限","上限","选项（逗号分隔）","单位","说明"])
        self.table.setColumnWidth(9,170)
        layout.addWidget(self.table)
        for field in spec.get("fields", []):
            if field["key"] != "login_url":
                self.add_field(field)
        layout.addWidget(QLabel("默认值留空表示未设置。开关填 true 或 false，数组和对象用 JSON。登记时保留原始开发文件。"))
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("仅登记组件" if self.allow_create_node else "登记新版")
        buttons.button(QDialogButtonBox.Save).clicked.connect(self.save)
        self.create_node_button = None
        if self.allow_create_node:
            self.create_node_button = buttons.addButton("登记并创建节点", QDialogButtonBox.AcceptRole)
            self.create_node_button.setProperty("role", "primary")
            self.create_node_button.clicked.connect(self.save_and_create_node)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def preview(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("组件源码 · 只读")
        view = QPlainTextEdit(self.info["source"])
        view.setReadOnly(True)
        QVBoxLayout(dialog).addWidget(view)
        dialog.resize(760, 520)
        dialog.exec_()

    def add_field(self, f):
        row = self.table.rowCount()
        self.table.insertRow(row)
        default = f.get("default", "")
        if not isinstance(default, str):
            default = json.dumps(default, ensure_ascii=False)
        for index, value in ((0,f.get("key","")), (1,f.get("label","")), (3,default),
                             (7,f.get("minimum","")), (8,f.get("maximum","")),
                             (9,",".join(f.get("options",[]))), (10,f.get("unit","")), (11,f.get("description",""))):
            self.table.setItem(row,index,QTableWidgetItem(str(value)))
        types = dict(zip(wire.TYPES, ("文本","整数","小数","开关","单选","数组","对象")))
        self.table.setCellWidget(row,2,combo(types, f.get("kind","text")))
        self.table.setCellWidget(row,4,combo({False:"可选",True:"必填"}, f.get("required",False)))
        self.table.setCellWidget(row,5,combo({True:"允许",False:"禁止"}, f.get("template",True)))
        self.table.setCellWidget(row,6,combo({None:"跟随模板",True:"允许",False:"禁止"}, f.get("batch")))
        if f in (self.info.get("definition") or {}).get("fields", []):
            self.table.item(row,0).setData(Qt.UserRole, (f, self._raw_values(row)))

    def _raw_values(self, row):
        return [self.table.cellWidget(row,i).currentData() if self.table.cellWidget(row,i)
                else self.table.item(row,i).text() for i in range(self.table.columnCount())]

    def fields(self):
        result = []
        for row in range(self.table.rowCount()):
            original = self.table.item(row,0).data(Qt.UserRole)
            if original and self._raw_values(row) == original[1]:
                result.append(original[0])
                continue
            def text(i):
                return self.table.item(row,i).text().strip()
            def value(i):
                return self.table.cellWidget(row,i).currentData()
            field = dict(key=text(0), label=text(1), kind=value(2), required=value(4),
                         template=value(5), batch=value(6), unit=text(10), description=text(11))
            for i, key in ((3,"default"), (7,"minimum"), (8,"maximum")):
                if text(i):
                    field[key] = text(i) if i == 3 and value(2) in ("text","choice") else json.loads(text(i))
            if text(9):
                field["options"] = [s.strip() for s in re.split("[,，]", text(9))]
            result.append(field)
        return result

    def _build_spec(self):
        kind = self.kind.currentData()
        fields = self.fields()
        if kind == "login":
            login_url = self.login_url.text().strip()
            if login_url:
                index, field = self.login_field or (len(fields), dict(key="login_url", label="登录地址", kind="text"))
                fields.insert(index, dict(field, default=login_url))
        spec = dict(code=self.code.text().strip(), version=self.version.text().strip(), kind=kind,
                    description=self.description.text(), change=self.change.text(), fields=fields)
        if not self.path and "feedback" in (self.info.get("definition") or {}):
            spec["feedback"] = self.info["definition"]["feedback"]
        local_rules = (self.info.get("definition") or {}).get("local_rules")
        if local_rules:
            spec["local_rules"] = local_rules
        pins = [s.strip() for s in self.pins.toPlainText().splitlines() if s.strip()]
        return spec, pins, local_rules

    def save_and_create_node(self):
        self.save(create_node=True)

    def _create_node(self, spec):
        version = next((row for row in library.versions(spec["code"])
                        if row["code"] == spec["code"] and row["version"] == spec["version"]), None)
        if version is None:
            raise ValueError("找不到刚保存的组件版本")
        node_name = self.name.text().strip()
        db.node_dao.add_one({
            "name": node_name,
            "component_path": version["component_path"],
            "type": spec["kind"],
            "description": spec.get("description", ""),
        }, require_archive=True)
        return node_name

    def save(self, create_node=False):
        try:
            spec, pins, local_rules = self._build_spec()
            library.register(self.name.text().strip(), self.info["source"].encode(), pins, spec, self.path,
                             local=bool(local_rules))
            if create_node:
                try:
                    node_name = self._create_node(spec)
                except (BusinessException, OSError, ValueError, RecursionError, sqlite3.Error) as exc:
                    QMessageBox.warning(self, "节点创建失败",
                                        f"组件版本已登记，但节点创建失败：{exc}\n请到节点列表补建。")
                    self.accept()
                    return
                QMessageBox.information(self, "登记完成", f"组件版本已登记，并创建节点「{node_name}」。")
            self.accept()
        except (BusinessException, OSError, ValueError, RecursionError, sqlite3.Error) as exc:
            title = "登记或创建节点失败" if create_node else "登记失败"
            QMessageBox.warning(self, title, str(exc))


class ComponentInfoDialog(QDialog):
    def __init__(self, parent, row):
        super().__init__(parent)
        self.setWindowTitle("编辑组件信息")
        self.resize(700, 220)
        self.component_id = row["component_id"]
        self.name = QLineEdit(row["component_name"])
        self.description = QPlainTextEdit(row["component_description"])
        development, archive = component_paths(row, library.root())
        self.development_path = QLineEdit(development)
        self.component_path = QLineEdit(archive)
        for field in (self.development_path, self.component_path):
            field.setReadOnly(True)
            field.setCursorPosition(0)
            field.setToolTip(field.text())
        layout = QFormLayout(self)
        layout.addRow("组件编号", QLabel(row["code"]))
        layout.addRow("组件名称", self.name)
        layout.addRow("开发源码路径", self.development_path)
        layout.addRow("版本存档路径", self.component_path)
        layout.addRow("组件说明", self.description)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("保存")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)
        use_theme(self, CONTROLS)

    def save(self):
        try:
            library.update_component(self.component_id, self.name.text(), self.description.toPlainText())
        except (ValueError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "保存失败", str(exc))
            return
        self.accept()


class DeleteComponentsDialog(QDialog):
    def __init__(self, parent, versions):
        super().__init__(parent)
        self.setWindowTitle("移入回收站")
        self.resize(580, 330)
        components = {}
        for row in versions:
            name = f"{row['component_name']}（{row['code']}）"
            components.setdefault(name, [name]).append(f"    V{row['version']}")
        layout = QVBoxLayout(self)
        summary = QLabel(f"将 {len(components)} 个组件的 {len(versions)} 个所选版本移入回收站，"
                         "版本号可立即重新使用。")
        summary.setWordWrap(True)
        layout.addWidget(summary)
        self.impact = QPlainTextEdit("\n\n".join("\n".join(lines) for lines in components.values()))
        self.impact.setAccessibleName("将删除的组件及版本")
        self.impact.setReadOnly(True)
        layout.addWidget(self.impact)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        cancel = buttons.button(QDialogButtonBox.Cancel)
        cancel.setText("取消")
        remove = buttons.addButton("移入回收站", QDialogButtonBox.AcceptRole)
        remove.setProperty("role", "danger")
        remove.setAutoDefault(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        cancel.setDefault(True)
        cancel.setFocus()
        use_theme(self, CONTROLS)


class BatchReferencesDialog(QDialog):
    def __init__(self, parent, version, batches):
        super().__init__(parent)
        self.batches = batches
        self.setWindowTitle(f"批次引用 · {version['component_name']}（{version['code']}）V{version['version']}")
        self.resize(890, 480)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("以下批次的配置快照使用了该组件版本。同一批次仅列出一次。"))
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["ID", "批次号", "状态", "项目名称", "任务模板名"])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setColumnWidth(0, 68)
        self.table.setColumnWidth(1, 254)
        self.table.setColumnWidth(2, 126)
        self.table.setColumnWidth(3, 175)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table)
        self.pager = TablePagination("个批次")
        self.pager.page_requested.connect(self.show_page)
        self.pager.size_requested.connect(lambda _: self.show_page(1))
        layout.addLayout(self.pager)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText("关闭")
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        use_theme(self, CONTROLS)
        self.show_page(1)

    def show_page(self, page):
        size = self.pager.page_size.currentData()
        start = (page - 1) * size
        rows = self.batches[start:start + size]
        self.table.setRowCount(len(rows))
        for index, batch in enumerate(rows):
            status = BATCH_STATUS_LABELS.get(batch["execute_status"], "未知")
            values = (str(batch["id"]), batch["batch_no"], status, batch["project_name"], batch["task_tmpl_name"])
            for column, text in enumerate(values):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.table.setItem(index, column, item)
        self.table.scrollToTop()
        self.pager.update_page(page, size, len(self.batches))


class RecycleBinDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("组件版本回收站")
        self.resize(940, 520)
        layout = QVBoxLayout(self)
        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("名称 / 编号 / 版本号")
        filters.addWidget(self.search)
        add_filter_buttons(filters, (self.search,), self.refresh, self.reset)
        layout.addLayout(filters)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["组件名称", "组件编号", "版本 / 记录号", "删除时间", "操作"])
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        for column, width in ((1, 165), (2, 138), (3, 165), (4, 232)):
            self.table.setColumnWidth(column, width)
        layout.addWidget(self.table)
        self.pager = TablePagination("个版本")
        self.pager.page_requested.connect(self.show_page)
        self.pager.size_requested.connect(lambda _: self.show_page(1))
        layout.addLayout(self.pager)
        use_theme(self, CONTROLS)
        self.refresh()

    def reset(self):
        self.search.clear()
        self.refresh()

    def refresh(self, page=1):
        try:
            term = self.search.text().strip()
            if re.fullmatch(r"[Vv][0-9.]+", term):
                term = term[1:]
            self.rows = library.versions(term, deleted=True)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.pager.set_status(f"查询失败：{exc}", self.refresh)
            return
        self.show_page(page)

    def show_page(self, page):
        size = self.pager.page_size.currentData()
        self.page = min(max(1, page), page_count(len(self.rows), size))
        start = (self.page - 1) * size
        rows = self.rows[start:start + size]
        self.table.setRowCount(0)
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            version = f"V{row['version']}  #{row['id']}"
            for col, text in enumerate((row["component_name"], row["code"], version, row["deleted_at"][:19])):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.table.setItem(index, col, item)
            cell = QWidget()
            actions = QHBoxLayout(cell)
            actions.setContentsMargins(1, 1, 1, 1)
            self.table.setCellWidget(index, 4, cell)
            action(actions, "详情", lambda r=row: self.parent().run(lambda: self.parent().detail(r)))
            restore = action(actions, "恢复", lambda r=row: self.run(self.restore, r))
            restore.setDisabled(bool(row["purge_pending"]))
            label = "重试清理" if row["purge_pending"] else "彻底删除"
            action(actions, label, lambda r=row: self.run(self.purge, r)).setProperty("role", "danger")
        self.pager.update_page(self.page, size, len(self.rows))
        self.pager.set_status("" if rows else "暂无已删除的组件版本")

    def run(self, callback, row):
        try:
            callback(row)
        except (OSError, ValueError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "组件版本回收站", str(exc))
        self.refresh(self.page)

    def restore(self, row):
        version = row["version"]
        while True:
            try:
                library.restore_version(row, version)
                return
            except library.VersionConflict as exc:
                version, ok = QInputDialog.getText(self, "修改版本号后恢复", str(exc), text=version)
                if not ok:
                    return

    def purge(self, row):
        prompt = (f"彻底删除 {row['component_name']}（{row['code']}）V{row['version']}？\n"
                  f"记录号：#{row['id']}　删除时间：{row['deleted_at'][:19]}\n将清除该记录和专属存档，保留开发源码。此操作无法撤销。")
        if QMessageBox.warning(self, "彻底删除", prompt, QMessageBox.Yes | QMessageBox.Cancel,
                               QMessageBox.Cancel) == QMessageBox.Yes:
            library.purge_version(row)


def version_order(row):
    version = row["version"]
    return (0, tuple(map(int, version.split(".")))) if wire.VERSION.fullmatch(version) else (1, version)


def component_kind_label(row):
    return COMPONENT_TYPES.get(row["definition"]["kind"], "未知类型")


class ComponentTable(ManagementTable):
    NAME_WIDTH_KEY = "components/nameColumnWidth"
    _auto_width = False
    _fitting = False

    def fixed_action_layout(self):
        # 两个视图共用同一个模型，主表只滚动数据列，右侧显示最后一列。
        last = self.columnCount() - 1
        self.hideColumn(last)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        view = self.actions = QTableView()
        view.setObjectName("componentActions")
        view.setModel(self.model())
        view.setFocusPolicy(Qt.NoFocus)
        view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        view.setSelectionMode(QAbstractItemView.NoSelection)
        view.setAlternatingRowColors(True)
        view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        view.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        view.verticalHeader().hide()
        view.verticalHeader().setDefaultSectionSize(self.verticalHeader().defaultSectionSize())
        for column in range(last):
            view.hideColumn(column)
        view.horizontalHeader().setSectionResizeMode(last, QHeaderView.Stretch)
        view.setFixedWidth(max(164, self.fontMetrics().horizontalAdvance("登记新版更多") + 76))
        use_theme(view, MANAGEMENT_TABLE_STYLE)
        self.verticalScrollBar().valueChanged.connect(view.verticalScrollBar().setValue)
        view.verticalScrollBar().valueChanged.connect(self.verticalScrollBar().setValue)

        layout = QHBoxLayout()
        layout.setSpacing(0)
        layout.addWidget(self, 1)
        self.action_layout = QVBoxLayout()
        self.action_layout.addWidget(view)
        layout.addLayout(self.action_layout)
        return layout

    def setup_name_width(self):
        header = self.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.Interactive)
        self.horizontalHeaderItem(1).setToolTip("拖动右侧分隔线调整列宽，双击分隔线恢复自动宽度")
        width = desktop_theme().settings.value(self.NAME_WIDTH_KEY, 0, type=int)
        if header.minimumSectionSize() <= width <= header.maximumSectionSize():
            self.setColumnWidth(1, width)
        else:
            self._auto_width = True
            self._fit_name()
        header.sectionResized.connect(self._column_resized)
        header.sectionHandleDoubleClicked.connect(self._reset_name_width)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Keep reference counts and fixed actions on screen in compact windows.
        self._compact_columns()
        self._fit_name()
        if hasattr(self, "action_layout"):
            # 给左表的水平滚动条留空，确保滚到末尾时两侧仍逐行对齐。
            gap = self.contentsRect().bottom() - self.viewport().geometry().bottom()
            self.actions.horizontalHeader().setFixedHeight(self.horizontalHeader().height())
            if self.action_layout.contentsMargins().bottom() != gap:
                self.action_layout.setContentsMargins(0, 0, 0, gap)
                self.action_layout.activate()

    def _compact_columns(self):
        if self.columnCount() >= 10:
            self.setColumnHidden(2, self.width() < 710 and self.isColumnHidden(5))

    def _fit_name(self):
        if not self._auto_width or self._fitting:
            return
        header = self.horizontalHeader()
        available = self.viewport().width() - (header.length() - header.sectionSize(1))
        self._fitting = True
        try:
            self.setColumnWidth(1, max(header.sectionSizeHint(1), available))
        finally:
            self._fitting = False

    def _column_resized(self, column, old_width, width):
        if column != 1:
            self._fit_name()
        elif not self._fitting and width > 0:
            self._auto_width = False
            desktop_theme().settings.setValue(self.NAME_WIDTH_KEY, width)

    def _reset_name_width(self, column):
        if column == 1:
            desktop_theme().settings.remove(self.NAME_WIDTH_KEY)
            self._auto_width = True
            self._fit_name()


class ComponentPage(QWidget):
    ACTION_COLUMN = 9

    def __init__(self):
        super().__init__()
        self.versions_by_id = {}
        self.applied_filters = ("", None)
        self.version_sort = None
        self.groups = {}
        self.expanded = set()
        self.visible_rows = []
        self.selectable_ids = set()
        self.source_states = {}
        self.page_number = 1
        layout = QVBoxLayout(self)
        filters = QHBoxLayout()
        self.kind = combo({None: "全部", **COMPONENT_TYPES}, None)
        self.kind.setMinimumWidth(126)
        self.query = QLineEdit()
        self.query.setPlaceholderText("名称 / 编号 / 版本号")
        filters.addWidget(QLabel("组件类型"))
        filters.addWidget(self.kind)
        filters.addWidget(QLabel("搜索"))
        filters.addWidget(self.query, 1)
        add_filter_buttons(filters, (self.kind, self.query), self.apply_filters, self.reset_filters)
        layout.addLayout(filters)

        toolbar = QHBoxLayout()
        action(toolbar, "登记组件", lambda: self.run(self.register)).setProperty("role", "primary")
        action(toolbar, "导入组件包", lambda: self.run(self.import_zip))
        more = QPushButton("更多")
        more.setAutoDefault(False)
        menu = QMenu(more)
        menu.addAction("扫描开发文件", lambda: self.run(self.scan))
        more.setMenu(menu)
        toolbar.addWidget(more)
        toolbar.addStretch()
        self.recycle_button = action(toolbar, "回收站", lambda: self.run(self.open_recycle_bin))
        layout.addLayout(toolbar)

        self.table = self.create_table()
        self.checked_version_ids = self.table.checked_keys
        self.select_all = self.table.select_page
        self.table.checks_changed.connect(self.update_actions)
        layout.addLayout(self.table.fixed_action_layout(), 1)

        tools = QHBoxLayout()
        self.selection_label = QLabel()
        self.selection_label.setProperty("muted", "true")
        self.selection_label.setWordWrap(True)
        tools.addWidget(self.selection_label, 1)
        self.clear_checks = action(tools, "清空选择", lambda: self.table.set_checks(set()))
        self.select_results = action(tools, "全选查询结果", lambda: self.table.set_checks(self.selectable_ids))
        self.delete_checked_button = action(tools, "移入回收站…", lambda: self.run(self.delete_checked))
        self.delete_checked_button.setProperty("role", "danger")
        layout.addLayout(tools)
        self.pager = TablePagination("个组件")
        self.page_size = self.pager.page_size
        self.page_input = self.pager.page_input
        self.version_total = self.pager.total
        self.page_total = self.pager.pages
        self.previous_page = self.pager.previous
        self.next_page = self.pager.next
        self.pager.page_requested.connect(self.show_page)
        self.pager.size_requested.connect(lambda _: self.show_page(1))
        layout.addLayout(self.pager)
        use_theme(self, CONTROLS)
        self.refresh()

    def create_table(self):
        table = ComponentTable()
        table.set_columns(["", "组件名称 / 变更说明", "组件编号", "版本", "版本数 / 类型", "源码状态", "节点", "模板", "批次引用", "操作"])
        table.horizontalHeaderItem(8).setToolTip("使用该版本的批次数，同一批次只计一次。点击非零数字查看明细。")
        header = table.horizontalHeader()
        header.sectionClicked.connect(self.sort_versions)
        for column, width in ((2, 145), (3, 85), (4, 85), (5, 93), (6, 52), (7, 52), (8, 96)):
            table.setColumnWidth(column, width)
        table.setShowGrid(False)
        table.setColumnWidth(2, 96)
        table.setColumnHidden(5, True)
        table.setColumnWidth(3, 68)
        table.setColumnWidth(4, 98)
        table.setColumnWidth(6, 42)
        table.setColumnWidth(7, 42)
        table.setColumnWidth(8, 72)
        table.setup_name_width()
        table.select_page.setAccessibleName("全选本页已展开的可删除版本")
        table.select_page.setToolTip("勾选或取消勾选本页已展开的可删除版本")
        table.cellClicked.connect(self.toggle_group)
        table.setContextMenuPolicy(Qt.CustomContextMenu)
        table.customContextMenuRequested.connect(self.show_context_menu)
        table.cellDoubleClicked.connect(self.open_row_detail)
        return table

    def run(self, fn):
        try:
            fn()
        except (OSError, ValueError, RecursionError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "组件管理", str(exc))

    def apply_filters(self):
        self.refresh(filters=(self.query.text().strip(), self.kind.currentData()), page=1)

    def reset_filters(self):
        self.query.clear()
        self.kind.setCurrentIndex(0)
        self.apply_filters()

    def refresh(self, *, filters=None, page=None):
        searching = filters is not None
        filters = self.applied_filters if filters is None else filters
        page = self.page_number if page is None else page
        cache = {}
        try:
            query, kind = filters
            groups = {}
            version_query = re.fullmatch(r"[Vv]?(\d+(?:\.\d*){0,2})", query)
            term = version_query.group(1) if version_query else query
            matches = set()
            for row in library.versions(term, kind=kind, include_snapshots=True):
                key = row["component_id"]
                groups.setdefault(key, []).append(row)
                if version_query and term in row["version"]:
                    matches.add(key)
            for children in groups.values():
                children.sort(key=version_order, reverse=True)
            versions = {r["id"]: r for group in groups.values() for r in group}
            root = library.root()
            ordered = self.order_versions(groups, self.version_sort, cache, root)
        except (OSError, ValueError, RecursionError, sqlite3.Error) as exc:
            self.pager.set_status(f"查询失败：{exc}", lambda: self.refresh(filters=filters, page=page))
            return

        if filters != self.applied_filters:
            self.checked_version_ids.clear()
            self.expanded.clear()
        if searching:
            self.expanded.update(matches)
        self.expanded.intersection_update(groups)
        self.applied_filters = filters
        self.versions_by_id = versions
        self.selectable_ids = {pk for pk, r in versions.items() if not r["nodes"] and not r["batches"]}
        self.checked_version_ids.intersection_update(self.selectable_ids)
        self.groups = groups
        self.ordered_groups = ordered
        self.source_states = cache
        self.show_page(page, root=root)

    def show_page(self, page, *, root=None, keep_position=False):
        size = self.page_size.currentData()
        total = len(self.groups)
        self.page_number = min(max(1, page), page_count(total, size))
        start = (self.page_number - 1) * size
        scroll = self.table.verticalScrollBar().value()
        self.visible_rows = []
        for group in self.ordered_groups[start:start + size]:
            self.visible_rows.append((group[0], True))
            if group[0]["component_id"] in self.expanded:
                self.visible_rows.extend((r, False) for r in group)
        root = library.root() if root is None else root
        with QSignalBlocker(self.table):
            self.table.clearSpans()
            self.table.setRowCount(0)
            self.table.setRowCount(len(self.visible_rows))
            for index, (row, is_group) in enumerate(self.visible_rows):
                if is_group:
                    self.render_group(index, row)
                else:
                    self.render_version_row(index, row, root)
        self.table.verticalScrollBar().setValue(scroll if keep_position else 0)
        self.pager.update_page(self.page_number, size, total)
        self.pager.set_status("" if total else "暂无符合条件的记录")
        self.update_actions()

    def toggle_group(self, index, column):
        if column != 1 or not self.visible_rows[index][1]:
            return
        key = self.version_at(index)["component_id"]
        self.expanded.symmetric_difference_update({key})
        self.table.setColumnHidden(5, not self.expanded)
        self.table._compact_columns()
        self.show_page(self.page_number, keep_position=True)
        self.table.setCurrentCell(index, 1)

    def render_group(self, index, row):
        key = row["component_id"]
        from src.ui.widgets.desktop_style import navigation_icon
        icon = navigation_icon("collapse" if key in self.expanded else "expand")
        self.table.setSpan(index, 4, 1, 2)
        count_label = "匹配" if any(self.applied_filters) else "共"
        for col, text in enumerate((row["component_name"], row["code"], "V" + row["version"],
                                    f"{count_label} {len(self.groups[key])} 个版本", "", str(row["nodes"]), str(row["templates"]),
                                    str(row["batches"])), 1):
            item = QTableWidgetItem(text)
            item.setToolTip(text)
            if col == 1:
                item.setIcon(icon)
                item.setData(Qt.AccessibleDescriptionRole, component_kind_label(row))
                font = item.font()
                font.setBold(True)
                item.setFont(font)
                item.setToolTip(f"{text} · {row['code']} · {count_label} {len(self.groups[key])} 个版本\n"
                                + row["component_description"])
            if col >= 6:
                item.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(index, col, item)
        self.render_actions(index, row, is_group=True)

    def source_state(self, row, root, cache):
        version_id = row["id"]
        if version_id not in cache:
            state = "组件包导入"
            if row["development_path"]:
                try:
                    data = library.inspect_file(root / row["development_path"], local_rules=row["definition"].get("local_rules", ()))
                    state = "一致" if wire.sha(data) == row["digest"] else "已变更"
                except (OSError, ValueError):
                    state = "请检查文件"
            cache[version_id] = state
        return cache[version_id]

    def render_version_row(self, index, row, root):
        selectable = row["id"] in self.selectable_ids
        if selectable:
            self.table.add_row_check(index, row["id"])
        state = self.source_state(row, root, self.source_states)
        values = ("      " + (row["definition"]["change"].splitlines() or ["—"])[0], "", "V" + row["version"],
                  component_kind_label(row), state, row["nodes"], row["templates"], row["batches"])
        for column, value in enumerate(values, 1):
            if column == 8 and value:
                link = QPushButton(str(value))
                link.setAutoDefault(False)
                link.setCursor(Qt.PointingHandCursor)
                link.setAccessibleName(f"查看 {row['code']} V{row['version']} 的 {value} 个引用批次")
                link.setToolTip("查看引用该版本的批次")
                use_theme(link, f"""
                    QPushButton {{ color: {ACCENT}; background: transparent; border: none;
                                   text-decoration: underline; padding: 0; }}
                    QPushButton:hover, QPushButton:focus {{ background: {SELECTED}; }}
                """)
                link.clicked.connect(lambda: self.run(lambda: self.show_batches(row)))
                self.table.setCellWidget(index, column, link)
                continue
            item = QTableWidgetItem()
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            item.setData(Qt.DisplayRole, value)
            if column >= 6:
                item.setTextAlignment(Qt.AlignCenter)
            else:
                item.setToolTip(value)
            self.table.setItem(index, column, item)
        self.table.setSpan(index, 1, 1, 2)
        self.table.item(index, 1).setToolTip(row["definition"]["change"] or "暂无变更说明")
        if state == "已变更":
            self.table.item(index, 5).setToolTip("开发源码已变更，可在组件主行登记新版")
        self.render_actions(index, row, is_group=False)

    def render_actions(self, index, row, *, is_group):
        actions = self.table.add_row_actions(index, view=self.table.actions)
        label = row["code"] if is_group else f"{row['code']} · {row['version']}"
        title, callback = ("登记新版", self.register) if is_group else ("详情", self.detail)
        primary = action(actions, title, lambda: self.run(lambda: callback(row)))
        primary.setAccessibleName(f"{label} · {title}")
        more = action(actions, "更多", lambda: self.show_row_menu(
            row, more.mapToGlobal(more.rect().bottomLeft()), is_group=is_group))
        more.setAccessibleName(f"{label} 的更多操作")

    def sort_versions(self, column):
        if not 0 < column < self.ACTION_COLUMN:
            show_table_sort(self.table, *(self.version_sort or (None, False)))
            return
        order = next_table_sort(self.version_sort, column)
        root = library.root()
        self.ordered_groups = self.order_versions(self.groups, order, self.source_states, root)
        self.version_sort = order
        self.show_page(1, root=root)
        show_table_sort(self.table, *self.version_sort)

    def order_versions(self, groups, order, cache, root):
        if order is None:
            return list(groups.values())
        column, descending = order
        keys = {
            1: itemgetter("component_name"), 2: itemgetter("code"), 3: version_order,
            4: component_kind_label, 5: lambda row: self.source_state(row, root, cache),
            6: itemgetter("nodes"), 7: itemgetter("templates"), 8: itemgetter("batches"),
        }
        key = keys[column]
        return sorted(groups.values(), key=lambda group: key(group[0]), reverse=descending)

    def update_actions(self):
        selected = len(self.checked_version_ids)
        total = len(self.selectable_ids)
        self.table.update_page_check()
        self.clear_checks.setEnabled(bool(selected))
        self.select_results.setEnabled(selected < total)
        self.select_results.setText(f"全选查询结果（{total} 个可删除版本）")
        self.delete_checked_button.setEnabled(bool(selected))
        self.selection_label.setText(f"已选 {selected} 个版本，涉及 {len(self.checked_component_ids())} 个组件")

    def checked_component_ids(self):
        return {self.versions_by_id[version_id]["component_id"] for version_id in self.checked_version_ids}

    def version_at(self, index):
        return self.visible_rows[index][0]

    def open_row_detail(self, index, column):
        if 0 < column < self.ACTION_COLUMN and not self.visible_rows[index][1]:
            self.run(lambda: self.detail(self.version_at(index)))

    def show_context_menu(self, pos):
        index = self.table.indexAt(pos)
        if index.isValid():
            row, is_group = self.visible_rows[index.row()]
            self.show_row_menu(row, self.table.viewport().mapToGlobal(pos), is_group=is_group, context=True)

    def show_row_menu(self, row, pos, *, is_group, context=False):
        menu = QMenu()
        actions = {}
        if is_group or context:
            actions[menu.addAction("编辑组件信息")] = self.edit_info
        if context:
            actions[menu.addAction("登记新版")] = self.register
        if not is_group:
            export = menu.addAction("导出组件包")
            export.setEnabled(not row["definition"].get("local_rules"))
            actions[export] = self.export_zip
            actions[menu.addAction("升级引用")] = self.upgrade
            menu.addSeparator()
            if row["id"] in self.selectable_ids:
                actions[menu.addAction("移入回收站")] = lambda version: self.confirm_trash([version])
            else:
                actions[menu.addAction("不可删除原因")] = self.show_references
        chosen = menu.exec_(pos)
        if chosen in actions:
            self.run(lambda: actions[chosen](row))

    def edit_info(self, row):
        if ComponentInfoDialog(self, row).exec_():
            self.refresh()

    def show_references(self, row):
        refs = library.version_references(row["id"])
        QMessageBox.information(self, "不可删除原因", "\n".join(refs) or "引用已变化，请刷新列表")

    def show_batches(self, row):
        batches = library.batch_references(row["id"])
        if len(batches) != row["batches"]:
            self.refresh()
        if not batches:
            QMessageBox.information(self, "批次引用", "引用已变化，当前没有批次使用该版本。")
            return
        dialog = BatchReferencesDialog(self, row, batches)
        dialog.exec_()
        dialog.deleteLater()

    def delete_checked(self):
        self.confirm_trash([row for pk, row in self.versions_by_id.items() if pk in self.checked_version_ids])

    def confirm_trash(self, rows):
        if rows and DeleteComponentsDialog(self, rows).exec_():
            try:
                library.trash_versions(rows)
            finally:
                self.refresh()

    def open_recycle_bin(self):
        RecycleBinDialog(self).exec_()
        self.refresh()

    def edit(self, info, path=None):
        if VersionDialog(self,info,path).exec_():
            self.refresh()

    def scan(self):
        files = library.legacy_files()
        if not files:
            QMessageBox.information(self,"扫描结果","没有尚未登记的开发文件")
            return
        labels = [f"{path}  ·  {len(nodes)} 个节点引用" for path,nodes in files]
        selected, ok = QInputDialog.getItem(self,"扫描开发文件","选择尚未登记的组件",labels,0,False)
        if ok:
            self.register(filename=library.root()/files[labels.index(selected)][0])

    def register(self, previous=None, filename=None):
        dev = previous and previous["development_path"]
        if not filename:
            filename, _ = QFileDialog.getOpenFileName(self, "选择开发文件", str(library.root()/(dev or "components")), "Python (*.py)")
        if not filename:
            return
        path = Path(filename)
        raw = library.inspect_file(path, local_rules=previous["definition"].get("local_rules", ()) if previous else ())
        pins = previous["pins"] if previous else []
        req = path.with_name("requirements.txt")
        if req.is_file() and req.stat().st_size > 65536:
            raise ValueError("依赖清单超过 64 KiB，请检查文件")
        if req.is_file():
            pins = [v for v in req.read_text(encoding="utf-8-sig").splitlines() if v.strip() and not v.startswith("#")]
        spec = dict(previous["definition"],version="",change="") if previous else None
        if path.is_relative_to(library.root()):
            path = path.relative_to(library.root())
        self.edit(dict(name=previous["name"] if previous else path.stem, requires=pins,
                       source=raw.decode(), definition=spec, allow_create_node=previous is None), path.as_posix())

    def detail(self, row):
        dialog = QDialog(self)
        dialog.setWindowTitle(f"组件版本详情 · {row['code']} · {row['version']}")
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        development, archive = component_paths(row, library.root())
        for label, path, can_copy in (("开发源码路径", development, bool(row["development_path"])),
                                      ("版本存档路径", archive, True)):
            field = QLineEdit(path)
            field.setReadOnly(True)
            field.setCursorPosition(0)
            field.setToolTip(path)
            controls = QHBoxLayout()
            controls.addWidget(field, 1)
            copy = action(controls, "复制", lambda value=path: QApplication.clipboard().setText(value))
            copy.setAccessibleName(f"复制{label}")
            copy.setEnabled(can_copy)
            form.addRow(label, controls)
        change = QPlainTextEdit(row["definition"]["change"] or "—")
        change.setReadOnly(True)
        change.setMaximumHeight(78)
        form.addRow("变更说明", change)
        layout.addLayout(form)
        try:
            if row["definition"].get("local_rules"):
                content = "仅本机使用，不能导出或提交审核。\n\n" + json.dumps(row["definition"], ensure_ascii=False, indent=2)
            else:
                info = wire.read_component(library.package(row))
                source = info.pop("source")
                content = json.dumps(info, ensure_ascii=False, indent=2) + "\n" + source
        except (OSError, ValueError) as exc:
            content = f"无法读取存档源码。\n\n{exc}"
        view = QPlainTextEdit(content)
        view.setReadOnly(True)
        layout.addWidget(view, 1)
        dialog.resize(760, 550)
        use_theme(dialog, CONTROLS)
        dialog.exec_()

    def import_zip(self):
        filename, _ = QFileDialog.getOpenFileName(self, "导入组件包", "", "组件包 (*.zip)")
        if filename:
            with open(filename, "rb") as stream:
                self.edit(wire.read_component(stream.read(3*1024**2+1)))

    def export_zip(self, row):
        data = library.package(row)
        filename, _ = QFileDialog.getSaveFileName(self, "导出组件包", row["code"]+"-"+row["version"]+".zip","组件包 (*.zip)")
        if filename:
            with open(filename,"xb") as stream:
                stream.write(data)

    def upgrade(self, target):
        rows = library.upgrade(target["id"], expected_path=target["component_path"])
        if not rows:
            raise ValueError("没有引用此组件开发文件或其他同编号版本的节点")
        dialog = QDialog(self)
        dialog.setWindowTitle("升级至 "+target["code"]+" · "+target["version"])
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("只更新勾选的共享节点。列出的模板下次创建批次时生效，已有批次保留原版本。"))
        table = QTableWidget(len(rows),4)
        table.setHorizontalHeaderLabels(["节点及当前版本","引用模板","参数差异","冲突"])
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        for i, row in enumerate(rows):
            check = QCheckBox(row["name"]+" · "+row["version"])
            check.setEnabled(not row["error"])
            table.setCellWidget(i,0,check)
            for j, text in enumerate(("、".join(row["templates"]), "；".join(row["diff"]),row["error"]),1):
                table.setItem(i,j,QTableWidgetItem(text))
        table.resizeColumnsToContents()
        table.setColumnWidth(0,210)
        layout.addWidget(table)
        action(layout, "升级已选节点", dialog.accept)
        dialog.resize(900,460)
        if dialog.exec_():
            selected = [r for i, r in enumerate(rows) if table.cellWidget(i, 0).isChecked()]
            library.upgrade(target["id"], selected, expected_path=target["component_path"])
            self.refresh()
