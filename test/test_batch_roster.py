"""3.0 本地名单使用临时工作簿及模拟执行器。"""
import json
from unittest.mock import Mock, patch

from openpyxl import Workbook, load_workbook
import pytest

from test.test_batch_snapshot import setup, quick_app, read_snapshot
from src.frame.common.exceptions import BusinessException
from src.frame.common.user_manager import UserInfoLocation, UserManager
from src.frame.dao.db_manager import db
from src.frame.services import batch_roster as roster, user_import_service as imports
from src.frame.task_manager import TaskManager


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "sample.xlsx"
    book = Workbook()
    book.active.append(["账号", "密码"])
    for i in range(2, 102):
        book.active.append([f"mock-{i}", f"sample-{i}"])
    book.save(path)
    book.close()
    return imports.detect_columns(path, "Sheet")


def selection(source, first, last):
    return dict(source, username_start_cell=f"A{first}", username_end_cell=f"A{last}",
                password_start_cell=f"B{first}", password_end_cell=f"B{last}")


def preview(t, source, *args, **kwargs):
    with db.get_db_connection() as conn:
        return roster.preview(conn, t, source, *args, **kwargs)


def group(bid):
    with db.get_db_connection() as conn:
        return roster.get_group(conn, bid)


def start(ids, **kwargs):
    def executor(configs, logger):
        fake = Mock()
        fake.batch_nos = [c["batch_no"] for c in configs]
        fake.releases = {n: Mock(is_released=False) for n in fake.batch_nos}
        return fake

    with patch("src.frame.task_batch_executor.TaskBatchExecutor", side_effect=executor) as factory:
        TaskManager(Mock()).start_ids(ids, **kwargs)
    return factory.call_args.args[0]


def test_group_and_edit(setup, source):
    service, t, *_ = setup
    plan = preview(t, source, 20)
    assert "A2:A21" in list(plan.descriptions())[0]
    assert "B82:B101" in list(plan.descriptions())[-1]
    ids = service.save_excel(plan)
    old = group(ids[0])
    assert len(ids) == 5 and [b["total_user"] for b in old] == [20]*5
    assert all(read_snapshot(i)["user_range_signature"] for i in ids)
    edited = preview(t, selection(source, 2, 11), 4, exclude=ids)
    assert not edited.pending
    assert service.save_excel(edited, original=old) == ids[:3]
    new = group(ids[0])
    assert [b["total_user"] for b in new] == [4, 4, 2]
    for before, after in zip(old, new):
        for key in ("batch_no", "create_time", "group_no", "ordinal"):
            assert before[key] == after[key]
    with pytest.raises(BusinessException):
        service.save_excel(edited, original=old)
    with pytest.raises(BusinessException):
        db.task_batch_dao.delete_by_ids([ids[0]])


def test_sparse_read_write_missing_and_atomic_save(setup, source):
    service, t, *_ = setup
    book = load_workbook(source["workbook_addr"])
    for i in (4, 8):
        book.active[f"A{i}"] = " "
        book.active[f"B{i}"] = None
    book.active["B7"] = None
    book.active["A10"] = None
    book.save(source["workbook_addr"])
    info = selection(source, 2, 11)
    plan = preview(t, info, 3)
    assert plan.blanks == [4, 8] and plan.missing == {7:"缺少密码", 10:"缺少账号"}
    with pytest.raises(BusinessException):
        service.save_excel(plan)
    plan = preview(t, info, 3, (True, False, False))
    assert "A2:A3、A5" in list(plan.descriptions())[0]
    with patch("src.frame.services.snapshot_service.save", side_effect=[None, RuntimeError()]):
        with pytest.raises(RuntimeError):
            service.save_excel(plan)
    assert not db.task_batch_dao.get_all()
    ids = service.save_excel(plan)
    assert len(ids) == 2
    cfg = start(ids)[0]
    manager = UserManager(UserInfoLocation(**cfg["batch_info"]["user_info"]))
    assert [u for u, _ in manager.get_users()] == ["mock-2", "mock-3", "mock-5"]
    assert manager.update_record_by_username("mock-5", {2:"ok"})
    assert not manager.update_record_by_username("mock-5", {1:"wrong"})
    sheet = load_workbook(source["workbook_addr"]).active
    assert sheet["C5"].value == "ok" and sheet["C4"].value is None
    assert sheet["B5"].value == "sample-5"
    assert manager._locate_username_cell("mock-6", sheet) is None


def test_busy_empty_and_partial(setup, source):
    service, t, *_ = setup
    first = service.save_excel(preview(t, selection(source, 2, 6)))
    same = service.save_excel(preview(t, selection(source, 2, 6)))
    partial = preview(t, selection(source, 2, 11), 4)
    assert len(partial.pending) == 5 and not partial.errors
    ids = service.save_excel(partial)
    start(first)
    assert len(preview(t, source).busy) == 5
    with pytest.raises(BusinessException, match="全部重复"):
        start(same)
    assert group(same[0])[0]["execute_status"] == 0
    with pytest.raises(roster.StartConflict) as conflict:
        start(ids)
    assert all(b["execute_status"] == 0 for b in group(ids[0]))
    configs = start(ids, confirmed=conflict.value.conflicts)
    assert [c["batch_info"]["user_info"]["selected_rows"] for c in configs] == [[7, 8, 9], [10, 11]]
    assert [(b["execute_status"], b["total_user"]) for b in group(ids[0])] == [(2,0),(1,3),(1,2)]


def test_retry_subset_and_history(setup, source):
    service, t, *_ = setup
    ids = service.save_excel(preview(t, source, 20))
    b = start(ids[:1])[0]["batch_info"]
    for i in range(2, 22):
        roster.finish_row(db, b, i, i not in (6, 17))
    db.task_batch_dao.update_status(b["batch_no"], 2)
    before = group(ids[0])
    book = load_workbook(source["workbook_addr"])
    book.active["B6"] = "changed"
    book.save(source["workbook_addr"])
    with pytest.raises(BusinessException):
        start(ids[:1], retry_rows=[3])
    with patch("src.frame.task_batch_executor.TaskBatchExecutor", side_effect=RuntimeError):
        with pytest.raises(RuntimeError):
            TaskManager(Mock()).start_ids(ids[:1], retry_rows=[6])
    assert group(ids[0]) == before
    run = start(ids[:1], retry_rows=[6])[0]["batch_info"]
    assert UserManager(UserInfoLocation(**run["user_info"])).get_users() == [("mock-6", "changed")]
    with pytest.raises(BusinessException):
        start(ids[:1], retry_rows=[6])
    roster.finish_row(db, run, 6, True)
    db.task_batch_dao.update_status(b["batch_no"], 2)
    after = group(ids[0])
    assert after[1:] == before[1:]
    assert after[0]["total_user"] == 20 and after[0]["success_user"] == 19 and after[0]["fail_user"] == 1
    with db.get_db_connection() as conn:
        assert roster.latest(conn, ids[0])[17] == 0
        assert conn.execute("SELECT count(*) FROM tb_local_attempt").fetchone()[0] == 21
    book.active["A17"] = "changed"
    book.save(source["workbook_addr"])
    with pytest.raises(imports.UserDataChanged):
        start(ids[:1], retry_rows=[17])


def test_excel_form(setup, source):
    from PyQt5.QtTest import QTest
    from src.ui.config_center import ui_quick_create as ui
    app = quick_app()
    with patch.object(ui, "ActivationManager"):
        page = ui.QuickCreatePage()
        def wait(condition):
            for _ in range(400):
                if condition():
                    return
                QTest.qWait(10)
            assert condition()
        try:
            page._select_file(source["workbook_addr"])
            wait(lambda: page.review)
            assert not page.queue.isEnabled()
            page.cells["start"].setText("2")
            page.cells["end"].setText("101")
            page.split.setChecked(True)
            wait(lambda: page.review)
            assert "第 5 批" in page.batch_preview.toPlainText()
            page.queue.click()
            wait(lambda: page.last_batch_id)
            saved = group(page.last_batch_id)
            assert len(saved) == 5
            page.continue_button.click()
            assert not page.path.text() and not page.split.isChecked()
            page.load_group(saved, False)
            wait(lambda: page.review and page.review.plan)
            assert not page.review.errors and not page.review.plan.pending
            assert page.cells["end"].text() == "101"
            page._select_file(source["workbook_addr"])
            wait(lambda: page.review)
            assert not page.cells["start"].text() and not page.queue.isEnabled()
        finally:
            page.close()
            app.processEvents()


def test_sparse_local_browser(tmp_path, monkeypatch, source):
    """只加载临时离线课程页，走真实调度、执行反馈及原表回写。"""
    import os
    from pathlib import Path
    import time
    from src.frame.dao import base_db
    from src.frame.services.batch_service import BatchService
    from src.frame.services.execution_service import task_manager
    from src.utils.sys_path_utils import SysPathUtils
    from test.test_crm_remote_execution import prepare_query_template

    root = Path(SysPathUtils.get_root_dir())
    browser = Path(os.environ.get("MONSTER_SMOKE_BROWSER") or root / "Chrome/Application/chrome.exe")
    if not browser.is_file():
        pytest.skip("需要本机 Chromium 浏览器")
    app = quick_app()
    monkeypatch.setattr(SysPathUtils, "get_root_dir", classmethod(lambda cls: str(tmp_path)))
    monkeypatch.setattr(SysPathUtils, "get_config_file_dir", classmethod(lambda cls: str(root / "conf")))
    monkeypatch.setattr(base_db, "DB_FILE_PATH", str(tmp_path / "browser.db"))
    binding = prepare_query_template(tmp_path, root, browser)
    book = load_workbook(source["workbook_addr"])
    book.active["A3"] = book.active["B3"] = None
    book.save(source["workbook_addr"])
    ids = BatchService().save_excel(preview(binding["template_id"], selection(source, 2, 4)))
    manager = task_manager()
    manager.start_ids(ids)
    deadline = time.monotonic() + 40
    while manager._executors_snapshot() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.03)
    assert not manager._executors_snapshot()
    with db.get_db_connection() as conn:
        assert roster.latest(conn, ids[0]) == {2:1, 4:1}
        assert conn.execute("""SELECT COUNT(*) FROM tb_local_attempt a
            JOIN tb_latest_feedback f ON f.task_id=a.task_id WHERE f.execution='执行成功'""").fetchone()[0] == 2
    sheet = load_workbook(source["workbook_addr"]).active
    assert all("合格" in sheet[f"E{i}"].value for i in (2, 4))
    assert sheet["E3"].value is None and sheet["E5"].value is None

def test_pending_choice_and_preflight_rollback(setup, source):
    service, t, *_ = setup
    single = service.save_excel(preview(t, selection(source, 2, 4)))
    second = preview(t, selection(source, 2, 6), 0, (False, False, True))
    assert [p[0] for p in second.members] == [5, 6]
    ids = service.save_excel(preview(t, selection(source, 2, 6), 2))
    start(single)
    with pytest.raises(BusinessException):
        service.save_excel(second)
    before = group(ids[0])
    with pytest.raises(roster.StartConflict) as exc:
        start(ids)
    with patch("src.frame.task_batch_executor.TaskBatchExecutor", side_effect=RuntimeError):
        with pytest.raises(RuntimeError):
            TaskManager(Mock()).start_ids(ids, confirmed=exc.value.conflicts)
    assert group(ids[0]) == before
    with db.get_db_connection() as conn:
        assert not conn.execute("SELECT 1 FROM tb_local_attempt WHERE batch_id=?", (ids[-1],)).fetchone()


def test_confirmation_reset_and_copy(setup, source):
    from PyQt5.QtTest import QTest
    from src.ui.config_center import ui_quick_create as ui
    service, t, *_ = setup
    app = quick_app()
    book = load_workbook(source["workbook_addr"])
    book.active["B4"] = None
    book.save(source["workbook_addr"])
    with patch.object(ui, "ActivationManager"):
        page = ui.QuickCreatePage()
        def ready():
            for _ in range(300):
                if page.review:
                    return
                QTest.qWait(10)
            assert page.review
        try:
            page._select_file(source["workbook_addr"])
            ready()
            page.cells["start"].setText("2")
            page.cells["end"].setText("6")
            ready()
            assert not page.queue.isEnabled() and "缺少密码" in page.batch_preview.toPlainText()
            page.choices[0].click()
            ready()
            assert page.queue.isEnabled()
            page.split.setChecked(True)
            page.size_per_batch.setValue(2)
            ready()
            assert page.choices[0].isChecked() and page.queue.isEnabled()
            page.cells["end"].setText("5")
            ready()
            assert not page.choices[0].isChecked() and not page.queue.isEnabled()
            ids = service.save_excel(preview(t, selection(source, 2, 3)))
            b = start(ids)[0]["batch_info"]
            for i in [2, 3]:
                roster.finish_row(db, b, i, True)
            db.task_batch_dao.update_status(b["batch_no"], 2)
            original = group(ids[0])
            page._continue_creation()
            book.active["A2"] = "updated"
            book.active.append(["extra", "test"])
            book.save(source["workbook_addr"])
            page.load_group(original, True)
            ready()
            assert page.cells["end"].text() == "3"
            assert not page.run.isEnabled() and "updated" not in page.batch_preview.toPlainText()
            page.choices[3].click()
            ready()
            assert page.run.isEnabled() and page.review.count == 2
            assert service.save_excel(page.review.plan) != ids
            assert group(ids[0]) == original
        finally:
            page.close()
            app.processEvents()


def test_upgrade_preserves_v14_batches(tmp_path, monkeypatch):
    from src.frame.dao import base_db, migrations
    monkeypatch.setattr(base_db, "DB_FILE_PATH", str(tmp_path / "previous.db"))
    with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:14]):
        db.init_database()
        pid = db.project_dao.add_one({"name":"测试项目","remark":""})
        tid = db.task_tmpl_dao.add_one(dict(project_id=pid,domain="mock",name="测试模板",
                                            business_type="learning", login_interval=5))
        with db.get_db_connection(write=True) as conn:
            conn.execute("""INSERT INTO tb_task_batch(task_tmpl_id,task_tmpl_name,business_type,project_id,
                project_name,user_info,user_mode,batch_no,execute_status,total_user,success_user)
                VALUES (?,'测试模板','learning',?,'测试项目','{}',0,'old',2,4,4)""", (tid,pid))
    db.init_database()
    with db.get_db_connection() as conn:
        assert conn.execute("SELECT MAX(version) FROM tb_schema_version").fetchone()[0] >= 15
        assert not conn.execute("SELECT 1 FROM tb_local_roster").fetchone()
        assert conn.execute("SELECT success_user FROM tb_task_batch WHERE batch_no='old'").fetchone()[0] == 4
    assert list((tmp_path / "backups").glob("*-v14-*.db"))

def test_group_list_and_retry_dialog(setup, source):
    from src.ui.running_center.ui_task_batch import UITaskBatch
    from src.ui.running_center.ui_roster import RosterDialog
    service, t, *_ = setup
    app = quick_app()
    ids = service.save_excel(preview(t, source, 20))
    with patch.object(UITaskBatch, "first_load_data"):
        table = UITaskBatch(run_mode=1)
    try:
        records, total = table.get_records({"batch_no":"sample.xlsx"}, 1, 1)
        assert total == 1 and [r["id"] for r in records] == ids
        table.render_table(True, "", (records, total))
        located, _ = table.get_records({"batch_id":ids[2]}, 1, 1)
        assert [r["id"] for r in located] == ids
        assert "2～101" in records[0]["range_tip"] and "2～21" in records[0]["range_label"]
        assert not table.table.isRowHidden(1)
        table.select_all_current_page()
        table._toggle_group(records[0]["group_no"], True)
        assert table.table.isRowHidden(1) and table.get_selected_ids() == [ids[0]]
        table._restore_expansion()
        assert not table.table.isRowHidden(1)
        batch = start(ids[:1])[0]["batch_info"]
        roster.finish_row(db, batch, 6, False)
        roster.finish_row(db, batch, 17, False)
        db.task_batch_dao.update_status(batch["batch_no"], 2)
        failed, total = table.get_records({"failed":True}, 1, 10)
        assert len(failed) == total == 1
        table.render_table(True, "", (failed, total))
        dialog = RosterDialog(failed[0], table)
        assert sorted(dialog.failures) == [6, 17] and dialog.table.rowCount() == 20
        assert dialog.table.item(4, 1).text() == "6"
        dialog.close()
    finally:
        table.close()
        app.processEvents()


def test_executor_sparse_round_and_recheck(setup, source):
    import asyncio
    from contextlib import AsyncExitStack
    from unittest.mock import AsyncMock
    from src.frame.task_batch_executor import TaskBatchExecutor

    service, t, *_ = setup
    book = load_workbook(source["workbook_addr"])
    book.active["A3"] = book.active["B3"] = None
    book.save(source["workbook_addr"])
    ids = service.save_excel(preview(t, selection(source, 2, 5)))
    config = start(ids)[0]
    config["task_tmpl"]["is_quit_browser_when_finished"] = True
    executor = TaskBatchExecutor([config], Mock())
    visited = []

    async def fake(manager, user, *_):
        visited.append(user[0])
        return user[0], user[0] == "mock-4"

    async def execute():
        async with AsyncExitStack() as stack:
            await asyncio.wait_for(executor._run_batch(config, asyncio.Semaphore(1), stack), 5)

    with patch("src.frame.task_batch_executor.WebDriverManager", return_value=AsyncMock()), \
            patch.object(executor, "get_login_interval", return_value=0), \
            patch.object(executor, "execute_single_user_task", side_effect=fake):
        asyncio.run(execute())
    assert sorted(visited) == ["mock-2", "mock-4", "mock-5"]
    result = group(ids[0])[0]
    assert (result["success_user"], result["fail_user"]) == (1, 2)
    db.task_batch_dao.update_status(result["batch_no"], 2)
    result = group(ids[0])[0]
    retry = start(ids, retry_rows=[2, 5])[0]
    manager = UserManager(UserInfoLocation(**retry["batch_info"]["user_info"]))
    assert len(manager.get_users()) == 2
    book.active["A2"], book.active["A5"] = book.active["A5"].value, book.active["A2"].value
    book.save(source["workbook_addr"])
    assert not manager.update_record_by_username("mock-2", {2:"wrong"})
    assert load_workbook(source["workbook_addr"]).active["C5"].value is None
    executor = TaskBatchExecutor([retry], Mock())
    with patch("src.frame.task_batch_executor.WebDriverManager", return_value=AsyncMock(user_driver_map={})):
        asyncio.run(asyncio.wait_for(executor._supervise_batch(retry, asyncio.Semaphore(1)), 5))
    assert group(ids[0])[0] == result


def test_invalid_range_capacity_and_stale_preview(setup, source):
    service, t, *_ = setup
    with patch.object(roster.resource_pool, "capacity", 19):
        assert preview(t, source, 20).errors
        assert not preview(t, source, 19).errors
    plan = preview(t, selection(source, 2, 6))
    book = load_workbook(source["workbook_addr"])
    book.active["A2"] = "new"
    book.save(source["workbook_addr"])
    with pytest.raises(BusinessException):
        service.save_excel(plan)
    for rows in ([], [True], [2, 2], [3, 2], [1], [7]):
        with pytest.raises(BusinessException):
            imports.review_excel(dict(plan.source, selected_rows=rows))
    assert not db.task_batch_dao.get_all()


def test_archived_template_manual_selection(setup):
    from src.ui.config_center import ui_quick_create as ui
    _, t, *_ = setup
    app = quick_app()
    with db.get_db_connection(write=True) as conn:
        conn.execute("UPDATE tb_project SET archived=1")
    with patch.object(ui, "ActivationManager"):
        page = ui.QuickCreatePage()
        try:
            assert page.templates.count() == 0
            page.show_archived.setChecked(True)
            assert page.templates.count() == 1 and page.template_id is None
            page.templates.setCurrentIndex(0)
            assert page.template_id == t and "已归档" in page.templates.currentText()
        finally:
            page.close()
            app.processEvents()


def test_copy_password_only_and_append(setup, source):
    from src.ui.config_center.ui_quick_create import QuickCreatePage
    service, template, *_ = setup
    path = source["workbook_addr"]
    ids = service.save_excel(preview(template, selection(source, 2, 11)))
    original = group(ids[0])[0]
    saved = json.loads(original["plan"])
    assert "sample-2" not in original["plan"]
    members = {m[0]: m for m in json.loads(original["members"])}

    def scan(confirmed=False):
        return QuickCreatePage._read_users(1, path, "Sheet",
            dict(start="2", end="11", username="A", password="B"), template_id=template,
            copy_members=members, previous=saved, choices=(False, False, False, confirmed))

    book = load_workbook(path)
    for i in range(5):
        book.active.append([f"extra-{i}", "temporary"])
    book.save(path)
    review = scan()
    assert not review.errors and not review.changes and "新增 5 行" in review.notices[0]
    book.active["B5"] = "changed-input"
    book.save(path)
    review = scan()
    assert review.changes == ("第 5 行 · 密码已变化",) and review.errors
    accepted = scan(True)
    assert not accepted.errors and "changed-input" not in repr(accepted)
    book.active["B5"] = "changed-again"
    book.save(path)
    book.close()
    with pytest.raises(BusinessException):
        service.save_excel(accepted.plan)


def test_acceptance_original_rows_and_competing_dispatch(setup, source):
    service, t, *_ = setup
    original = preview(t, selection(source,2,11),4)
    assert [len(c) for c in original.chunks] == [4,4,2]
    book = load_workbook(source["workbook_addr"])
    for i in range(102,105):
        book.active.append([f"mock-{i}", f"sample-{i}"])
    book.save(source["workbook_addr"])
    book.close()
    for first, last, expected in ((17,26,10),(58,64,7),(62,66,5),(64,64,1),(2,32,31)):
        plan = preview(t, selection(source,first,last))
        assert len(plan.members)==expected and len(plan.chunks)==1
    plan = preview(t, selection(source,2,104),20)
    assert [len(c) for c in plan.chunks] == [20]*5+[3]
    ids = service.save_excel(preview(t, selection(source,2,101),20))
    competing = service.save_excel(preview(t, selection(source,6,8)))
    start(competing)
    before = group(ids[0])
    with pytest.raises(roster.StartConflict) as conflict:
        start(ids)
    assert before == group(ids[0])
    configs = start(ids, confirmed=conflict.value.conflicts)
    chunks = [cfg["batch_info"]["user_info"]["selected_rows"] for cfg in configs]
    assert [len(c) for c in chunks] == [17,20,20,20,20]
    assert sum(chunks,[]) == [i for i in range(2,102) if not 6 <= i <= 8]
    assert len(json.loads(group(ids[0])[0]["skipped"])) == 3


def test_repaired_rows_require_separate_creation(setup, source):
    service, t, *_ = setup
    book = load_workbook(source["workbook_addr"])
    for row in (4,8):
        book.active[f"A{row}"] = " "
        book.active[f"B{row}"] = None
    for row in (6,14):
        book.active[f"B{row}"] = None
    book.save(source["workbook_addr"])
    selected = selection(source,2,16)
    assert preview(t, selected, 5).errors
    plan = preview(t, selected, 5, (True,False,False))
    assert [len(c) for c in plan.chunks] == [5,5,1]
    ids = service.save_excel(plan)
    original = group(ids[0])
    for row in (6,14):
        book.active[f"B{row}"] = "test-data"
    book.save(source["workbook_addr"])
    book.close()
    for row in (6,14):
        service.save_excel(preview(t, selection(source,row,row)))
    assert group(ids[0]) == original
    assert set(json.loads(original[0]["plan"])["missing"]) == {"6","14"}


def test_thirty_no_header_and_sparse_first_ten(setup, tmp_path):
    service, t, *_ = setup
    path = tmp_path / "no-header.xlsx"
    book = Workbook()
    for n in range(1, 31):
        book.active.append([f"mock-{n}", f"sample-{n}"])
    book.save(path)
    source = imports.detect_columns(path, "Sheet")
    assert source["username_start_cell"] == "A1"
    first = selection(source, 1, 10)
    assert [len(c) for c in preview(t, first, 4).chunks] == [4, 4, 2]
    for n in (4, 8):
        book.active[f"A{n}"] = book.active[f"B{n}"] = None
    book.save(path)
    book.close()
    assert [len(c) for c in preview(t, first).chunks] == [8]
    plan = preview(t, first, 5)
    assert [len(c) for c in plan.chunks] == [5, 3]
    configs = start(service.save_excel(plan))
    pairs = []
    for config in configs:
        location = UserInfoLocation(**config["batch_info"]["user_info"])
        pairs.extend((login, password) for login, password in UserManager(location).get_users())
    assert pairs == [(f"mock-{n}", f"sample-{n}") for n in (1, 2, 3, 5, 6, 7, 9, 10)]


def test_copy_expanding_range_and_removing_a_row(setup, tmp_path):
    from src.ui.config_center.ui_quick_create import QuickCreatePage
    service, t, *_ = setup
    path = tmp_path / "enrollment.xlsx"
    book = Workbook()
    book.active.append(["账号", "密码"])
    for n in range(2, 62):
        book.active.append([f"mock-{n}", f"sample-{n}"])
    book.save(path)
    source = imports.detect_columns(path, "Sheet")
    ids = service.save_excel(preview(t, source, 20))
    saved = group(ids[0])
    members = {m[0]: m for item in saved for m in json.loads(item["members"])}

    def check(last, confirm=False):
        return QuickCreatePage._read_users(1, path, "Sheet",
            dict(start="2", end=str(last), username="A", password="B"), template_id=t,
            size=20, copy_members=members, previous=json.loads(saved[0]["plan"]),
            choices=(False, False, False, confirm))

    for n in range(62, 67):
        book.active.append([f"mock-{n}", f"sample-{n}"])
    book.save(path)
    assert not check(61).errors
    changed = check(63)
    assert changed.errors and len(changed.changes) == 2
    assert not check(61).changes
    book.active["A18"] = book.active["B18"] = None
    book.save(path)
    book.close()
    assert check(61).errors and check(62).errors
    for end, sizes in ((61, [20,20,19]), (62, [20,20,20])):
        review = check(end, True)
        assert not review.errors and [len(c) for c in review.plan.chunks] == sizes
    assert group(ids[0]) == saved
