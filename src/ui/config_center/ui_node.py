import json
from functools import partial
from typing import List, Tuple, Dict, Callable

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import QLabel, QHBoxLayout, QLineEdit, QInputDialog, QMessageBox, QWidget, QPushButton

from src.frame.base.ui.base_table_widget import BaseTableWidget, EditableField, BaseAsyncImportWorker, TableHeader, \
    QueryField
from src.frame.common.exceptions import BusinessException
from src.frame.dao.base_db import config_object
from src.frame.dao.db_manager import db
from src.ui.widgets.desktop_style import style_table_filters
from src.ui.widgets.node_params_editor import NodeParamsEditor
from src.frame.services import component_library


class AsyncImportWorker(BaseAsyncImportWorker):
    def __init__(self, dao):
        super().__init__()
        self.dao = dao

    def bulk_insert(self, data_list):
        """执行批量插入"""
        try:
            # 通过table_widget访问DAO
            self.dao.batch_add(data_list)
        except Exception as e:
            error_msg = f"批量插入失败: {str(e)}"
            self.error.emit(error_msg, 0)
            raise  # 向上抛出以停止导入流程

    def validate_row(self, data):
        """基础数据验证（可扩展）"""
        return True


class NodePage(BaseTableWidget):
    management_columns = ("id", "name", "revision", "status", "create_time", "update_time")

    def __init__(self):
        self.node_dao = db.node_dao
        self.node_type_mapping = {"login": "登录", "enter_course": "进入课程", "monitor": "监视学习",
                                  "score": "查询成绩",
                                  "choose_course": "选课", "exam": "考试", "upload": "上传作业", "download": "下载证书",
                                  "collect": "采集信息", "task": "通用任务"}
        self.status_mapping = {0: "停用", 1: "启用"}
        super().__init__(is_support_import=False, is_need_search=True,
                         is_support_add=True, is_support_clear_all=False)
        if not self.management_columns:
            style_table_filters(self.query_widgets.values(), self.btn_query)

    def get_headers(self) -> List[TableHeader]:
        return [
            TableHeader('ID', 'id'),
            TableHeader('节点名称', 'name'),
            TableHeader('节点编号', 'code', is_column_visible=False, is_add_visible=False),
            TableHeader('版本', 'revision', is_add_visible=False, is_edit_visible=False),
            TableHeader('组件路径', 'component_path'),
            TableHeader('类型', 'type'),
            TableHeader('节点参数', 'node_params'),
            TableHeader('描述', 'description'),
            TableHeader('状态', 'status'),
            TableHeader('更新时间', 'update_time'),
            TableHeader('创建时间', 'create_time')
        ]

    def get_records(self, condition: dict, page=1, page_size=0) -> Tuple[List[dict], int]:
        if page_size > 0:
            return self.node_dao.get_page_data(
                page, page_size, condition.get("type"), condition.get("name"), condition.get("code"),
                condition.get("project"), order=condition.get("_table_sort"), ids=condition.get("_table_ids"),
            )
        else:
            records = self.node_dao.get_all()
            return records, len(records)

    def add_widget_to_toolbar(self):
        button = QPushButton("复制节点")
        button.clicked.connect(self.copy_node)
        history = QPushButton("版本记录")
        history.clicked.connect(self.show_versions)
        return [button, history]

    def show_versions(self):
        selected = self.get_selected_rows()
        if len(selected) != 1:
            QMessageBox.information(self, "版本记录", "请勾选一个节点")
            return
        rows = self.node_dao.history(selected[0]["id"])
        box = QMessageBox(self)
        box.setWindowTitle("节点版本记录")
        box.setTextFormat(Qt.PlainText)
        box.setText("\n".join(f"V{r['revision']}   {r['name']}   {r['templates']} 份模板   {r['update_time']}" for r in rows))
        box.setDetailedText("\n".join(f"V{r['revision']}   {r['component_path']}" for r in rows))
        box.exec_()

    def copy_node(self):
        rows = self.get_selected_rows()
        if len(rows) != 1:
            QMessageBox.information(self, "复制节点", "请勾选一个节点")
            return
        self.copy_from = dict(rows[0], name=rows[0]["name"]+"（副本）")
        try:
            self.render_add_dialog(self.get_add_metadata())
        finally:
            self.copy_from = None

    def get_add_one_callable(self) -> Callable:
        return partial(self.node_dao.add_one, require_archive=True)

    def get_update_callable(self) -> Callable:
        return partial(self.node_dao.save_revision, require_archive=True)

    def get_delete_data_callable(self) -> Callable:
        return self.node_dao.delete_by_ids

    def _is_empty(self, val):
        return True if val is None or not str(val).strip() else False

    def _validate_node_params(self, node_params) -> bool:
        try:
            config_object(node_params, "节点参数")
            return True
        except BusinessException:
            return False

    def prepare_for_add(self, data):
        if self._is_empty(data.get("name")):
            QMessageBox.warning(self, "验证错误", "请填写节点名称")
            return False
        if not data.get("component_path") or not data.get("type"):
            QMessageBox.warning(self, "验证错误", "请选择已存档的组件版本")
            return False

        if not self._validate_node_params(data.get("node_params")):
            QMessageBox.warning(self, "验证错误", "节点参数格式错误！必须为JSON格式！")
            return False
        return True

    def prepare_for_update(self, record_id, update_data) -> bool:
        return self.prepare_for_add(update_data)

    def batch_insert(self, data_list: List[Dict]):
        # 批量插入数据，没开通
        pass
        # self.node_dao.batch_add(data_list)

    def get_edit_metadata(self) -> dict:
        return {"code": EditableField("code", "text", readonly=True), "type":
                    EditableField("type", "select", [(value, key) for key, value in self.node_type_mapping.items()]),
                "status": EditableField("status", "select", [("启用",1), ("停用",0)]),
                "node_params": EditableField("node_params", "node_params"),
                "update_time": EditableField("update_time", "label"),
                "create_time": EditableField("create_time", "label"), }

    def get_add_metadata(self) -> dict:
        metadata = self.get_edit_metadata()
        metadata["status"].visible = False
        metadata.get("update_time").visible = False
        metadata.get("create_time").visible = False
        return metadata

    @staticmethod
    def _component_field(value):
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        path = QLineEdit(value)
        path.setReadOnly(True)
        path.setPlaceholderText("选择组件后自动填入")
        layout.addWidget(path, 1)
        library = QPushButton("选择组件")
        library.setAutoDefault(False)
        layout.addWidget(library)
        container.path_input = path
        container.select_button = library
        return EditableField("component_path", "text", widget=container, value_getter=path.text)

    def _create_add_widget_with_metadata(self, field_name, value, metadata):
        source = getattr(self, "copy_from", None)
        if source:
            value = source.get(field_name) or ""
            if field_name == "type":
                value = self.node_type_mapping.get(value, value)
        if field_name == "component_path":
            return self._component_field(value)
        if field_name == "node_params":
            return self._params_field(metadata, value, self.add_fields)
        if field_name == "type" and not source:
            field = super()._create_add_widget_with_metadata(field_name, value, metadata)
            field.widget.setCurrentIndex(-1)
            return field
        return super()._create_add_widget_with_metadata(field_name, value, metadata)

    def _create_edit_widget_with_metadata(self, field_name, value, metadata):
        if field_name == "component_path":
            return self._component_field(value)
        if field_name == "node_params":
            return self._params_field(metadata, value, self.edit_fields, editing=True,
                                      received=getattr(self, "editing_definition", None))
        return super()._create_edit_widget_with_metadata(field_name, value, metadata)

    def render_edit_dialog(self, row, row_data, metadata):
        row_data = dict(row_data, code=row_data.get("series_code") or row_data["code"])
        if isinstance(row_data.get("node_params"), dict):
            row_data = dict(row_data, node_params=json.dumps(row_data["node_params"], ensure_ascii=False))
        self.editing_definition = row_data.get("received_definition")
        try:
            super().render_edit_dialog(row, row_data, metadata)
        finally:
            self.editing_definition = None

    @staticmethod
    def _params_field(metadata, value, fields, *, editing=False, received=None):
        type_combo = fields["type"].widget
        type_combo.setEnabled(False)
        component = fields["component_path"].widget
        path = component.path_input
        spec = None
        if path.text():
            spec = next((r["definition"] for r in component_library.versions()
                         if r["component_path"] == path.text()), None)
            if spec:
                type_combo.setCurrentIndex(type_combo.findData(spec["kind"]))
            elif editing and received:
                spec = config_object(received, "组件定义")
            elif not editing:
                path.clear()
        field = metadata["node_params"]
        editor = NodeParamsEditor(type_combo.currentData(), value, component=spec)
        if editing:
            hint = QLabel("保存修改会生成新版本，已有模板继续使用原节点。")
            editor.layout().insertWidget(0, hint)
        field.widget = editor
        field.value_getter = editor.value

        def select_version():
            rows = component_library.versions()
            if not rows:
                QMessageBox.information(component, "组件", "请先到组件管理登记组件版本")
                return
            labels = [f"{r['component_name']} · {r['code']} V{r['version']}" for r in rows]
            current = next((i for i, row in enumerate(rows) if row["component_path"] == path.text()), 0)
            selected, ok = QInputDialog.getItem(component, "选择组件", "已存档组件", labels, current, False)
            if not ok:
                return
            row = rows[labels.index(selected)]
            if row["component_path"] != path.text() and editor.select_component(row["definition"]):
                path.setText(row["component_path"])
                type_combo.setCurrentIndex(type_combo.findData(row["definition"]["kind"]))

        component.select_button.clicked.connect(select_version)
        return field

    def validate_import_data(self, data):
        # 验证导入数据的有效性
        # return bool(data.get('product_name'))
        return True

    def create_bulk_importer(self) -> BaseAsyncImportWorker:
        return AsyncImportWorker(self)

    def delete_all(self):
        pass

    def get_field_mapping(self) -> Dict:
        return {
            "type": self.node_type_mapping,
            "status": self.status_mapping
        }

    def get_query_fields(self) -> List[QueryField]:
        return [
            QueryField('select', '类型', 'type', [(value, key) for key, value in self.node_type_mapping.items()], None),
            QueryField('text', '搜索', 'name', placeholder='节点名称 / 组件路径'),
            QueryField('text', '编号', 'code'),
            QueryField('text', '引用项目', 'project', placeholder='项目名称')
            ]


class UINodeInTaskConfigPage(NodePage):
    management_columns = ()
    batch_delete_label = None
    # 完成了选择节点的信号
    chosen_node_signal = pyqtSignal()
    # 选择的节点发生了变化，发送信号，外部接收信号，刷新任务配置页面
    node_selection_changed_signal = pyqtSignal(list)

    def __init__(self, task_tmpl_id: int):
        self.task_node_mapping_dao = db.task_tmpl_node_mapping_dao
        self.task_dao = db.task_tmpl_dao
        self.task_tmpl_id = task_tmpl_id
        super().__init__()

    def get_headers(self) -> List[TableHeader]:
        return [
            TableHeader('ID', 'id'),
            TableHeader('节点名称', 'name'),
            TableHeader('编号', 'code'),
            TableHeader('组件路径', 'component_path'),
            TableHeader('类型', 'type'),
            TableHeader('节点参数', 'node_params'),
            TableHeader('描述', 'description'),
            TableHeader('状态', 'status'),
        ]

    def update_selection(self, state: int, row: int):
        super().update_selection(state, row)
        self.node_selection_changed_signal.emit(self.get_selected_rows())

    def add_widget_to_toolbar(self) -> List[QWidget]:
        btn_save = QPushButton("添加所选节点")
        btn_save.setToolTip("只添加选中的节点。移除请在左侧已配置节点中操作。")
        btn_save.clicked.connect(self.save_task_config)
        return [btn_save]

    def save_task_config(self):
        nodes = [{"node_id": row["id"]} for row in self.get_selected_rows()]
        if not nodes:
            QMessageBox.warning(self, "提示", "请先勾选需要添加的节点")
            return
        try:
            self.task_node_mapping_dao.update_by_task_tmpl_id(self.task_tmpl_id, nodes)
        except BusinessException as exc:
            QMessageBox.warning(self, "配置节点失败", exc.error_desc)
            return
        except Exception as exc:
            QMessageBox.warning(self, "配置节点失败", str(exc))
            return
        self.clear_selection()
        self.chosen_node_signal.emit()
        QMessageBox.information(self, "提示", "已添加所选节点，原有配置已保留")

    def get_query_fields(self) -> List[QueryField]:
        return [QueryField('text', '名称', 'name'), QueryField('select', '类型', 'type', [(value, key) for key, value in self.node_type_mapping.items()])]
