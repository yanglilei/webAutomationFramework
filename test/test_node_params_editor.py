"""节点库参数表单的回显、切换和保存回归。"""
from unittest.mock import Mock, patch

import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog, QMessageBox

from src.frame.common.exceptions import BusinessException
from src.frame.dao import base_db
from src.frame.dao.db_manager import db
from src.ui.widgets.node_params_editor import NodeParamsEditor


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication(["node-params-test", "-platform", "offscreen"])
    if not isinstance(instance, QApplication):
        pytest.skip("需要独立的 Qt 图形测试进程")
    return instance


def test_optional_fields_and_round_trip(app):
    original = {"login_url": "", "zero": 0, "enabled": False, "empty": "", "none": None,
                "course_info": {"items": [1, False, None]}, "interval": "1.25"}
    editor = NodeParamsEditor("login", original)
    assert editor.value() == original
    editor.fixed["login_url"].editor.editor.editor.setText("https://example.com")
    assert editor.value()["login_url"] == "https://example.com"
    editor.fixed["login_url"].editor.editor.editor.clear()
    assert "login_url" not in editor.value()
    assert editor.set_node_type("exam")
    assert set(editor.fixed) == {"interval", "auto_commit", "is_test_mode"}
    assert editor.value()["interval"] == "1.25"
    editor.fixed["auto_commit"].enabled.setChecked(True)
    assert editor.fixed["auto_commit"].enabled.text() == "保存此值"
    assert editor.value()["auto_commit"] is False
    expected = editor.value()
    editor.toggle_mode()
    assert editor.stack.currentIndex() == 1
    editor.toggle_mode()
    assert editor.value() == expected


def test_custom_types_and_invalid_json(app):
    editor = NodeParamsEditor("score", "")
    assert editor.value() == {}
    editor._add_row("timeout", "")
    row, name, field = editor.custom[0]
    field.types.setCurrentIndex(field.types.findData("integer"))
    field.editor.setText("30")
    assert editor.value() == {"timeout": 30}
    editor._add_row("timeout", False)
    with pytest.raises(BusinessException):
        editor.value()
    editor._delete_row(editor.custom[-1])
    editor.toggle_mode()
    editor.raw.setPlainText('{"x": 1, "x": 2}')
    editor.toggle_mode()
    assert editor.stack.currentIndex() == 1
    assert "\"x\": 2" in editor.raw.toPlainText()
    with pytest.raises(BusinessException):
        editor.value()
    editor.raw.setPlainText('{"timeout": 12, "nested": [true, null, {}]}')
    editor.toggle_mode()
    assert editor.value() == {"timeout": 12, "nested": [True, None, {}]}
    broken = NodeParamsEditor("login", "{")
    assert broken.stack.currentIndex() == 1
    broken.raw.setPlainText("{}")
    broken.toggle_mode()
    assert broken.value() == {}


def test_node_page_add_and_edit_use_visual_parameters(app, tmp_path, monkeypatch):
    from src.frame.base.ui.base_table_widget import BaseTableWidget
    from src.frame.services import component_library
    from src.ui.config_center.ui_node import NodePage

    monkeypatch.setattr(base_db, "DB_FILE_PATH", str(tmp_path / "node-params.db"))
    monkeypatch.setattr(component_library, "root", lambda: tmp_path)
    db.init_database()
    nested = dict(key="nested", label="嵌套参数", kind="object")
    spec = dict(code="test_login", version="1.0.0", kind="login", description="", change="", fields=[nested])
    component_library.register("登录组件", b"# login", [], spec)
    component_library.register("监视组件", b"# monitor", [], dict(spec, code="test_monitor", kind="monitor"))
    login_path = "components/versions/test_login/1.0.0/component.py"
    monitor_path = "components/versions/test_monitor/1.0.0/component.py"
    with patch.object(BaseTableWidget, "first_load_data"), patch.object(QDialog, "exec_"), \
            patch.object(QMessageBox, "warning") as warning:
        page = NodePage()
        page.do_add_one = Mock()
        page.render_add_dialog(page.get_add_metadata())
        fields = page.add_fields
        assert "code" not in fields
        code_column = next(i for i, header in enumerate(page._table_headers) if header.field_name == "code")
        assert page.table.isColumnHidden(code_column)
        fields["name"].widget.setText("测试登录")
        selector = fields["component_path"].widget
        assert selector.currentIndex() == -1
        assert not fields["type"].widget.isEnabled()
        assert fields["type"].widget.currentData() is None
        selector.showPopup()
        selector._search.setText("不存在的组件")
        QTest.keyClick(selector._search, Qt.Key_Return)
        assert fields["component_path"].value_getter() is None
        selector._search.setText("登录")
        QTest.keyClick(selector._search, Qt.Key_Return)
        editor = fields["node_params"].widget
        assert "login_url" in editor.fixed
        editor.toggle_mode()
        editor.raw.setPlainText('{"nested":{"items":[false,0]}}')
        editor.toggle_mode()
        page.save_add_record()
        warning.assert_not_called()
        data = page.do_add_one.call_args.args[0]
        node_id = page.get_add_one_callable()(data)
        node = db.node_dao.get_by_id(node_id)
        assert node["node_params"] == {"nested": {"items": [False, 0]}}
        assert node["code"].startswith("node_")
        assert page.get_records({"code": node["code"]}, page_size=10)[1] == 1

        # 登记新版后，复制和编辑仍应选中原节点绑定的版本。
        component_library.register("登录组件", b"# login v2", [], dict(spec, version="2.0.0"))
        page.get_selected_rows = Mock(return_value=[node])
        page.copy_node()
        assert "code" not in page.add_fields
        assert page.add_fields["component_path"].widget.currentText() == "登录组件 · test_login V1.0.0"
        assert page.add_fields["component_path"].value_getter() == login_path
        assert page.add_fields["name"].widget.text() == "测试登录（副本）"
        assert page.add_fields["node_params"].value_getter() == {"nested":{"items":[False,0]}}
        page.save_add_record()
        copy_id = page.get_add_one_callable()(page.do_add_one.call_args.args[0])
        assert db.node_dao.get_by_id(copy_id)["code"] != node["code"]
        page.do_update = Mock()
        page.render_edit_dialog(0, dict(node, component_path="components/legacy.py"), page.get_edit_metadata())
        selector = page.edit_fields["component_path"].widget
        assert selector.currentIndex() == -1
        assert selector.placeholderText() == "请选择已登记的组件版本"
        page.save_edited_data(node_id)
        page.do_update.assert_not_called()
        warning.assert_called_once()
        warning.reset_mock()

        page.render_edit_dialog(0, node, page.get_edit_metadata())
        fields = page.edit_fields
        assert fields["code"].widget.isReadOnly()
        assert fields["code"].widget.text() == node["code"]
        editor = fields["node_params"].widget
        selector = fields["component_path"].widget
        assert selector.currentData() == login_path
        selector.showPopup()
        selector._search.setText("TEST_MONITOR")
        assert selector._results.model().rowCount() == 1
        editor.toggle_mode()
        editor.raw.setPlainText("{")
        QTest.keyClick(selector._search, Qt.Key_Return)
        assert selector.currentData() == login_path
        assert fields["component_path"].value_getter() == login_path
        assert fields["type"].widget.currentData() == "login"
        editor.raw.setPlainText('{"nested":{"items":[false,0]}}')
        editor.toggle_mode()
        selector.showPopup()
        selector._search.setText("监视组件")
        QTest.keyClick(selector._search, Qt.Key_Return)
        assert selector.currentData() == monitor_path
        assert fields["type"].widget.currentData() == "monitor"
        assert set(editor.fixed) == {"poll_interval", "max_poll_times", "nested"}
        editor.fixed["poll_interval"].editor.editor.editor.setValue(15)
        page.save_edited_data(node_id)
        warning.assert_not_called()
        record_id, changes = page.do_update.call_args.args
        revision = page.get_update_callable()(record_id, changes)
        assert revision != node_id
        assert db.node_dao.get_by_id(node_id)["node_params"] == {"nested":{"items":[False,0]}}
        assert db.node_dao.get_by_id(revision)["node_params"] == {
            "nested": {"items": [False, 0]}, "poll_interval": 15}
        assert db.node_dao.get_by_id(revision)["component_path"] == monitor_path
        assert db.node_dao.get_by_id(revision)["type"] == "monitor"
        assert db.node_dao.get_by_id(revision)["series_code"] == node["code"]
        monkeypatch.setattr(component_library, "versions", lambda: [])
        page.render_add_dialog(page.get_add_metadata())
        selector = page.add_fields["component_path"].widget
        assert not selector.isEnabled()
        assert selector.placeholderText() == "请先到组件管理登记组件版本"
        page.close()
