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
    assert dialog.create_node_button is None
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


def test_component_registration_can_create_node(local, component_app):
    from PyQt5.QtWidgets import QMessageBox, QDialog
    from src.frame.dao.db_manager import db
    from src.ui.config_center.ui_components import VersionDialog

    info = dict(name="可直接建节点", source=SOURCE.decode(), requires=[], definition=SPEC,
                allow_create_node=True)
    dialog = VersionDialog(None, info)
    with patch.object(QMessageBox, "information") as notice, patch.object(QMessageBox, "warning") as warning:
        dialog.create_node_button.click()
        warning.assert_not_called()
        notice.assert_called_once()
    assert dialog.result() == QDialog.Accepted
    node, = db.node_dao.get_list()
    version, = library.versions()
    assert node["name"] == "可直接建节点"
    assert node["type"] == SPEC["kind"]
    assert node["component_path"] == version["component_path"]
    dialog.close()


def test_component_registration_keeps_registered_version_when_node_creation_fails(local, component_app):
    from PyQt5.QtWidgets import QMessageBox, QDialog
    from src.frame.common.exceptions import BusinessException
    from src.frame.dao.db_manager import db
    from src.ui.config_center.ui_components import VersionDialog

    info = dict(name="节点创建失败后保留", source=SOURCE.decode(), requires=[], definition=SPEC,
                allow_create_node=True)
    dialog = VersionDialog(None, info)
    with patch.object(db.node_dao, "add_one", side_effect=BusinessException("编号冲突")), \
            patch.object(QMessageBox, "warning") as warning:
        dialog.create_node_button.click()
        warning.assert_called_once()
    assert dialog.result() == QDialog.Accepted
    assert len(library.versions()) == 1
    dialog.close()


def test_component_name_width_drag_persist_and_reset(local, tmp_path, component_app, monkeypatch):
    from PyQt5.QtCore import QEvent, QPoint, QSettings, Qt
    from PyQt5.QtGui import QMouseEvent
    from PyQt5.QtTest import QTest
    from src.ui.config_center.ui_components import ComponentPage
    from src.ui.widgets.desktop_style import desktop_theme

    library.register("测试组件", SOURCE, [], SPEC)
    ini = str(tmp_path / "desktop.ini")
    settings = QSettings(ini, QSettings.IniFormat)
    monkeypatch.setattr(desktop_theme(), "settings", settings)

    def open_page():
        page = ComponentPage()
        page.resize(1200, 480)
        page.show()
        component_app.processEvents()
        return page

    def handle(header):
        return QPoint(header.sectionViewportPosition(2) - 1, header.height() // 2)

    page = open_page()
    table = page.table
    initial = table.columnWidth(1)
    page.resize(1300, 480)
    component_app.processEvents()
    assert table.columnWidth(1) == initial + 100
    assert not settings.contains(table.NAME_WIDTH_KEY)
    header = table.horizontalHeader()
    start = handle(header)
    end = start - QPoint(60, 0)
    QTest.mousePress(header.viewport(), Qt.LeftButton, pos=start)
    move = QMouseEvent(QEvent.MouseMove, end, Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
    component_app.sendEvent(header.viewport(), move)
    QTest.mouseRelease(header.viewport(), Qt.LeftButton, pos=end)
    assert table.columnWidth(1) == initial + 40
    assert page.version_sort is None
    page.toggle_group(0, 1)
    assert table.rowCount() == 2 and table.columnWidth(1) == initial + 40
    page.refresh()
    page.resize(1100, 480)
    component_app.processEvents()
    assert table.columnWidth(1) == initial + 40
    settings.sync()
    page.close()

    monkeypatch.setattr(desktop_theme(), "settings", QSettings(ini, QSettings.IniFormat))
    page = open_page()
    header = page.table.horizontalHeader()
    assert page.table.columnWidth(1) == initial + 40
    QTest.mouseDClick(header.viewport(), Qt.LeftButton, pos=handle(header))
    component_app.processEvents()
    assert page.table.columnWidth(1) == initial
    assert not desktop_theme().settings.contains(page.table.NAME_WIDTH_KEY)
    page.table.setColumnWidth(2, page.table.columnWidth(2) + 24)
    assert page.table.columnWidth(1) == initial - 24
    page.close()


def test_component_fixed_actions_scroll_and_menus(local, component_app, tmp_path, monkeypatch):
    from PyQt5.QtCore import QPoint, QSettings, Qt
    from PyQt5.QtGui import QWheelEvent
    from PyQt5.QtWidgets import QMenu, QPushButton
    from src.ui.config_center.ui_components import ComponentPage
    from src.ui.widgets.desktop_style import desktop_theme

    monkeypatch.setattr(desktop_theme(), "settings", QSettings(str(tmp_path / "desktop.ini"), QSettings.IniFormat))
    for i in range(12):
        library.register(f"组件 {i}", SOURCE, [], dict(SPEC, code=f"sample_{i:02d}"))
    latest = library.versions()[0]
    db.node_dao.add_one(dict(code="bound", name="节点", type="monitor", component_path=latest["component_path"]))
    page = ComponentPage()
    page.resize(780, 365)
    page.show()
    component_app.processEvents()
    table = page.table
    actions = table.actions

    def buttons(row):
        cell = actions.indexWidget(table.model().index(row, page.ACTION_COLUMN))
        return {button.text(): button for button in cell.findChildren(QPushButton)}

    def choose(row, text):
        with patch.object(QMenu, "exec_", lambda menu, _: next(a for a in menu.actions() if a.text() == text)):
            buttons(row)["更多"].click()

    def check_alignment():
        component_app.processEvents()
        assert table.viewport().height() == actions.viewport().height()
        assert table.verticalScrollBar().maximum() == actions.verticalScrollBar().maximum()
        assert table.rowViewportPosition(0) == actions.rowViewportPosition(0)
        assert table.viewport().mapTo(page, QPoint()).y() == actions.viewport().mapTo(page, QPoint()).y()

    assert actions.model() is table.model() and table.isColumnHidden(page.ACTION_COLUMN)
    assert set(buttons(0)) == {"登记新版", "更多"}
    with patch.object(page, "edit_info") as edit:
        choose(0, "编辑组件信息")
        edit.assert_called_once_with(page.version_at(0))
    page.toggle_group(0, 1)
    check_alignment()
    assert set(buttons(1)) == {"详情", "更多"}
    with patch.object(page, "show_references") as refs:
        choose(1, "不可删除原因")
        refs.assert_called_once_with(page.version_at(1))
    x = buttons(1)["详情"].mapTo(page, QPoint()).x()
    assert table.horizontalScrollBar().maximum() > 0
    table.horizontalScrollBar().setValue(table.horizontalScrollBar().maximum())
    check_alignment()
    assert buttons(1)["详情"].mapTo(page, QPoint()).x() == x
    assert table.columnViewportPosition(8) + table.columnWidth(8) <= table.viewport().width()
    with patch.object(page, "detail") as detail:
        page.refresh()
        buttons(1)["详情"].click()
        detail.assert_called_once_with(page.version_at(1))
    wheel = QWheelEvent(QPoint(30, 30), QPoint(30, 30), QPoint(), QPoint(0, -120),
                        Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
    component_app.sendEvent(table.viewport(), wheel)
    check_alignment()
    assert table.verticalScrollBar().value() > 0
    actions.verticalScrollBar().setValue(actions.verticalScrollBar().maximum())
    check_alignment()
    assert table.verticalScrollBar().value() == table.verticalScrollBar().maximum()
    page.resize(1320, 390)
    check_alignment()
    assert table.horizontalScrollBar().maximum() == 0
    table.setColumnWidth(1, 920)
    check_alignment()
    assert table.horizontalScrollBar().maximum() > 0
    page.sort_versions(2)
    page.toggle_group(0, 1)
    check_alignment()
    with patch.object(page, "confirm_trash") as trash:
        choose(1, "移入回收站")
        trash.assert_called_once_with([page.version_at(1)])
    page.next_page.click()
    check_alignment()
    assert page.version_at(0)["code"] in buttons(0)["登记新版"].accessibleName()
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
        assert page.table.rowCount() == 10 and inspect.call_count == 0
        assert page.version_total.text() == "共 21 个组件"
        assert page.page_total.text() == "/ 3 页"
        assert not page.previous_page.isEnabled()
        assert page.version_at(0)["id"] == ids[-1]
        assert not page.select_all.isEnabled()
        page.toggle_group(0, 1)
        assert inspect.call_count == 1
        page.table.item(1, 0).setCheckState(Qt.Checked)
        page.toggle_group(0, 1)
        assert page.checked_version_ids == {ids[-1]}
        page.next_page.click()
        assert page.table.rowCount() == 10
        assert page.version_at(0)["id"] == ids[10]
        page.toggle_group(0, 1)
        page.select_all.click()
        page.previous_page.click()
        page.toggle_group(0, 1)
        assert inspect.call_count == 2
    assert page.checked_version_ids == {ids[-1], ids[10]}
    assert page.table.item(1, 0).checkState() == Qt.Checked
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
    assert page.table.rowCount() == 2 and page.version_at(0)["id"] == ids[-1]
    assert not page.next_page.isEnabled()

    page.table.item(1, 0).setCheckState(Qt.Checked)
    page.query.setText("分页组件 01")
    QTest.keyClick(page.query, Qt.Key_Return)
    assert not page.checked_version_ids
    assert page.page_input.value() == 1 and page.version_at(0)["id"] == ids[0]
    assert page.version_total.text() == "共 1 个组件"
    page.query.clear()
    QTest.keyClick(page.query, Qt.Key_Return)
    page.page_size.setCurrentIndex(page.page_size.findData(20))
    assert page.table.rowCount() == 20 and page.page_total.text() == "/ 2 页"
    page.next_page.click()
    page.toggle_group(0, 1)
    page.table.item(1, 0).setCheckState(Qt.Checked)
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
    selection = [old, other]
    with pytest.raises(ValueError, match="节点.*引用"):
        library.trash_versions(selection)
    db.node_dao.update_by_id(node, {"component_path": "components/dev.py"})
    with pytest.raises(ValueError, match="快照引用"):
        library.trash_versions(selection)
    assert len(library.versions()) == 3
    assert not library.versions(deleted=True)
    library.trash_versions([latest, other])
    assert library.versions("新名称")[0]["id"] == old["id"]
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


def test_batch_references_deduplicate_and_open_details(local, component_app):
    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QAbstractItemView
    from src.ui.config_center.ui_components import BatchReferencesDialog, ComponentPage

    library.register("课程", SOURCE, [], SPEC)
    version, = library.versions()
    nodes = [db.node_dao.add_one(dict(code=f"n{i}", name=f"节点 {i}", type="monitor",
                                      component_path=version["component_path"])) for i in range(2)]
    template = db.task_tmpl_dao.add_one(dict(project_id=local, name="课程模板", domain="local",
                                            business_type="learning", login_interval=0))
    db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(template, [
        dict(node_id=nodes[0], next_node_id=nodes[1]), dict(node_id=nodes[1], pre_node_id=nodes[0])
    ], start_node_id=nodes[0])
    service = BatchService()
    ids = [service.create(template, 0, {}) for _ in range(11)]
    rows = library.batch_references(version["id"])
    assert [r["id"] for r in rows] == ids[::-1]
    assert set(rows[0]) == {"id", "batch_no", "execute_status", "project_name", "task_tmpl_name"}
    page = ComponentPage()
    page.toggle_group(0, 1)
    page.show()
    component_app.processEvents()
    assert page.table.horizontalHeaderItem(8).text() == "批次引用"
    link = page.table.cellWidget(1, 8)
    assert link.text() == "11"
    opened = []
    with patch.object(BatchReferencesDialog, "exec_", lambda dialog: opened.append(dialog)):
        QTest.mouseClick(link, Qt.LeftButton)
        dialog, = opened
        assert "V1.0.0" in dialog.windowTitle()
        assert dialog.table.editTriggers() == QAbstractItemView.NoEditTriggers
        assert dialog.pager.total.text() == "共 11 个批次"
        assert dialog.table.rowCount() == 10
        assert dialog.table.item(0, 1).text() == rows[0]["batch_no"]
        assert dialog.table.item(0, 2).text() == "待运行"
        assert dialog.table.item(0, 4).text() == "课程模板"
        dialog.pager.next.click()
        assert dialog.table.rowCount() == 1 and dialog.table.item(0, 0).text() == str(ids[0])
    page.close()


def test_snapshot_counts_and_protected_version_actions(local, component_app):
    from src.ui.config_center.ui_components import ComponentPage
    from PyQt5.QtWidgets import QMessageBox

    for version in ("1.0.0", "2.0.0", "3.0.0"):
        library.register("课程", SOURCE, [], dict(SPEC, version=version))
    unused, first, second = library.versions()
    nodes = [db.node_dao.add_one(dict(code=f"n{i}", name="节点", type="monitor", component_path=r["component_path"]))
             for i, r in enumerate((first, second))]
    template = db.task_tmpl_dao.add_one(dict(project_id=local, name="模板", domain="local",
                                            business_type="learning", login_interval=0))
    db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(template, [
        dict(node_id=nodes[0], next_node_id=nodes[1]), dict(node_id=nodes[1], pre_node_id=nodes[0])
    ], start_node_id=nodes[0])
    batch = BatchService().create(template, 0, {})
    db.node_dao.update_by_id(nodes[0], {"component_path": "components/dev.py"})
    page = ComponentPage()
    page.toggle_group(0, 1)
    assert [page.version_at(i)["batches"] for i in (1, 2, 3)] == [0, 1, 1]
    assert page.table.cellWidget(1, 8) is None and page.table.item(1, 8).text() == "0"
    assert library.batch_references(unused["id"]) == []
    assert [b["id"] for b in library.batch_references(first["id"])] == [batch]
    assert page.version_at(2)["nodes"] == 0
    assert page.table.key_at(2) is None and page.table.key_at(3) is None
    page.select_results.click()
    assert page.checked_version_ids == {unused["id"]}
    with patch.object(QMessageBox, "information") as message:
        page.show_references(first)
        assert f"批次 {batch}" in message.call_args.args[2]
    page.query.setText("V1.0.0")
    page.apply_filters()
    assert not page.checked_version_ids and not page.select_results.isEnabled()
    assert page.table.rowCount() == 2
    assert page.table.item(0, 4).text() == "匹配 1 个版本"
    page.close()


@pytest.mark.parametrize("missing", [False, True])
def test_purge_one_of_several_same_number_versions(local, tmp_path, component_app, missing):
    from PyQt5.QtWidgets import QMessageBox
    from src.ui.config_center.ui_components import ComponentPage, RecycleBinDialog

    first = library.register("课程", SOURCE, [], SPEC)
    old, = library.versions()
    library.trash_versions([old])
    path = tmp_path / old["component_path"]
    if missing:
        # 模拟文件清理已完成、数据库记录尚未清除的情况。
        path.unlink()
        path.with_name("requirements.txt").unlink()
        path.parent.rmdir()
    second = library.register("课程", b"# second", [], SPEC)
    library.trash_versions(library.versions())
    third = library.register("课程", b"# third", [], SPEC)
    page = ComponentPage()
    recycle = RecycleBinDialog(page)
    assert recycle.table.rowCount() == 2
    index = next(i for i, row in enumerate(recycle.rows) if row["id"] == first)
    assert f"#{first}" in recycle.table.item(index, 2).text()
    with patch.object(QMessageBox, "warning", return_value=QMessageBox.Yes) as warning:
        recycle.run(recycle.purge, recycle.rows[index])
        assert f"#{first}" in warning.call_args.args[2]
    assert not path.parent.exists()
    retained, = recycle.rows
    active, = library.versions()
    assert retained["id"] == second and active["id"] == third
    assert (tmp_path / retained["component_path"]).read_bytes() == b"# second"
    assert (tmp_path / active["component_path"]).read_bytes() == b"# third"
    recycle.close()
    page.close()


def test_trash_restore_conflict_and_purge(local, tmp_path):
    development = tmp_path / "dev.py"
    development.write_bytes(SOURCE)
    first = library.register("组件甲", SOURCE, [], SPEC, "dev.py")
    old, = library.versions()
    library.trash_versions([old])
    with pytest.raises(ValueError, match="组件版本已变化"):
        library.upgrade(first)
    with pytest.raises(BusinessException, match="回收站"):
        db.node_dao.add_one(dict(code="old", name="旧", component_path=old["component_path"], type="monitor"))
    removed, = library.versions(deleted=True)
    library.register("组件甲", b"# new", [], SPEC, "dev.py")
    new, = library.versions()
    for conflict in (None, "bad", "1.0.0"):
        with pytest.raises(library.VersionConflict):
            library.restore_version(removed, conflict)
    library.restore_version(removed, "1.0.1")
    restored = next(r for r in library.versions() if r["id"] == first)
    assert restored["version"] == "1.0.1"
    assert wire.read_component(library.package(restored))["definition"]["version"] == "1.0.1"
    assert not library.versions(deleted=True)
    with pytest.raises(ValueError, match="已变化"):
        library.trash_versions([old])
    library.trash_versions([restored])
    with pytest.raises(ValueError, match="已变化"):
        library.purge_version(removed)
    current, = library.versions(deleted=True)
    library.purge_version(current)
    assert not (tmp_path / old["component_path"]).parent.exists()
    assert (tmp_path / new["component_path"]).read_bytes() == b"# new"
    assert development.read_bytes() == SOURCE
    assert not library.versions(deleted=True)
    assert library.versions()[0]["id"] == new["id"]


def test_trash_file_failure_and_retry(local, tmp_path, monkeypatch):
    from pathlib import Path
    library.register("组件甲", SOURCE, [], SPEC)
    library.trash_versions(library.versions())
    row, = library.versions(deleted=True)
    path = tmp_path / row["component_path"]
    path.write_bytes(b"# changed")
    with pytest.raises(ValueError, match="存档内容"):
        library.restore_version(row)
    path.write_bytes(SOURCE)
    extra = path.with_name("other.py")
    extra.write_bytes(b"# keep")
    with pytest.raises(ValueError, match="其他文件"):
        library.purge_version(row)
    assert extra.exists() and path.exists()
    extra.unlink()
    unlink = Path.unlink

    def fail_pins(file, **kwargs):
        if file.name == "requirements.txt":
            raise PermissionError("busy")
        unlink(file, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(Path, "unlink", fail_pins)
        with pytest.raises(PermissionError):
            library.purge_version(row)
    pending, = library.versions(deleted=True)
    assert pending["purge_pending"]
    with pytest.raises(ValueError, match="正在清理"):
        library.restore_version(pending)
    library.purge_version(pending)
    assert not library.versions(deleted=True)
    assert not path.parent.exists()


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
    assert table.rowCount() == 3
    assert table.item(2, 4).text() == "共 2 个版本"
    for index in (2, 1, 0):
        rect = table.visualItemRect(table.item(index, 1))
        QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=rect.center())
    assert table.rowCount() == 7
    assert table.item(1, 4).text() == "学习监控"
    assert not page.delete_checked_button.isEnabled()
    query_button = next(button for button in page.findChildren(QPushButton) if button.text() == "查询")
    assert page.query.styleSheet() == page.kind.styleSheet() == query_button.styleSheet()
    a_new = page.version_at(5)
    a_old = page.version_at(6)
    b = page.version_at(3)
    path = library.root() / a_new["component_path"]
    development = library.root() / a_new["development_path"]
    assert path.is_absolute() and path.is_file()
    assert table.item(1, 5).text() == "组件包导入"

    def check_version(index):
        rect = table.visualItemRect(table.item(index, 0))
        QTest.mouseClick(table.viewport(), Qt.LeftButton, pos=QPoint(rect.right() - 2, rect.center().y()))

    def context_menu(index, label):
        pos = table.visualItemRect(table.item(index, 1)).center()
        viewport = table.viewport()
        event = QContextMenuEvent(QContextMenuEvent.Mouse, pos, viewport.mapToGlobal(pos))
        with patch.object(QMenu, "exec_", lambda menu, _: next(a for a in menu.actions() if a.text() == label)):
            component_app.sendEvent(viewport, event)

    check_version(6)
    assert page.checked_version_ids == {a_old["id"]}
    assert table.item(5, 0).checkState() == Qt.Unchecked
    assert page.select_all.checkState() == Qt.PartiallyChecked
    QTest.mouseClick(page.select_all, Qt.LeftButton)
    assert len(page.checked_version_ids) == 4
    assert page.selection_label.text() == "已选 4 个版本，涉及 3 个组件"
    assert page.select_all.checkState() == Qt.Checked
    QTest.mouseClick(page.select_all, Qt.LeftButton)
    assert not page.checked_version_ids and page.select_all.checkState() == Qt.Unchecked

    table.setCurrentCell(5, 0)
    QTest.keyClick(table, Qt.Key_Space)
    check_version(6)
    assert page.selection_label.text() == "已选 2 个版本，涉及 1 个组件"

    def sort_by(column):
        QTest.mouseClick(header.viewport(), Qt.LeftButton,
                         pos=QPoint(header.sectionViewportPosition(column) + 10, 10))

    sort_by(2)
    assert [r["code"] for r, header_row in page.visible_rows if not header_row] == ["a", "a", "b", "c"]
    assert table.item(2, 0).checkState() == table.item(1, 0).checkState() == Qt.Checked
    assert table.item(4, 0).checkState() == Qt.Unchecked
    with patch.object(page, "export_zip") as export, patch.object(page, "upgrade") as upgrade:
        context_menu(4, "导出组件包")
        cell = table.actions.indexWidget(table.model().index(4, page.ACTION_COLUMN))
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

    a_new_index = next(i for i, (r, group) in enumerate(page.visible_rows) if not group and r["id"] == a_new["id"])
    with patch.object(QDialog, "exec_", show_detail):
        table.cellDoubleClicked.emit(a_new_index, 1)

    sort_by(2)
    assert [r["code"] for r, group in page.visible_rows if not group] == ["c", "b", "a", "a"]
    sort_by(3)
    assert [r["version"] for r, group in page.visible_rows if not group] == ["1.0.0", "2.0.0", "1.0.0", "10.0.0"]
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

    a_new_index = next(i for i, (r, group) in enumerate(page.visible_rows) if not group and r["id"] == a_new["id"])
    with patch.object(ComponentInfoDialog, "exec_", save):
        context_menu(a_new_index, "编辑组件信息")
    assert table.item(4, 1).text() == "组件甲"
    assert "本地说明" in table.item(4, 1).toolTip()
    assert page.checked_version_ids == {a_old["id"], a_new["id"]}
    page.clear_checks.click()
    assert not page.checked_version_ids
    check_version(5)
    page.query.setText("组件甲")
    QTest.keyClick(page.query, Qt.Key_Return)
    assert table.rowCount() == 1 and not page.checked_version_ids
    page.kind.setCurrentIndex(page.kind.findData("login"))
    query_button.click()
    assert not table.rowCount() and not page.select_all.isEnabled()
    page.kind.setCurrentIndex(page.kind.findData("monitor"))
    query_button.click()
    assert table.rowCount() == 1 and page.version_at(0)["id"] == a_old["id"]
    page.toggle_group(0, 1)
    check_version(1)
    assert page.select_all.checkState() == Qt.Checked

    def confirm(dialog, result):
        impact = [line.strip() for line in dialog.impact.toPlainText().splitlines()]
        assert impact == ["组件甲（a）", "V1.0.0"]
        return result

    with patch.object(DeleteComponentsDialog, "exec_", lambda dialog: confirm(dialog, QDialog.Rejected)):
        page.delete_checked_button.click()
    assert page.checked_version_ids == {a_old["id"]}
    assert len(library.versions()) == 4
    with patch.object(DeleteComponentsDialog, "exec_", lambda dialog: confirm(dialog, QDialog.Accepted)):
        page.delete_checked_button.click()
    assert {row["code"] for row in library.versions()} == {"a", "b", "c"}
    assert not table.rowCount() and not page.delete_checked_button.isEnabled()
    page.reset_filters()
    page.query.setText("V2.0.0")
    page.apply_filters()
    assert table.rowCount() == 2 and page.version_at(1)["id"] == a_new["id"]
    from src.ui.config_center.ui_components import RecycleBinDialog
    from PyQt5.QtWidgets import QInputDialog, QMessageBox
    library.register("组件甲", b"# new", [], dict(SPEC, code="a"))
    recycle = RecycleBinDialog(page)
    assert recycle.table.rowCount() == 1
    with patch.object(QInputDialog, "getText", return_value=("", False)):
        recycle.restore(recycle.rows[0])
    assert len(library.versions(deleted=True)) == 1
    with patch.object(QInputDialog, "getText", return_value=("1.0.1", True)):
        next(btn for btn in recycle.table.cellWidget(0, 4).findChildren(QPushButton) if btn.text() == "恢复").click()
    assert recycle.table.rowCount() == 0
    recovered, = library.versions("1.0.1")
    assert recovered["id"] == a_old["id"]
    library.trash_versions([recovered])
    recycle.refresh()
    with patch.object(QMessageBox, "warning", return_value=QMessageBox.Cancel):
        recycle.purge(recycle.rows[0])
    assert len(library.versions(deleted=True)) == 1
    with patch.object(QMessageBox, "warning", return_value=QMessageBox.Yes):
        next(btn for btn in recycle.table.cellWidget(0, 4).findChildren(QPushButton) if btn.text() == "彻底删除").click()
    assert not library.versions(deleted=True)
    recycle.close()
    page.close()
