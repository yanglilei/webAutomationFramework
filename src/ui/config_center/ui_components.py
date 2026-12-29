"""小怪兽本地组件管理。登记只读取文件，执行由原任务入口负责。"""
import json
import re
import sqlite3
from operator import itemgetter
from pathlib import Path

from PyQt5.QtCore import Qt, QSignalBlocker
from PyQt5.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox,
    QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget)

from src.frame.base.ui.management_table import (
    ManagementTable, TablePagination, add_filter_buttons, next_table_sort, page_count, show_table_sort,
)
from src.frame.services import component_library as library, template_package as wire
from src.ui.widgets.desktop_style import CONTROLS, use_theme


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
        buttons.accepted.connect(self.save)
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

    def save(self):
        try:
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
            library.register(self.name.text().strip(), self.info["source"].encode(), pins, spec, self.path,
                             local=bool(local_rules))
            self.accept()
        except (OSError, ValueError, RecursionError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "登记失败", str(exc))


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
    def __init__(self, parent, versions, visible_version_ids):
        super().__init__(parent)
        self.setWindowTitle("删除所选组件")
        self.resize(570, 330)
        components = {}
        for row in versions:
            name = f"{row['name']}（{row['code']}）"
            lines = components.setdefault(row["component_id"], [name])
            if row["version_id"] is not None:
                note = "（当前列表未显示）" if row["version_id"] not in visible_version_ids else ""
                lines.append(f"    {row['version']}{note}")
        version_count = sum(row["version_id"] is not None for row in versions)

        layout = QVBoxLayout(self)
        summary = QLabel(f"将删除 {len(components)} 个组件及其全部 {version_count} 个登记版本。"
                         "磁盘上的开发源码和版本存档会保留。")
        summary.setWordWrap(True)
        layout.addWidget(summary)
        self.impact = QPlainTextEdit("\n\n".join("\n".join(lines) for lines in components.values()))
        self.impact.setAccessibleName("将删除的组件及版本")
        self.impact.setReadOnly(True)
        layout.addWidget(self.impact)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        cancel = buttons.button(QDialogButtonBox.Cancel)
        cancel.setText("取消")
        remove = buttons.addButton("删除组件", QDialogButtonBox.AcceptRole)
        remove.setProperty("role", "danger")
        remove.setAutoDefault(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        cancel.setDefault(True)
        cancel.setFocus()
        use_theme(self, CONTROLS)


def version_order(row):
    version = row["version"]
    return (0, tuple(map(int, version.split(".")))) if wire.VERSION.fullmatch(version) else (1, version)


def component_kind_label(row):
    return COMPONENT_TYPES.get(row["definition"]["kind"], "未知类型")


class ComponentPage(QWidget):
    ACTION_COLUMN = 8

    def __init__(self):
        super().__init__()
        self.versions_by_id = {}
        self.applied_filters = ("", None)
        self.version_sort = None
        self.ordered_versions = []
        self.source_states = {}
        self.page_number = 1
        layout = QVBoxLayout(self)
        filters = QHBoxLayout()
        self.kind = combo({None: "全部", **COMPONENT_TYPES}, None)
        self.kind.setMinimumWidth(126)
        self.query = QLineEdit()
        self.query.setPlaceholderText("名称 / 编号")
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
        layout.addLayout(toolbar)

        self.table = self.create_table()
        self.checked_version_ids = self.table.checked_keys
        self.select_all = self.table.select_page
        self.table.checks_changed.connect(self.update_actions)
        layout.addWidget(self.table, 1)

        tools = QHBoxLayout()
        self.selection_label = QLabel()
        self.selection_label.setProperty("muted", "true")
        self.selection_label.setWordWrap(True)
        tools.addWidget(self.selection_label, 1)
        self.clear_checks = action(tools, "清空选择", lambda: self.table.set_checks(set()))
        self.select_results = action(tools, "全选查询结果", lambda: self.table.set_checks(self.versions_by_id))
        self.delete_checked_button = action(tools, "删除所选组件…", lambda: self.run(self.delete_checked))
        self.delete_checked_button.setProperty("role", "danger")
        layout.addLayout(tools)
        self.pager = TablePagination("个版本")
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
        table = ManagementTable()
        table.set_columns(["", "组件名称", "组件编号", "版本", "类型", "源码状态", "节点数", "模板数", "操作"])
        header = table.horizontalHeader()
        header.sectionClicked.connect(self.sort_versions)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        for column, width in ((2, 104), (3, 70), (4, 75), (5, 86), (6, 52), (7, 52)):
            table.setColumnWidth(column, width)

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
        filters = self.applied_filters if filters is None else filters
        page = self.page_number if page is None else page
        cache = {}
        try:
            versions = {row["id"]: row for row in library.versions(filters[0], kind=filters[1])}
            root = library.root()
            ordered = self.order_versions(versions, self.version_sort, cache, root)
        except (OSError, ValueError, RecursionError, sqlite3.Error) as exc:
            self.pager.set_status(f"查询失败：{exc}", lambda: self.refresh(filters=filters, page=page))
            return

        if filters != self.applied_filters:
            self.checked_version_ids.clear()
        self.applied_filters = filters
        self.versions_by_id = versions
        self.checked_version_ids.intersection_update(versions)
        self.ordered_versions = ordered
        self.source_states = cache
        self.show_page(page, root=root)

    def show_page(self, page, *, root=None):
        size = self.page_size.currentData()
        total = len(self.ordered_versions)
        self.page_number = min(max(1, page), page_count(total, size))
        start = (self.page_number - 1) * size
        rows = self.ordered_versions[start:start + size]
        root = library.root() if root is None else root
        with QSignalBlocker(self.table):
            self.table.setRowCount(0)
            self.table.setRowCount(len(rows))
            for index, row in enumerate(rows):
                self.render_version_row(index, row, root)
        self.table.scrollToTop()
        self.pager.update_page(self.page_number, size, total)
        self.pager.set_status("" if total else "暂无符合条件的记录")
        self.update_actions()

    def source_state(self, row, root, cache):
        version_id = row["id"]
        if version_id not in cache:
            state = "组件包导入"
            if row["development_path"]:
                try:
                    data = library.inspect_file(root / row["development_path"])
                    state = "一致" if wire.sha(data) == row["digest"] else "已变更"
                except (OSError, ValueError):
                    state = "请检查文件"
            cache[version_id] = state
        return cache[version_id]

    def render_version_row(self, index, row, root):
        self.table.add_row_check(index, row["id"])
        state = self.source_state(row, root, self.source_states)
        values = (row["component_name"], row["code"], row["version"], component_kind_label(row), state,
                  row["nodes"], row["templates"])
        for column, value in enumerate(values, 1):
            item = QTableWidgetItem()
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            item.setData(Qt.DisplayRole, value)
            if column >= 6:
                item.setTextAlignment(Qt.AlignCenter)
            else:
                item.setToolTip(value)
            self.table.setItem(index, column, item)
        name, description = row["component_name"], row["component_description"]
        self.table.item(index, 1).setToolTip(f"{name}\n{description}" if description else name)
        if state == "已变更":
            self.table.item(index, 5).setToolTip("开发源码已变更，可在行菜单中登记新版")

        actions = self.table.add_row_actions(index)
        label = f"{row['code']} · {row['version']}"
        detail = action(actions, "详情", lambda: self.run(lambda: self.detail(row)))
        detail.setAccessibleName(f"查看 {label} 的详情")
        more = action(actions, "更多", lambda: self.show_version_menu(row, more.mapToGlobal(more.rect().bottomLeft())))
        more.setAccessibleName(f"{label} 的更多操作")

    def sort_versions(self, column):
        if not 0 < column < self.ACTION_COLUMN:
            show_table_sort(self.table, *(self.version_sort or (None, False)))
            return
        order = next_table_sort(self.version_sort, column)
        root = library.root()
        self.ordered_versions = self.order_versions(self.versions_by_id, order, self.source_states, root)
        self.version_sort = order
        self.show_page(1, root=root)
        show_table_sort(self.table, *self.version_sort)

    def order_versions(self, versions, order, cache, root):
        if order is None:
            return list(versions.values())
        column, descending = order
        keys = {
            1: itemgetter("component_name"), 2: itemgetter("code"), 3: version_order,
            4: component_kind_label, 5: lambda row: self.source_state(row, root, cache),
            6: itemgetter("nodes"), 7: itemgetter("templates"),
        }
        key = keys[column]
        rows = sorted(versions.values(), key=itemgetter("id"), reverse=True)
        return sorted(rows, key=key, reverse=descending)

    def update_actions(self):
        selected = len(self.checked_version_ids)
        total = len(self.versions_by_id)
        self.table.update_page_check()
        self.clear_checks.setEnabled(bool(selected))
        self.select_results.setEnabled(selected < total)
        self.select_results.setText(f"全选查询结果（{total} 个版本）")
        self.delete_checked_button.setEnabled(bool(selected))
        self.selection_label.setText(f"已选 {selected} 个版本，涉及 {len(self.checked_component_ids())} 个组件")

    def checked_component_ids(self):
        return {self.versions_by_id[version_id]["component_id"] for version_id in self.checked_version_ids}

    def version_at(self, index):
        return self.versions_by_id[self.table.key_at(index)]

    def open_row_detail(self, index, column):
        if 0 < column < self.ACTION_COLUMN:
            self.run(lambda: self.detail(self.version_at(index)))

    def show_context_menu(self, pos):
        index = self.table.indexAt(pos)
        if index.isValid():
            self.show_version_menu(self.version_at(index.row()), self.table.viewport().mapToGlobal(pos))

    def show_version_menu(self, row, pos):
        menu = QMenu()
        actions = {menu.addAction(title): callback for title, callback in (
            ("编辑组件信息", self.edit_info), ("登记新版", self.register),
            ("导出组件包", self.export_zip), ("升级引用", self.upgrade),
        )}
        if row["definition"].get("local_rules"):
            next(action for action, callback in actions.items() if callback == self.export_zip).setEnabled(False)
        chosen = menu.exec_(pos)
        if chosen in actions:
            self.run(lambda: actions[chosen](row))

    def edit_info(self, row):
        if ComponentInfoDialog(self, row).exec_():
            self.refresh()

    def delete_checked(self):
        component_ids = self.checked_component_ids()
        if not component_ids:
            return
        versions = library.preview_component_deletion(component_ids)
        dialog = DeleteComponentsDialog(self, versions, self.versions_by_id.keys())
        if dialog.exec_():
            version_ids = {row["version_id"] for row in versions if row["version_id"] is not None}
            library.delete_components(component_ids, expected_version_ids=version_ids)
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
                       source=raw.decode(),definition=spec), path.as_posix())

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
