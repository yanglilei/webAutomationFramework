import sqlite3
from unittest.mock import patch
import pytest

with patch.object(sqlite3,"connect",side_effect=AssertionError("导入不得连接业务库")):
    from src.frame.dao import base_db
    from src.frame.dao.db_manager import db
    from src.frame.common.exceptions import BusinessException
    from src.frame.services.settings_service import SettingsService
    from src.frame.services.template_service import TemplateService
    from src.frame.services.batch_service import BatchService
    from src.frame.services.snapshot_service import read


@pytest.fixture(scope="session", autouse=True)
def template_application():
    # Preserve Qt shared signals between template page tests.
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication(["template-test", "-platform", "offscreen"])
    yield app


@pytest.fixture
def model(tmp_path,monkeypatch):
    monkeypatch.setattr(base_db,"DB_FILE_PATH",str(tmp_path/"config.db"))
    db.init_database()
    p=db.project_dao.add_one({"name":"项目","remark":""})
    t=db.task_tmpl_dao.add_one(dict(project_id=p,domain="mock",name="模板一",business_type="learning",login_interval=4))
    a=db.node_dao.add_one(dict(code="a",name="a",type="login",component_path="mock",node_params={"login_url":"mock"}))
    b=db.node_dao.add_one(dict(code="b",name="b",type="monitor",component_path="mock"))
    db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(t,[{"node_id":a,"next_node_id":b},
        {"node_id":b,"node_params":{"poll_interval":5},"pre_node_id":a}],start_node_id=a)
    return TemplateService(),SettingsService(),t,a,b


def test_copy_independent_and_disable_preserves_snapshot(model):
    templates,settings,t,a,b=model
    db.task_tmpl_config_dao.save_task_tmpl_config(t,{"headless_mode":False,"unknown":{"a":1}})
    batch=BatchService().create(t,0,{})
    new=templates.copy(t,"模板副本")
    copied=db.task_tmpl_dao.get_by_id(new)
    assert copied["start_node_id"]==a and copied["status"]==0
    original=db.node_dao.get_by_task_tmpl_id(t)
    duplicate=db.node_dao.get_by_task_tmpl_id(new)
    assert [r["node_id"] for r in original]==[r["node_id"] for r in duplicate]
    assert {r["id"] for r in original}.isdisjoint({r["id"] for r in duplicate})
    db.task_tmpl_node_mapping_dao.update_by_id(duplicate[1]["id"],{"bind_node_params":{"poll_interval":10}})
    assert db.node_dao.get_by_task_tmpl_id(t)[1]["node_params"]["poll_interval"]==5
    db.task_tmpl_config_dao.update_single_config_item(new,"unknown",{"a":2})
    assert db.task_tmpl_config_dao.get_by_task_tmpl_id(t)["unknown"]=={"a":1}
    templates.set_status([new],1)
    templates.toggle_favorite(new)
    assert templates.list({"favorite":1})[0][0]["id"]==new
    with pytest.raises(BusinessException, match="模板状态无效"):
        templates.set_status([t], 2)
    with pytest.raises(BusinessException, match="模板状态无效"):
        db.task_tmpl_dao.update_by_id(t, {"status": 2})
    templates.set_status([t], 0)
    assert templates.list({"status": 0}, source="local")[0][0]["id"] == t
    with pytest.raises(BusinessException):
        BatchService().create(t,0,{})
    with db.get_db_connection() as conn:
        row=conn.execute("SELECT * FROM tb_task_batch WHERE id=?",(batch,)).fetchone()
        assert read(conn,row)["task_tmpl"]["status"]==1


def test_copy_rollback_and_draft(model):
    templates,_,t,_,_=model
    with db.get_db_connection(write=True) as conn:
        conn.execute("""CREATE TRIGGER reject_copy BEFORE INSERT ON tb_task_tmpl_node_mapping
          WHEN NEW.task_tmpl_id<>1 BEGIN SELECT RAISE(ABORT,'forced'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        templates.copy(t,"失败副本")
    assert templates.list({"name":"失败副本"})[1]==0
    p=db.task_tmpl_dao.get_by_id(t)["project_id"]
    draft=templates.create_draft({"name":"新模板","domain":"mock","business_type":"learning","project_id":p})
    assert db.task_tmpl_dao.get_by_id(draft)["status"]==0
    with pytest.raises(BusinessException,match="起点"):
        templates.set_status([draft],1)


def test_copy_dialog_suggests_available_template_names(model):
    from PyQt5.QtWidgets import QApplication, QInputDialog, QMessageBox
    from src.ui.config_center.ui_template_manager import TemplateManagerPage

    templates, _, template_id, _, _ = model
    source = db.task_tmpl_dao.get_by_id(template_id)
    app = QApplication.instance() or QApplication(["template-test", "-platform", "offscreen"])
    if not isinstance(app, QApplication):
        pytest.skip("需要 QApplication 的独立图形测试进程")

    def accept_suggestion(*args, text):
        return text, True

    def accept_after_another_copy(*args, text):
        templates.copy(template_id)
        return text, True

    with patch.object(TemplateManagerPage, "first_load_data"), \
            patch.object(TemplateManagerPage, "async_refresh_table"), \
            patch.object(QInputDialog, "getText", side_effect=accept_suggestion) as get_text, \
            patch.object(QMessageBox, "information"), patch.object(QMessageBox, "warning") as warning:
        page = TemplateManagerPage()
        try:
            page.copy_template(source)
            assert get_text.call_args.kwargs["text"] == "模板一（副本）"
            assert db.task_tmpl_dao.get_by_name("模板一（副本）")["status"] == 0

            page.copy_template(source)
            assert get_text.call_args.kwargs["text"] == "模板一（副本2）"
            assert db.task_tmpl_dao.get_by_name("模板一（副本2）")["status"] == 0

            get_text.side_effect = accept_after_another_copy
            page.copy_template(source)
            assert get_text.call_args.kwargs["text"] == "模板一（副本3）"
            assert db.task_tmpl_dao.get_by_name("模板一（副本4）")["status"] == 0

            get_text.side_effect = None
            get_text.return_value = "手动命名的副本", True
            page.copy_template(source)
            assert db.task_tmpl_dao.get_by_name("手动命名的副本")["status"] == 0
            warning.assert_not_called()
            with pytest.raises(BusinessException, match="模板名称已存在"):
                templates.copy(template_id, "手动命名的副本")
        finally:
            page.close()


def test_template_status_menu_actions(model):
    from PyQt5.QtCore import Qt
    from PyQt5.QtWidgets import QApplication, QMessageBox, QPushButton
    from src.ui.config_center.ui_template_manager import TemplateManagerPage

    templates, _, template_id, _, _ = model
    templates.set_status([template_id], 0)
    app = QApplication.instance() or QApplication(["template-test", "-platform", "offscreen"])
    if not isinstance(app, QApplication):
        pytest.skip("需要 QApplication 的独立图形测试进程")

    with patch("sys.excepthook") as exception_hook, \
            patch.object(QMessageBox, "warning") as warning, \
            patch.object(QMessageBox, "question") as confirm:
        page = TemplateManagerPage()

        def finish_refresh():
            for worker in list(page.async_task_scheduler.workers.values()):
                assert worker.wait(5000)
            app.processEvents()

        try:
            finish_refresh()
            menu_button = next(button for button in page.findChildren(QPushButton) if button.text() == "模板操作")
            actions = {action.text(): action for action in menu_button.menu().actions()}
            status_filter = page.query_widgets["status"]
            assert [status_filter.itemText(i) for i in range(status_filter.count())] == ["全部", "启用", "停用"]
            for title, status in (("启用选中模板", 1), ("停用选中模板", 0)):
                page.table.item(0, 0).setCheckState(Qt.Checked)
                actions[title].trigger()
                exception_hook.assert_not_called()
                warning.assert_not_called()
                finish_refresh()
                assert db.task_tmpl_dao.get_by_id(template_id)["status"] == status
                assert page.get_all_rows()[0]["status"] == status
                assert page.get_selected_rows() == []
            assert "归档选中模板" not in actions
            assert "永久删除选中模板…" in actions
            confirm.assert_not_called()
            with db.task_tmpl_dao.get_db_connection(write=True) as conn:
                conn.execute("INSERT INTO tb_crm_template_origin VALUES (?, 'old', '1', 1)", (template_id,))
            assert "解除 CRM 历史关联…" not in actions and "导出到 CRM…" not in actions
            assert page.get_records({})[1] == 0
            page.service.unlink_legacy_origin(page.service.legacy_origin(template_id))
            page.async_refresh_table()
            finish_refresh()
            assert page.get_all_rows()[0]["crm_origin"] == "本地模板"
            page.table.item(0, 0).setCheckState(Qt.Checked)
            with patch.object(QMessageBox, "exec_", return_value=QMessageBox.Cancel) as decision, \
                    patch.object(page, "_deletion_report") as report:
                actions["永久删除选中模板…"].trigger()
                assert db.task_tmpl_dao.get_by_id(template_id)
                assert len(page.get_selected_rows()) == 1
                decision.return_value = QMessageBox.Yes
                actions["永久删除选中模板…"].trigger()
                finish_refresh()
                report.assert_called_once()
                assert "已删除 1 个" in report.call_args.args[1]
                assert not page.get_selected_rows()
                assert not page.get_all_rows()
            warning.assert_not_called()
            exception_hook.assert_not_called()
        finally:
            page.close()


def test_template_column_width_survives_refresh(model):
    from PyQt5.QtCore import QEvent, QPoint, Qt
    from PyQt5.QtGui import QMouseEvent
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QApplication, QHeaderView
    from src.ui.config_center.ui_template_manager import TemplateManagerPage

    app = QApplication.instance() or QApplication(["template-test", "-platform", "offscreen"])
    if not isinstance(app, QApplication):
        pytest.skip("需要 QApplication 的独立图形测试进程")

    page = TemplateManagerPage()

    def finish_refresh():
        for worker in list(page.async_task_scheduler.workers.values()):
            assert worker.wait(5000)
        app.processEvents()

    try:
        page.resize(920, 550)
        page.show()
        finish_refresh()
        table = page.table
        header = table.horizontalHeader()
        assert header.sectionResizeMode(0) == QHeaderView.Fixed
        assert table.columnWidth(0) == 40
        assert all(header.sectionResizeMode(column) == QHeaderView.Interactive
                   for column in range(1, header.count()) if not table.isColumnHidden(column))
        name_column = next(i for i, column in enumerate(page._table_headers) if column.field_name == "name")
        width = table.columnWidth(name_column)
        viewport = header.viewport()
        start = QPoint(header.sectionViewportPosition(name_column) + width - 1, viewport.height() // 2)
        end = QPoint(viewport.width() - 5, start.y())
        QTest.mousePress(viewport, Qt.LeftButton, pos=start)
        app.sendEvent(viewport, QMouseEvent(QEvent.MouseMove, end, Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        QTest.mouseRelease(viewport, Qt.LeftButton, pos=end)
        resized_width = table.columnWidth(name_column)
        assert resized_width > width
        assert table.horizontalScrollBar().maximum() > 0

        page.async_refresh_table()
        finish_refresh()
        assert table.columnWidth(name_column) == resized_width
    finally:
        page.close()


def test_settings_atomic_and_search_metadata(model):
    _,settings,t,_,_=model
    general={"name":"报表目录","value":"D:/exports","remark":"证书保存","group":"文件目录"}
    rows,groups,_=settings.load()
    settings.save_editor(rows,groups,{"headless_mode":False},{"custom_dir":general})
    rows,groups,_=settings.load()
    assert rows["headless_mode"]["value"]=="0"
    assert groups["custom_dir"]=="文件目录"
    settings.favorite("custom_dir",True)
    assert "custom_dir" in settings.load()[2]
    batch=BatchService().create(t,0,{})
    settings.save_changes({"headless_mode":True},settings.business_values())
    with pytest.raises(BusinessException,match="其他窗口"):
        settings.save_editor(rows,groups,{"headless_mode":False},{"custom_dir":None})
    assert "custom_dir" in settings.load()[0]
    with db.get_db_connection() as conn:
        row=conn.execute("SELECT * FROM tb_task_batch WHERE id=?",(batch,)).fetchone()
        assert read(conn,row)["global_config"]["headless_mode"]=="0"
    new_rows,new_groups,_=settings.load()
    settings.save_editor(new_rows,new_groups,{},{"custom_dir":None})
    assert "custom_dir" not in settings.load()[0]


def test_template_defaults_inheritance_and_legacy_nested(model):
    templates,settings,t,_,_=model
    settings.save_changes({"default_login_interval":8,"headless_mode":True}, {})
    db.task_tmpl_config_dao.save_task_tmpl_config(t,{"driver_config":{"headless_mode":False,"incognito_mode":"0"},"custom":5})
    row,raw,g,inherit,effective=templates.defaults(t)
    assert effective.values["headless_mode"] is False
    templates.save_defaults(t,row,raw,g,{"default_login_interval":0},{"headless_mode"},
                            {"driver_config":raw["driver_config"],"custom":5})
    row,raw,g,inherit,effective=templates.defaults(t)
    assert effective.values["default_login_interval"]==0
    assert effective.values["headless_mode"] is True
    assert effective.values["incognito_mode"] is False
    assert raw["custom"]==5
    templates.save_defaults(t,row,raw,g,{},{"default_login_interval"},
                            {"driver_config":raw["driver_config"],"custom":5})
    assert templates.defaults(t)[4].values["default_login_interval"]==8


def test_repair_invalid_legacy_parameters(model):
    templates,settings,t,_,_=model
    with db.get_db_connection(write=True) as conn:
        conn.execute("INSERT INTO tb_task_tmpl_config(task_tmpl_id,task_tmpl_global_config_json) VALUES (?,?)",(t,"{"))
    with pytest.raises(BusinessException):
        templates.defaults(t)
    with pytest.raises(BusinessException):
        templates.repair_raw(t,"{",'{"headless_mode":"invalid"}')
    assert templates.raw_config(t)=="{"
    templates.repair_raw(t,"{",'{"headless_mode":false}')
    assert templates.defaults(t)[4].values["headless_mode"] is False


def test_synced_task_type_is_selectable_for_new_templates(model, tmp_path, monkeypatch):
    from PyQt5.QtWidgets import QApplication
    from src.frame.services.task_type_catalog import task_types, update_task_types
    from src.ui.config_center.ui_template_manager import TemplateManagerPage
    from src.utils.sys_path_utils import SysPathUtils

    monkeypatch.setattr(SysPathUtils, "get_data_file_dir", classmethod(lambda cls: str(tmp_path)))
    app = QApplication.instance() or QApplication(["template-catalog-test", "-platform", "offscreen"])
    if not isinstance(app, QApplication):
        pytest.skip("需要 QApplication 的独立图形测试进程")
    with patch.object(TemplateManagerPage, "first_load_data"), patch.object(TemplateManagerPage, "async_refresh_table"):
        page = TemplateManagerPage()
        try:
            update_task_types([*task_types(), dict(code="task_demo", name="资料核验", enabled=True)])
            app.processEvents()
            values = dict(page.get_add_metadata()["business_type"].select_options)
            assert values["课程学习"] == "learning"
            assert values["资料核验"] == "task_demo"
            assert "完整流程" not in values and "进度查询" not in values
            assert page.query_widgets["business_type"].findData("task_demo") >= 0
        finally:
            page.close()


def test_permanent_delete_skips_old_and_new_references(model):
    templates, _, original, a, b = model
    disposable = templates.copy(original, "清理副本")
    later = templates.copy(original, "新增关联")
    templates.set_status([later], 1)
    templates.toggle_favorite(disposable)
    BatchService().create(original, 0, {})
    with templates.dao.get_db_connection(write=True) as conn:
        conn.execute("UPDATE tb_task_batch SET execute_status=2")
    ready, skipped = templates.deletion_plan(templates.list({})[0])
    assert len(skipped) == 1 and "关联批次" in skipped[0]
    BatchService().create(later, 0, {})
    deleted, skipped = templates.deletion_plan(ready, commit=True)
    assert [row["id"] for row in deleted] == [disposable]
    assert len(skipped) == 1 and "新增关联" in skipped[0]
    with templates.dao.get_db_connection() as conn:
        assert conn.execute("SELECT count(*) FROM tb_task_batch").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM tb_node").fetchone()[0] == 2
        assert not conn.execute("SELECT 1 FROM tb_user_preference WHERE key=?", (f"favorite:{disposable}",)).fetchone()
        assert not conn.execute("SELECT 1 FROM tb_task_tmpl WHERE id=?", (disposable,)).fetchone()


def test_unlink_preserves_all_batches_and_reports_multiple_blockers(model):
    templates, _, pk, *_ = model
    for status in (0, 2, 3):
        batch = BatchService().create(pk, 0, {})
        with templates.dao.get_db_connection(write=True) as conn:
            conn.execute("UPDATE tb_task_batch SET execute_status=? WHERE id=?", (status, batch))
    with templates.dao.get_db_connection(write=True) as conn:
        conn.execute("INSERT INTO tb_crm_template_origin VALUES (?, 'old', '1', 1)", (pk,))
        conn.execute("UPDATE tb_task_tmpl SET status=2 WHERE id=?", (pk,))
        before = [tuple(r) for r in conn.execute("SELECT * FROM tb_task_batch ORDER BY id")]
    rows, _ = templates.list({})
    ready, skipped = templates.deletion_plan(rows, commit=True)
    assert not ready and len(skipped) == 1
    assert all(s in skipped[0] for s in ("历史关联", "关联批次共 3 个", "待运行", "已结束", "已取消"))
    assert "下发管理" not in skipped[0]
    templates.unlink_legacy_origin(templates.legacy_origin(pk))
    rows, _ = templates.list({})
    assert rows[0]["crm_origin"] == "本地模板" and rows[0]["status"] == 0
    ready, skipped = templates.deletion_plan(rows, commit=True)
    assert not ready and "关联批次" in skipped[0] and "CRM" not in skipped[0]
    with templates.dao.get_db_connection() as conn:
        assert [tuple(r) for r in conn.execute("SELECT * FROM tb_task_batch ORDER BY id")] == before


def test_unlink_rechecks_registration_and_installation(model):
    templates, _, pk, *_ = model
    with templates.dao.get_db_connection(write=True) as conn:
        conn.execute("INSERT INTO tb_crm_template_origin VALUES (?, 'old', '1', 1)", (pk,))
    confirmed = templates.legacy_origin(pk)
    with templates.dao.get_db_connection(write=True) as conn:
        conn.execute("UPDATE tb_crm_template_origin SET revision='2' WHERE template_id=?", (pk,))
    with pytest.raises(BusinessException, match="已变更"):
        templates.unlink_legacy_origin(confirmed)
    confirmed = templates.legacy_origin(pk)
    with templates.dao.get_db_connection(write=True) as conn:
        conn.execute("INSERT INTO tb_crm_installations VALUES ('n','crm',1,?,'f','{}','{}','installed')", (pk,))
    with pytest.raises(BusinessException, match="下发管理"):
        templates.unlink_legacy_origin(confirmed)
    rows, _ = templates.list({})
    assert rows[0]["crm_origin"] == "CRM 正式版"
    ready, skipped = templates.deletion_plan(rows, commit=True)
    assert not ready and "下发管理" in skipped[0]


def test_unlinked_template_without_batches_can_be_deleted(model):
    templates, _, pk, *_ = model
    with templates.dao.get_db_connection(write=True) as conn:
        conn.execute("INSERT INTO tb_crm_template_origin VALUES (?, 'old', '1', 1)", (pk,))
    confirmed = templates.legacy_origin(pk)
    templates.unlink_legacy_origin(confirmed)
    with pytest.raises(BusinessException):
        templates.unlink_legacy_origin(confirmed)
    deleted, skipped = templates.deletion_plan(templates.list({})[0], commit=True)
    assert len(deleted) == 1 and not skipped


def test_node_project_filter(model):
    templates, _, template, a, b = model
    templates.copy(template, "共享节点副本")
    db.node_dao.add_one(dict(code="unused", name="未引用", type="monitor", component_path="mock"))
    db.node_dao.update_by_id(b, dict(component_path="components/course.py"))
    rows, count = db.node_dao.get_page_data(project="项目", page_size=1)
    assert len(rows) == 1 and count == 2
    rows, count = db.node_dao.get_page_data(project="项目", name="course.py")
    assert count == 1 and rows[0]["id"] == b
    assert db.node_dao.get_page_data(project="其他") == ([], 0)
    assert db.node_dao.get_total_count() == 3


def test_archive_project_preserves_shared_nodes(model):
    service, _, template, first, second = model
    project = db.task_tmpl_dao.get_by_id(template)["project_id"]
    db.project_dao.update_by_id(project, dict(archived=1,code="demo",description="课程",remark="示例"))
    assert db.project_dao.get_page_data(1,10,"demo")[1] == 1
    with pytest.raises(BusinessException):
        db.project_dao.add_one(dict(name="重复项目",code="DEMO"))
    with pytest.raises(BusinessException):
        service.copy(template)
    with pytest.raises(BusinessException):
        service.create_draft(dict(name="新模板",domain="mock",business_type="learning",project_id=project))
    assert BatchService().create(template,0,{})
    assert db.node_dao.get_total_count(project="项目") == 2
    db.project_dao.update_by_id(project,dict(archived=0))
    assert service.copy(template)


def test_local_node_revision_preserves_original_flows(model):
    from src.frame.services.workflow_service import WorkflowService
    service, _, template, first, second = model
    new = db.node_dao.save_revision(second,dict(name="新版",node_params={"poll_interval":12}))
    assert new != second
    assert db.node_dao.get_by_id(second)["node_params"] == {}
    assert [n["node_id"] for n in db.node_dao.get_by_task_tmpl_id(template)] == [first, second]
    assert [n["revision"] for n in db.node_dao.history(new)] == [2,1]
    assert db.node_dao.history(new)[1]["templates"] == 1
    assert db.node_dao.get_page_data(code="b")[0][0]["id"] == new
    assert db.node_dao.get_page_data(code="b",project="项目")[0][0]["id"] == second
    session = WorkflowService().load(template)
    assert session.catalog[second]["historical"] and not session.catalog[new]["historical"]
    with pytest.raises(BusinessException):
        db.node_dao.save_revision(second,dict(name="并发修改"))
    with pytest.raises(BusinessException):
        db.node_dao.delete_by_ids([new])


def test_project_table_commits_filters_and_keeps_stable_cross_page_selection(model, template_application):
    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest
    from src.ui.config_center.ui_project import ProjectPage

    ids = [db.project_dao.add_one({"name": f"管理样例{i:02d}"}) for i in range(12)]
    app = template_application
    page = ProjectPage()

    def finish_refresh():
        for worker in list(page.async_task_scheduler.workers.values()):
            assert worker.wait(5000)
        app.processEvents()

    try:
        page.resize(760, 480)
        page.show()
        finish_refresh()
        query = page.query_widgets["name"]
        query.setText("管理样例")
        QTest.keyClick(query, Qt.Key_Return)
        finish_refresh()

        header = page.table.horizontalHeader()
        name_column = next(i for i, column in enumerate(page._table_headers) if column.field_name == "name")
        header.sectionClicked.emit(name_column)
        finish_refresh()
        assert [row["id"] for row in page.get_all_rows()] == ids[:10]
        page.table.select_page.click()
        assert set(page.get_selected_ids()) == set(ids[:10])

        query.setText("管理样例01")
        page.pager.next.click()
        finish_refresh()
        assert [row["id"] for row in page.get_all_rows()] == ids[10:]
        page.table.item(0, 0).setCheckState(Qt.Checked)
        assert page.table.select_page.checkState() == Qt.PartiallyChecked
        assert set(page.get_selected_ids()) == set(ids[:11])
        assert page.lbl_selected.text() == "已选 11 条"

        with patch.object(page.async_task_scheduler, "submit_task") as submit:
            page.btn_query.click()
            old = submit.call_args
            query.setText("管理样例02")
            page.btn_query.click()
            newest = submit.call_args
            newest.kwargs["finished_callback"](False, "测试超时", None)
            assert page.page_num == 2 and page.table.isEnabled()
            assert set(page.get_selected_ids()) == set(ids[:11])
            assert "测试超时" in page.pager.status.text()

            page.pager.retry.click()
            retry = submit.call_args
            for request in (retry, old):
                load, *arguments = request.args
                request.kwargs["finished_callback"](True, "", load(*arguments))

        assert page.page_num == 1 and not page.get_selected_ids()
        assert page.get_all_rows()[0]["id"] == ids[2]

        page.table.setCurrentCell(0, 0)
        page.table.setFocus()
        QTest.keyClick(page.table, Qt.Key_Space)
        assert page.get_selected_ids() == [ids[2]]
        db.project_dao.delete_by_ids([ids[2]])
        page.async_refresh_table()
        finish_refresh()
        assert page.get_all_rows() == []
        assert page.get_selected_ids() == []
    finally:
        page.close()


def test_local_template_copy_view_remains_applied_while_paging(model, template_application):
    from src.ui.config_center.ui_template_manager import TemplateManagerPage

    templates, _, original, _, _ = model
    copies = [templates.copy(original, f"分页副本{i:02d}") for i in range(11)]
    page = TemplateManagerPage()

    def finish_refresh():
        for worker in list(page.async_task_scheduler.workers.values()):
            assert worker.wait(5000)
        template_application.processEvents()

    try:
        finish_refresh()
        page.show_copies(copies)
        finish_refresh()
        assert page.management_total == 11
        page.pager.next.click()
        finish_refresh()
        assert page.page_num == 2
        assert [row["id"] for row in page.get_all_rows()] == copies[:1]
        assert page.applied_condition["copy_ids"] == tuple(copies)
        page.show_all.click()
        finish_refresh()
        assert page.page_num == 1
        assert page.management_total == 12
    finally:
        page.close()
