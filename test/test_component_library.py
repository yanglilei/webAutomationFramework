import json
from unittest.mock import patch

import pytest
from src.frame.common.exceptions import BusinessException
from src.frame.dao import base_db, migrations
from src.frame.dao.db_manager import db
from src.frame.services import component_library as library, template_package as wire, snapshot_service
from src.frame.services.batch_service import BatchService
from test.test_crm_inventory import local


SPEC = dict(code="monitor_sample", version="1.0.0", kind="monitor", description="", change="", fields=[
    dict(key="lesson", label="课程", kind="integer", default=0, minimum=0, template=True, batch=False),
    dict(key="notify", label="提示", kind="switch", default=False, template=False, batch=True)])
SOURCE = b"raise RuntimeError('never run in tests')"


@pytest.mark.parametrize("url", [
    "https://example.com/login?refer=https%3A%2F%2Fexample.org%2Fcourses%3Fx%3D1",
    "https://example.com/login?service=https://example.org/courses&state=sample",
    "http://localhost:8080/login",
    "http://192.0.2.1/login",
    "http://[::1]:8080/login",
])
def test_component_login_url_and_nested_course_urls_accept_valid_syntax(url):
    definition = dict(SPEC, kind="login", fields=[
        dict(key="login_url", label="登录地址", kind="text", default=url),
        dict(key="course_info", label="课程信息", kind="object"),
    ])
    wire.validate_definition(definition)
    wire.check_component(definition, "login", {"course_info": {"课程": {"链接": [url]}}})


@pytest.mark.parametrize("url", [
    "https:///login",
    "http://example.com:70000/login",
    "http://192.0.2.999/login",
    "http://[::1]extra/login",
    "https://example.com/a b",
    "https://example.com/%xy",
])
def test_component_url_rejects_invalid_syntax_inside_parameters(url):
    with pytest.raises(ValueError, match="请填写有效的 HTTP"):
        wire._check_value(dict(key="course_info", kind="object"), {"链接": [url]})


@pytest.fixture(scope="session")
def component_app():
    from PyQt5.QtWidgets import QApplication

    return QApplication.instance() or QApplication(["component-test", "-platform", "offscreen"])


def test_immutable_versions_permissions_and_batch(local, tmp_path):
    path = tmp_path / "components" / "dev.py"
    path.parent.mkdir()
    path.write_bytes(SOURCE)
    library.register("测试组件", SOURCE, [], SPEC, "components/dev.py")
    version, = library.versions()
    assert version["component_path"] == "components/versions/monitor_sample/1.0.0/component.py"
    info = wire.read_component(library.package(version))
    assert info["source"].encode() == SOURCE and info["definition"] == dict(SPEC, feedback={"mode": "text"})
    path.write_bytes(b"# changed")
    assert (tmp_path/version["component_path"]).read_bytes() == SOURCE
    with pytest.raises(ValueError):
        library.register("测试组件", SOURCE, [], SPEC)
    node = dict(code="monitor", name="节点", type="monitor",component_path=version["component_path"])
    with pytest.raises(BusinessException):
        db.node_dao.add_one(dict(node,node_params={"lesson":-1}))
    n = db.node_dao.add_one(node)
    t = db.task_tmpl_dao.add_one(dict(project_id=local,name="模板",business_type="learning",domain="mock",login_interval=0))
    def bind(params):
        db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(t,[dict(node_id=n,node_params=params)],start_node_id=n)
    with pytest.raises(BusinessException):
        bind({"notify":True})
    bind({"lesson":3})
    assert len(library.versions(project="测试项目")) == 1
    assert library.versions(project="其他") == []
    batches = BatchService()
    with pytest.raises(BusinessException):
        batches.create(t,0,{},node_overrides={n:{"lesson":4}})
    with pytest.raises(BusinessException):
        batches.create(t,0,{},overrides={"lesson":4})
    batches.create(t,0,{},node_overrides={n:{"lesson":5}},scope="template")
    batch = batches.create(t,0,{},node_overrides={n:{"notify":True}})
    before = batches.load_draft(batch,duplicate=True).snapshot
    assert before["task_nodes"][0]["node_params"] == {"notify":True,"lesson":5}
    blocked = dict(SPEC,version="1.0.1",fields=[dict(SPEC["fields"][0], template=False)])
    bad = library.register("测试组件",SOURCE,[],blocked)
    check = library.upgrade(bad)
    assert check[0]["error"]
    with pytest.raises(ValueError):
        library.upgrade(bad,check)
    target = library.register("测试组件",SOURCE,[],dict(SPEC,version="1.0.2"))
    checks = library.upgrade(target)
    assert checks[0]["templates"] == ["模板"]
    library.upgrade(target, checks)
    assert db.node_dao.get_by_id(n)["component_path"] != version["component_path"]
    assert batches.load_draft(batch,duplicate=True).snapshot == before
    assert path.read_bytes() == b"# changed"


def test_component_page_and_form(local, component_app):
    from PyQt5.QtWidgets import QMessageBox
    from src.ui.config_center.ui_components import ComponentPage, VersionDialog
    from src.ui.widgets.node_params_editor import NodeParamsEditor
    page = ComponentPage()
    info = dict(name="测试组件",source=SOURCE.decode(),requires=[],definition=SPEC)
    dialog = VersionDialog(page, info)
    assert dialog.fields()[0]["batch"] is False
    with patch.object(QMessageBox,"warning") as warning:
        dialog.save()
        warning.assert_not_called()
    page.refresh()
    version, = page.versions_by_id.values()
    assert wire.read_component(library.package(version)) == info
    editor = NodeParamsEditor("monitor")
    editor.set_component(SPEC)
    assert "lesson" in editor.fixed and "notify" in editor.fixed
    assert editor.value() == {}
    editor.fixed["notify"].enabled.setChecked(True)
    assert editor.value() == {"notify":False}
    editor.close()
    page.close()


def test_component_page_paginates_and_preserves_cross_page_selection(local, tmp_path, component_app):
    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QDialog
    from src.ui.config_center.ui_components import ComponentPage, DeleteComponentsDialog

    source = tmp_path / "components" / "dev.py"
    source.parent.mkdir()
    source.write_bytes(SOURCE)
    ids = [
        library.register(f"分页组件 {number:02d}", SOURCE, [], dict(SPEC, code=f"paged_{number:02d}"),
                         "components/dev.py")
        for number in range(1, 22)
    ]
    with patch.object(library, "inspect_file", wraps=library.inspect_file) as inspect:
        page = ComponentPage()
        assert page.table.rowCount() == inspect.call_count == 10
        assert page.version_total.text() == "共 21 个版本"
        assert page.page_total.text() == "/ 3 页"
        assert not page.previous_page.isEnabled()
        assert page.version_at(0)["id"] == ids[-1]
        page.table.item(0, 0).setCheckState(Qt.Checked)
        page.next_page.click()
        assert page.table.rowCount() == 10 and inspect.call_count == 20
        assert page.version_at(0)["id"] == ids[10]
        page.table.item(0, 0).setCheckState(Qt.Checked)
        page.previous_page.click()
        assert inspect.call_count == 20
    assert page.checked_version_ids == {ids[-1], ids[10]}
    assert page.table.item(0, 0).checkState() == Qt.Checked
    page.select_all.click()
    assert page.checked_version_ids == set(ids[11:]) | {ids[10]}
    assert page.select_all.checkState() == Qt.Checked
    page.select_all.click()
    assert page.checked_version_ids == {ids[10]}
    assert page.select_all.checkState() == Qt.Unchecked
    page.select_results.click()
    assert page.checked_version_ids == set(ids)
    page.clear_checks.click()

    page.sort_versions(2)
    assert page.version_at(0)["id"] == ids[0]
    page.page_input.lineEdit().setText("3")
    QTest.keyClick(page.page_input, Qt.Key_Return)
    assert page.table.rowCount() == 1 and page.version_at(0)["id"] == ids[-1]
    assert not page.next_page.isEnabled()

    page.table.item(0, 0).setCheckState(Qt.Checked)
    page.query.setText("分页组件 01")
    QTest.keyClick(page.query, Qt.Key_Return)
    assert not page.checked_version_ids
    assert page.page_input.value() == 1 and page.version_at(0)["id"] == ids[0]
    assert page.version_total.text() == "共 1 个版本"
    page.query.clear()
    QTest.keyClick(page.query, Qt.Key_Return)
    page.page_size.setCurrentIndex(page.page_size.findData(20))
    assert page.table.rowCount() == 20 and page.page_total.text() == "/ 2 页"
    page.next_page.click()
    page.table.item(0, 0).setCheckState(Qt.Checked)
    with patch.object(DeleteComponentsDialog, "exec_", return_value=QDialog.Accepted):
        page.delete_checked_button.click()
    assert page.page_input.value() == 1 and page.table.rowCount() == 20
    assert not page.next_page.isEnabled() and not page.checked_version_ids
    page.close()


def test_legacy_scan_and_manual_upgrade(local, tmp_path):
    path = tmp_path / "components" / "old.py"
    path.parent.mkdir()
    path.write_bytes(SOURCE)
    protected = path.parent / "crm_installed" / "component.py"
    protected.parent.mkdir()
    protected.write_bytes(SOURCE)
    n = db.node_dao.add_one(dict(code="old",name="旧节点",type="monitor",component_path="components/old.py"))
    assert library.legacy_files() == [("components/old.py", {n})]
    target = library.register("组件",SOURCE,[],SPEC,"components/old.py")
    assert not library.legacy_files()
    assert db.node_dao.get_by_id(n)["component_path"] == "components/old.py"
    options = library.upgrade(target)
    assert options[0]["version"] == "开发文件"
    db.node_dao.update_by_id(n,dict(node_params={"lesson":2}))
    with pytest.raises(ValueError):
        library.upgrade(target, options)
    library.upgrade(target,library.upgrade(target))
    archive = tmp_path/db.node_dao.get_by_id(n)["component_path"]
    assert archive.read_bytes() == path.read_bytes() == SOURCE
    archive.with_name("requirements.txt").write_bytes(b"changed")
    with pytest.raises(ValueError):
        library.verify_archive(archive,[])


def test_component_metadata_migrates_from_latest_registration(tmp_path, monkeypatch):
    monkeypatch.setattr(base_db, "DB_FILE_PATH", str(tmp_path / "component-upgrade.db"))
    with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:9]):
        db.init_database()
        with db.node_dao.get_db_connection(write=True) as conn:
            for name, spec in (
                ("旧名称", dict(SPEC, description="旧说明")),
                ("新名称", dict(SPEC, code="MONITOR_SAMPLE", version="2.0.0", description="新说明")),
            ):
                conn.execute("""INSERT INTO tb_component_version
                    (name,code,version,component_path,definition,digest,pins) VALUES (?,?,?,?,?,?,?)""",
                    (name, spec["code"], spec["version"], spec["version"], json.dumps(spec), wire.sha(SOURCE), "[]"))
    db.init_database()
    latest, old = library.versions()
    assert latest["component_id"] == old["component_id"]
    assert latest["component_name"] == old["component_name"] == "新名称"
    assert latest["component_description"] == old["component_description"] == "新说明"
    assert old["name"] == "旧名称" and old["definition"]["description"] == "旧说明"


def test_component_edit_and_atomic_delete_preserve_versions_and_references(local, tmp_path):
    library.register("原名称", SOURCE, [], SPEC)
    version, = library.versions()
    component_id = version["component_id"]
    archived = wire.read_component(library.package(version))
    library.update_component(component_id, " 新名称 ", " 新说明 ")
    library.register("新版登记名称", SOURCE, [], dict(SPEC, code="MONITOR_SAMPLE", version="2.0.0"))
    library.register("独立组件", SOURCE, [], dict(SPEC, code="other"))
    latest, old = library.versions("新名称")
    assert latest["component_id"] == old["component_id"] == component_id
    assert latest["component_description"] == old["component_description"] == "新说明"
    assert wire.read_component(library.package(old)) == archived
    assert not library.versions("原名称")
    other, = library.versions("独立组件")

    node = db.node_dao.add_one(dict(code="node", name="节点", type="monitor", component_path=old["component_path"]))
    template = db.task_tmpl_dao.add_one(dict(project_id=local, name="模板", domain="local", business_type="learning",
                                           login_interval=0))
    db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(template, [{"node_id": node}], start_node_id=node)
    BatchService().create(template, 0, {})
    selection = {component_id, other["component_id"]}
    with pytest.raises(ValueError, match="节点.*引用"):
        library.delete_components(selection)
    db.node_dao.update_by_id(node, {"component_path": "components/dev.py"})
    with pytest.raises(ValueError, match="快照引用"):
        library.delete_components(selection)
    assert len(library.versions()) == 3
    library.delete_components({other["component_id"]})
    assert not library.versions("独立组件")
    assert (tmp_path / other["component_path"]).read_bytes() == SOURCE
    new_id = library.register("独立组件", SOURCE, [], dict(SPEC, code="other"))
    replacement, = library.versions("独立组件")
    assert replacement["component_path"] == "components/versions/other/1.0.0-2/component.py"
    with pytest.raises(ValueError, match="组件版本已变化"):
        library.upgrade(new_id, expected_path=other["component_path"])


def test_component_directory_accepts_windows_reserved_code(local):
    library.register("组件", SOURCE, [], dict(SPEC, code="CON.example"))
    row, = library.versions()
    assert row["code"] == "CON.example"
    assert row["component_path"] == "components/versions/~con.example/1.0.0/component.py"


def test_component_delete_rejects_version_added_after_preview(local):
    library.register("组件甲", SOURCE, [], dict(SPEC, code="a"))
    library.register("组件乙", SOURCE, [], dict(SPEC, code="b"))
    selected = {row["component_id"] for row in library.versions()}
    preview = library.preview_component_deletion(selected)
    expected_ids = {row["version_id"] for row in preview}
    new_id = library.register("组件甲", SOURCE, [], dict(SPEC, code="a", version="2.0.0"))

    with pytest.raises(ValueError, match="登记版本已变化"):
        library.delete_components(selected, expected_version_ids=expected_ids)
    assert {row["id"] for row in library.versions()} == expected_ids | {new_id}


def test_login_component_inherits_website_and_redacts_local_override(local, tmp_path, component_app):
    from PyQt5.QtWidgets import QMessageBox
    from src.frame.services.template_transfer import export_review
    from src.ui.config_center.ui_components import VersionDialog

    url = "https://passport2.chaoxing.com/login?fid=&refer="
    site = dict(key="help_url", label="帮助网页", kind="text", default=url)
    spec = dict(SPEC, code="platform_login", kind="login", fields=[site])
    dialog = VersionDialog(None, dict(name="平台登录", source=SOURCE.decode(), requires=[], definition=spec),
                           "components/login/platform.py")
    with patch.object(QMessageBox, "warning") as warning:
        dialog.login_url.setText(url)
        dialog.save()
        warning.assert_not_called()
    version, = library.versions()
    archived = wire.read_component(library.package(version))
    assert wire.component_defaults(archived["definition"]) == {"help_url": url, "login_url": url}

    node_id = db.node_dao.add_one(dict(code="login", name="登录", type="login",
                                      component_path=version["component_path"], node_params={"login_url": ""}))
    template_id = db.task_tmpl_dao.add_one(dict(project_id=local, name="登录默认地址", domain="测试",
                                               business_type="learning", login_interval=0))
    db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(template_id, [{"node_id": node_id}], start_node_id=node_id)
    with db.node_dao.get_db_connection() as conn:
        snapshot = snapshot_service.capture(conn, template_id)
    assert snapshot["task_nodes"][0]["node_params"]["login_url"] == url
    package = wire.unpack(export_review(db.node_dao, tmp_path, template_id, "2.1.5")[0])
    assert package["nodes"]["login"]["defaults"] == {"help_url": url}
    assert wire.component_defaults(next(iter(package["definitions"].values())))["login_url"] == url

    override = "https://localhost/login?device=local"
    db.node_dao.update_by_id(node_id, {"node_params": {"login_url": override}})
    with db.node_dao.get_db_connection() as conn:
        assert snapshot_service.capture(conn, template_id)["task_nodes"][0]["node_params"]["login_url"] == override
    data, _ = export_review(db.node_dao, tmp_path, template_id, "2.1.5")
    assert override.encode() not in data
    assert wire.unpack(data)["nodes"]["login"]["defaults"]["login_url"] is None


def test_component_page_edit_and_delete_actions(local, component_app):
    from PyQt5.QtCore import QPoint, Qt
    from PyQt5.QtGui import QContextMenuEvent
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QDialog, QLineEdit, QMenu, QPlainTextEdit, QPushButton
    from src.ui.config_center.ui_components import ComponentInfoDialog, ComponentPage, DeleteComponentsDialog

    for code, version, kind in (("a", "1.0.0", "monitor"), ("a", "2.0.0", "score"),
                                ("b", "10.0.0", "score"), ("c", "1.0.0", "monitor")):
        development = "components/monitor_course/a.py" if code == "a" else None
        library.register(code, SOURCE, [], dict(SPEC, code=code, version=version, kind=kind,
                                                change="版本说明" * 100), development)
    page = ComponentPage()
    page.resize(760, 480)
    page.show()
    component_app.processEvents()
    table = page.table
    header = table.horizontalHeader()
    assert table.item(0, 4).text() == "学习监控"
    assert not page.delete_checked_button.isEnabled()
    query_button = next(button for button in page.findChildren(QPushButton) if button.text() == "查询")
    assert page.query.styleSheet() == page.kind.styleSheet() == query_button.styleSheet()
    a_new = page.version_at(2)
    a_old = page.version_at(3)
    b = page.version_at(1)
    path = library.root() / a_new["component_path"]
    development = library.root() / a_new["development_path"]
    assert path.is_absolute() and path.is_file()
    assert table.item(0, 5).text() == "组件包导入"

    def check_version(index):
        rect = table.visualItemRect(table.item(index, 0))
        QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=QPoint(rect.right() - 2, rect.center().y()))

    def context_menu(index, label):
        pos = table.visualItemRect(table.item(index, 1)).center()
        viewport = table.viewport()
        event = QContextMenuEvent(QContextMenuEvent.Mouse, pos, viewport.mapToGlobal(pos))
        with patch.object(QMenu, "exec_", lambda menu, _: next(a for a in menu.actions() if a.text() == label)):
            component_app.sendEvent(viewport, event)

    check_version(3)
    assert page.checked_version_ids == {a_old["id"]}
    assert table.item(2, 0).checkState() == Qt.Unchecked
    assert page.select_all.checkState() == Qt.PartiallyChecked
    QTest.mouseClick(page.select_all, Qt.LeftButton)
    assert len(page.checked_version_ids) == 4
    assert page.selection_label.text() == "已选 4 个版本，涉及 3 个组件"
    assert page.select_all.checkState() == Qt.Checked
    QTest.mouseClick(page.select_all, Qt.LeftButton)
    assert not page.checked_version_ids and page.select_all.checkState() == Qt.Unchecked

    table.setCurrentCell(2, 0)
    QTest.keyClick(table, Qt.Key_Space)
    check_version(3)
    assert page.selection_label.text() == "已选 2 个版本，涉及 1 个组件"

    def sort_by(column):
        QTest.mouseClick(header.viewport(), Qt.LeftButton,
                         pos=QPoint(header.sectionViewportPosition(column) + 10, 10))

    sort_by(2)
    assert [page.version_at(i)["code"] for i in range(4)] == ["a", "a", "b", "c"]
    assert table.item(0, 0).checkState() == table.item(1, 0).checkState() == Qt.Checked
    assert table.item(2, 0).checkState() == Qt.Unchecked
    with patch.object(page, "export_zip") as export, patch.object(page, "upgrade") as upgrade:
        context_menu(2, "导出组件包")
        cell = table.cellWidget(2, page.ACTION_COLUMN)
        more = next(button for button in cell.findChildren(QPushButton) if button.text() == "更多")
        with patch.object(QMenu, "exec_", lambda menu, _: next(a for a in menu.actions() if a.text() == "升级引用")):
            more.click()
    export.assert_called_once_with(b)
    upgrade.assert_called_once_with(b)
    assert page.checked_version_ids == {a_old["id"], a_new["id"]}

    def show_detail(dialog):
        assert "a · 2.0.0" in dialog.windowTitle()
        assert [field.text() for field in dialog.findChildren(QLineEdit)] == [str(development), str(path)]
        edits = dialog.findChildren(QPlainTextEdit)
        assert edits[0].toPlainText() == "版本说明" * 100
        assert SOURCE.decode() in edits[1].toPlainText()
        copy = next(button for button in dialog.findChildren(QPushButton)
                    if button.accessibleName() == "复制版本存档路径")
        copy.click()
        assert component_app.clipboard().text() == str(path)
        return QDialog.Rejected

    a_new_index = next(i for i in range(4) if page.version_at(i)["id"] == a_new["id"])
    with patch.object(QDialog, "exec_", show_detail):
        table.cellDoubleClicked.emit(a_new_index, 1)

    sort_by(2)
    assert [page.version_at(i)["code"] for i in range(4)] == ["c", "b", "a", "a"]
    sort_by(3)
    assert [page.version_at(i)["version"] for i in range(4)] == ["1.0.0", "1.0.0", "2.0.0", "10.0.0"]
    assert page.checked_version_ids == {a_old["id"], a_new["id"]}
    sort_by(2)
    sort_by(2)

    def save(dialog):
        assert dialog.component_path.isReadOnly()
        assert dialog.component_path.text() == str(path)
        assert dialog.development_path.isReadOnly()
        assert dialog.development_path.text() == str(development)
        dialog.name.setText("组件甲")
        dialog.description.setPlainText("本地说明")
        dialog.save()
        return dialog.result()

    a_new_index = next(i for i in range(4) if page.version_at(i)["id"] == a_new["id"])
    with patch.object(ComponentInfoDialog, "exec_", save):
        context_menu(a_new_index, "编辑组件信息")
    assert [table.item(i, 1).text() for i in (2, 3)] == ["组件甲", "组件甲"]
    assert "本地说明" in table.item(2, 1).toolTip()
    assert page.checked_version_ids == {a_old["id"], a_new["id"]}
    page.clear_checks.click()
    assert not page.checked_version_ids
    check_version(2)
    page.query.setText("组件甲")
    QTest.keyClick(page.query, Qt.Key_Return)
    assert table.rowCount() == 2 and not page.checked_version_ids
    page.kind.setCurrentIndex(page.kind.findData("login"))
    query_button.click()
    assert not table.rowCount() and not page.select_all.isEnabled()
    page.kind.setCurrentIndex(page.kind.findData("monitor"))
    query_button.click()
    assert table.rowCount() == 1 and page.version_at(0)["id"] == a_old["id"]
    check_version(0)
    assert page.select_all.checkState() == Qt.Checked

    def confirm(dialog, result):
        impact = [line.strip() for line in dialog.impact.toPlainText().splitlines()]
        assert impact == ["组件甲（a）", "2.0.0（当前列表未显示）", "1.0.0"]
        return result

    with patch.object(DeleteComponentsDialog, "exec_", lambda dialog: confirm(dialog, QDialog.Rejected)):
        page.delete_checked_button.click()
    assert page.checked_version_ids == {a_old["id"]}
    assert len(library.versions()) == 4
    with patch.object(DeleteComponentsDialog, "exec_", lambda dialog: confirm(dialog, QDialog.Accepted)):
        page.delete_checked_button.click()
    assert {row["code"] for row in library.versions()} == {"b", "c"}
    assert not table.rowCount() and not page.delete_checked_button.isEnabled()
    page.close()
