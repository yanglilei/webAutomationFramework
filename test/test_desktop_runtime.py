"""Desktop behavior on temporary data, without external services or real startup registration."""
from datetime import datetime, timedelta, timezone
import logging
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from PyQt5.QtWidgets import QApplication, QPushButton

from src.frame.common.exceptions import BusinessException
from src.frame.common.qt_log_redirector import qt_logger
from src.frame.dao import base_db, migrations
from src.frame.dao.db_manager import db
from src.frame.services import local_feedback
from src.frame.services.settings_service import SettingsService
from test.test_batch_roster import setup, source, selection, preview, start
from test.test_workspace import desktop, capture


def test_v17_upgrade(tmp_path, monkeypatch):
    monkeypatch.setattr(base_db, "DB_FILE_PATH", str(tmp_path / "previous.db"))
    with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:17]):
        db.init_database()
        with db.get_db_connection(write=True) as conn:
            conn.execute("INSERT INTO tb_user_preference(key,value) VALUES ('keep','ok')")
            conn.execute("SELECT 1 FROM tb_delivery_history")
            assert "monitor_started_at" not in {r[1] for r in conn.execute("PRAGMA table_info(tb_latest_feedback)")}
    db.init_database()
    db.init_database()
    with db.get_db_connection() as conn:
        assert conn.execute("SELECT value FROM tb_user_preference WHERE key='keep'").fetchone()[0] == "ok"
        conn.execute("SELECT monitor_started_at FROM tb_latest_feedback")
    assert list((tmp_path / "backups").glob("*-v17-*.db"))


def test_window_and_logs(desktop):
    w = desktop
    w.nav_widget.buttons["settings"].click()
    from PyQt5.QtWidgets import QCheckBox
    tray = next(c for c in w.findChildren(QCheckBox) if c.text()=="关闭窗口时收至托盘")
    tray.click()
    assert any(b.isEnabled() and b.text()=="预览并保存" for b in w.findChildren(QPushButton))
    with patch("src.frame.services.window_startup.set_startup_enabled", return_value=False):
        with pytest.raises(BusinessException):
            SettingsService().save_editor({}, {}, {}, {}, window=(True, False))
        assert SettingsService().window_preferences()=={"startup":False, "minimize_to_tray":True}
    w.nav_widget.buttons["logs"].click()
    log = w.log_page.log_page
    log.clear_records()
    def emit(message):
        qt_logger.capture_record(logging.LogRecord("test", logging.WARNING, "monitor.py", 12, message, (), None))
    emit("学习监控 · 等待反馈")
    emit("password=hidden secret")
    log._poll()
    assert log.table.rowCount()==2 and "hidden" not in log.table.item(1,3).text()
    log.toggle_detail(0, 4)
    emit("完成")
    log._poll()
    assert log._paused and log.table.rowCount()==2 and log.expanded.row==0
    assert "新增 1 条" in log.pause.text()
    capture(w, "logs")
    log.toggle_pause()
    assert log.table.rowCount()==3 and log.expanded.row==-1
    with patch.object(qt_logger, "history", None):
        log.locate("", dated=True)
        assert log.table.rowCount() == 3
        log.start_day.setDate(log.end_day.date().addDays(1))
        log.locate("", dated=True)
        assert "不能晚于" in log.context.text()
        log.follow()
    log.clear_records()
    w.tray = Mock()
    assert not w.close() and not w.isVisible()
    w.request_exit()
    w.tray.hide.assert_called_once()
    w.tray = None


def test_account_expansion_and_timeout(desktop, setup, source):
    service, template, *_ = setup
    ids = service.save_excel(preview(template, selection(source, 2, 11)))
    info = start(ids)[0]["batch_info"]
    with db.get_db_connection(write=True) as conn:
        conn.execute("UPDATE tb_local_dispatch SET state='running' WHERE batch_id=?", (ids[0],))
    writer = local_feedback.FeedbackWriter(db, Mock())
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=36)).isoformat()
    for i in range(2, 9):
        task = SimpleNamespace(task_uuid=f"unit-{i}")
        writer.start(task, info, "样例", i)
        entry = task.feedback_record
        entry.update("in_progress", "等待平台反馈", "学习监控", old)
        if i <= 4:
            entry.enter_monitor(old)
        elif i == 5:
            entry.enter_monitor(now.isoformat())
    writer._write([vars(r) for r in writer.records.values()])
    assert len(local_feedback.timeout_records())==3
    _, rows = local_feedback.page(status="__timeout__", size=1, number=2)
    assert [r["task_id"] for r in rows]==["unit-3","unit-2"]
    desktop.nav_widget.buttons["local"].click()
    page = desktop.running_center_page.running_center_widget.tab_execute_task.full_automation_task_page
    batches = page.tbl_task_batch
    records, total = batches.get_records({"feedback_timeout":True}, 1, 10)
    assert total == 1
    batches.render_table(True, "", (records, total))
    QApplication.processEvents()
    batches._details(records[0])
    QApplication.processEvents()
    assert batches.detail_panel.table.item(0,3).text()=="反馈超时"
    assert batches.detail_panel.table.item(3,3).text()=="运行中"
    assert batches.expanded.row==0
    detail = batches.detail_panel
    detail.filter.setCurrentText("运行中")
    assert sum(not detail.table.isRowHidden(i) for i in range(10)) == 7
    detail.filter.setCurrentText("反馈超时")
    assert sum(not detail.table.isRowHidden(i) for i in range(10)) == 3
    detail.filter.setCurrentIndex(0)
    capture(desktop, "accounts")
    desktop.resize(1280, 840)
    QApplication.processEvents()
    batches._close_details()
    batches._details(records[0])
    capture(desktop, "accounts-wide")
    assert batches.table.horizontalScrollBar().maximum() == 0
    writer.records["unit-2"].update("in_progress", "已恢复", "学习监控", now.isoformat())
    writer._write([vars(writer.records["unit-2"])])
    batches.render_table(True, "", batches.get_records({},1,10))
    assert batches.detail_panel.table.item(0,3).text()=="运行中"
    assert len(local_feedback.timeout_records())==2
    batches._close_details()
    assert batches.table.rowHeight(0)==78
    desktop.nav_widget.buttons["home"].click()
    desktop.dashboard.show_batches(True, "", db.task_batch_dao.recent_summaries())
    assert "2～11" in desktop.dashboard.rows[0].full_detail
    desktop.dashboard.refresh_status()
    capture(desktop, "home-active")
    desktop.dashboard.feedback_alert_button.click()
    assert desktop.running_center_page.running_center_widget.feedback_page.status.currentData()=="__timeout__"
    with db.get_db_connection(write=True) as conn:
        conn.execute("UPDATE tb_local_dispatch SET state='review' WHERE batch_id=?", (ids[0],))
    assert not local_feedback.timeout_records()


@pytest.fixture
def isolated_log(monkeypatch):
    from collections import OrderedDict
    monkeypatch.setattr(qt_logger, "_history", [])
    monkeypatch.setattr(qt_logger, "_debug_windows", OrderedDict())
    monkeypatch.setattr(qt_logger, "total_records", 0)
    monkeypatch.setattr(qt_logger, "history", None)
    return qt_logger


def test_history_redaction_and_separate_attempts(tmp_path, isolated_log):
    from src.frame.services.diagnostic_history import History
    redirect = isolated_log
    archive = redirect.history = History(tmp_path)
    try:
        for task_id in ("first", "second"):
            token = redirect.task_context.set(task_id)
            try:
                redirect.capture_record(logging.LogRecord("demo", logging.ERROR, "a.py", 15,
                    '测试 "password": "hidden text", token=hidden', (), None))
            finally:
                redirect.task_context.reset(token)
    finally:
        archive.close()
    assert "hidden" not in archive.path.read_text(encoding="utf8")
    assert len(archive.read()) == 2
    stamp = archive.read()[0]["created"]
    assert not archive.read(end=stamp) and len(archive.read(start=stamp)) == 2
    assert [entry["task_id"] for entry in archive.read("second")] == ["second"]


def test_single_stop_rejects_stale_and_remote():
    from src.frame.task_manager import TaskManager
    from src.frame.common.constants import ControlCommand
    from threading import RLock
    manager = TaskManager(Mock())
    task = Mock(batch_no="local")
    scheduler = SimpleNamespace(tasks={"active":task}, _lock=RLock())
    manager.task_batch_executors = {1: SimpleNamespace(task_scheduler=scheduler)}
    assert not manager.stop_local_account("local", "old")
    assert not manager.stop_local_account("other", "active")
    assert not manager.stop_local_account("CRM-1", "active")
    task.request_control.assert_not_called()
    assert manager.stop_local_account("local", "active")
    assert task.request_control.call_args.args[0] == ControlCommand.TERMINATE


def test_replay_wait_cancel_and_isolation(setup, source, monkeypatch):
    import asyncio
    from src.frame.services import resource_pool, batch_roster
    from src.frame.services.account_replay import ReplayQueue
    service, template, *_ = setup
    ids = service.save_excel(preview(template, selection(source, 2, 4)))
    info = start(ids)[0]["batch_info"]
    writer = local_feedback.FeedbackWriter(db, Mock())
    task = SimpleNamespace(task_uuid="interrupted")
    writer.start(task, info, "样例", 2)
    task.feedback_record.finish("已停止")
    writer._write([vars(task.feedback_record)])
    batch_roster.finish_row(db, info, 2, False, task.task_uuid, stopped=True)
    with db.get_db_connection() as conn:
        assert batch_roster.latest(conn, info["id"])[2] == 2
        assert conn.execute("SELECT fail_user FROM tb_task_batch WHERE id=?", (info["id"],)).fetchone()[0] == 0
    batch_roster.finish_row(db, info, 3, True, "sibling")
    q = ReplayQueue()
    allowed = False
    monkeypatch.setattr(resource_pool, "reserve", lambda *args: object() if allowed else None)

    async def exercise():
        nonlocal allowed
        main_finished = asyncio.Event()
        executed = asyncio.Event()

        async def execute(row, account, ticket):
            assert row==2 and not main_finished.is_set()
            batch_roster.finish_row(db, info, row, True, "another")
            executed.set()

        main = asyncio.create_task(q.supervise(main_finished.wait(), database=db, batch=info,
            accounts={2:"sample"}, dispatch=SimpleNamespace(ready_at=0,last_login=0),
            prepare=lambda row, name: (row, name), execute=execute, logger=Mock()))
        assert q.change(2, task.task_uuid)
        await asyncio.sleep(.2)
        assert q.waiting() and not executed.is_set()
        assert q.change(2, task.task_uuid, True)
        assert not q.waiting()
        allowed = True
        assert q.change(2, task.task_uuid)
        assert not q.change(2, task.task_uuid)
        await asyncio.wait_for(executed.wait(), 2)
        main_finished.set()
        await asyncio.wait_for(main, 2)
        assert not q.change(2, task.task_uuid)
    asyncio.run(exercise())
    with db.get_db_connection() as conn:
        assert batch_roster.latest(conn, ids[0]) == {2:1,3:1}
        assert conn.execute("SELECT task_id FROM tb_local_account_history").fetchone()[0]=="interrupted"
        assert tuple(conn.execute("SELECT total_user,success_user,fail_user FROM tb_task_batch").fetchone())==(3,2,0)
    assert local_feedback.page()[1]==[]


def test_remote_diagnostics_exact_binding_and_safe_fields(tmp_path, isolated_log):
    from contextvars import Context
    from src.frame.services.diagnostic_history import History
    from src.frame.services.remote_diagnostics import collect, scope
    profile = dict(address="https://example.invalid", device_id=7, installation_id="test")
    query = dict(attempt_id=3, task_id=9)
    redirect = isolated_log
    archive = redirect.history = History(tmp_path)

    def log(batch, binding):
        redirect.set_batch(batch, "", binding)
        redirect.capture_record(logging.LogRecord("demo", logging.ERROR, "monitor.py", 15,
                                "TargetClosedError arbitrary private content", (), None))

    try:
        for i in range(43):
            Context().run(log, "CRM-3", scope(profile, query))
        Context().run(log, "CRM-3", "")
        Context().run(log, "local", scope(profile, query))
    finally:
        archive.close()
    rows = collect(archive, profile, query)
    assert len(rows) == 40
    assert all(row == dict(at=row["at"], level="ERROR", phase="监控", kind="浏览器关闭") for row in rows)
    for change in (dict(installation_id="other"), dict(device_id=8), dict(address="https://other.invalid")):
        assert not collect(archive, dict(profile, **change), query)
    assert not collect(archive, profile, dict(query, task_id=2))
    assert not collect(archive, profile, dict(query, attempt_id=4))


def test_debug_window_bounded_by_instance_and_time(isolated_log):
    from contextvars import Context
    from src.frame.common.qt_log_redirector import StructuredLogHandler
    redirect = isolated_log
    handler = StructuredLogHandler(redirect)
    assert handler.level == logging.DEBUG

    def record(task, level, message, at):
        redirect.set_batch("batch", 2)
        redirect.task_context.set(task)
        row = logging.LogRecord("test", level, "monitor.py", 20, message, (), None)
        row.created = at
        handler.handle(row)

    def scenario():
        record("other", logging.DEBUG, "unrelated", 10)
        for i in range(15):
            record("one", logging.DEBUG, f"step-{i:02d} password=hidden", 10)
        assert not redirect.records()
        record("one", logging.ERROR, "stop", 11)
        record("one", logging.DEBUG, "cleanup", 12)
        record("one", logging.DEBUG, "outside", 45)

    Context().run(scenario)
    failure, after = redirect.records()
    assert "step-03" in failure["detail"] and "step-14" in failure["detail"]
    assert all(word not in failure["detail"] for word in ("step-02", "hidden", "unrelated"))
    assert after["message"] == "cleanup"


def test_concurrent_debug_isolation(isolated_log):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    all_started = Barrier(100)

    def execute(i):
        isolated_log.set_batch("example", 1)
        isolated_log.task_context.set(f"test-{i}")
        def emit(level, message):
            isolated_log.capture_record(logging.LogRecord("demo", level, "monitor.py", 1, message, (), None))
        emit(logging.DEBUG, f"before-{i}")
        all_started.wait(timeout=15)
        if i == 61:
            emit(logging.ERROR, "failed")
        emit(logging.DEBUG, f"after-{i}")

    with ThreadPoolExecutor(max_workers=100) as pool:
        list(pool.map(execute, range(100)))
    failure, after = isolated_log.records()
    assert failure["detail"] == "异常前调试步骤\nmonitor:1  before-61\n\nfailed"
    assert after["message"] == "after-61"


def test_full_workspace(desktop, setup, source):
    service, template, *_ = setup
    ids = service.save_excel(preview(template, selection(source, 2, 91), 30))
    configs = start(ids)
    writer = local_feedback.FeedbackWriter(db, Mock())
    for idx, config in enumerate(configs[:2]):
        info = config["batch_info"]
        for n in range(30):
            row = 2 + idx*30 + n
            task = SimpleNamespace(task_uuid=f"demo-{row}")
            writer.start(task, info, "示例", row)
            item = task.feedback_record
            item.enter_monitor()
            item.update("in_progress", f"学习进度 {65+n}%", "学习监控", datetime.now(timezone.utc).isoformat())
        with db.get_db_connection(write=True) as conn:
            conn.execute("UPDATE tb_local_dispatch SET state='running' WHERE batch_id=?", (ids[idx],))
    writer._write([vars(r) for r in writer.records.values()])
    desktop.update_running_indicator(True)
    desktop.nav_widget.buttons["local"].click()
    page = desktop.running_center_page.running_center_widget.tab_execute_task.full_automation_task_page
    batches = page.tbl_task_batch
    rows, total = batches.get_records({},1,10)
    for row in rows:
        row.update(task_tmpl_name="春季教师继续教育 · 学习进度跟踪与课程核查",
                   project_name="市级教师专业能力提升研修项目")
    batches.render_table(True, "", (rows,total))
    QApplication.processEvents()
    capture(desktop, "multiple")
    assert batches.table.horizontalScrollBar().maximum() == 0
    batches._details(rows[0])
    QApplication.processEvents()
    assert batches.detail_panel.table.rowCount() == 30
    assert batches.detail_panel.table.horizontalScrollBar().maximum() == 0
    capture(desktop, "thirty")
    page = desktop.crm_connection_page
    page.bound = True
    page.status.setText("已连接 CRM · 教务工作站")
    page.hint.setText("正在接收新任务，学习进度自动回传。")
    page.pause_button.setText("暂停接新单")
    page.pause_button.setEnabled(True)
    page.remote_summary = [("教师研修 · 课程进度", "CRM #210", "执行中", "学习监控 · 65%"),
                           ("继续教育 · 学时核对", "CRM #211", "执行中", "正在核对课程"),
                           ("教研培训 · 课程进度", "CRM #212", "已暂停", "学习监控 · 38%")]
    summaries = db.task_batch_dao.recent_summaries()
    for i, row in enumerate(summaries):
        assert row["ordinal"] == i+1
        row.update(task_tmpl_name="春季教师继续教育 · 学习进度跟踪与课程核查", success_user=[17, 9, 0][i])
    with patch.object(page, "occupancy", return_value=([None]*3, [], 65, 100)), \
            patch("src.frame.services.resource_pool.usage", return_value={"reserved":5}):
        desktop.nav_widget.buttons["home"].click()
        desktop.dashboard.show_batches(True,"",summaries)
        desktop.dashboard.refresh_status()
        desktop.update_running_indicator(True)
        QApplication.processEvents()
        assert desktop.dashboard.available.text().endswith("32 / 100")
        assert (desktop.width(), desktop.height()) == (1000,700)
        assert "32～61" in desktop.dashboard.rows[1].full_detail
        capture(desktop, "workbench")
    page.bound = False


def test_two_batch_timeout_resets_and_same_percentage(desktop, setup, source):
    service, template, *_ = setup
    ids = service.save_excel(preview(template, selection(source, 2, 25), 12))
    configs = start(ids)
    with db.get_db_connection(write=True) as conn:
        conn.execute("UPDATE tb_local_dispatch SET state='running'")
    writer = local_feedback.FeedbackWriter(db, Mock())
    now = datetime.now(timezone.utc)
    ago = lambda minutes: (now-timedelta(minutes=minutes)).isoformat()
    for i, config in enumerate(configs):
        for j in range(12):
            task = SimpleNamespace(task_uuid=f"demo-{i}-{j}")
            writer.start(task, config["batch_info"], "示例", 2+i*12+j)
            if j <= i:
                task.feedback_record.enter_monitor(ago(21))
            elif j == 3:
                task.feedback_record.enter_monitor(ago(19))
    def check(count, batches):
        writer._write([vars(record) for record in writer.records.values()])
        desktop.dashboard.refresh_status()
        assert len(local_feedback.timeout_records()) == count
        assert desktop.dashboard.feedback_alert.isHidden() == (count == 0)
        if count:
            assert f"{count} 个本地账号反馈超时 · 涉及 {batches} 个批次" in desktop.dashboard.feedback_alert_text.text()
    check(3,2)
    record = writer.records["demo-0-0"]
    record.update("in_progress", "77%", "学习监控", ago(0))
    check(2,1)
    record.monitor_started_at = ago(40)
    record.update("in_progress", "77%", "学习监控", ago(25))
    check(3,2)
    for key in ("demo-0-0","demo-1-0","demo-1-1"):
        writer.records[key].update("in_progress", "77%", "学习监控", ago(0))
    check(0,0)
    record.finish("执行失败")
    assert record.message == "77%" and record.sampled_at == ago(0)


def test_configuration_with_records(desktop, setup, tmp_path, monkeypatch):
    from src.utils.sys_path_utils import SysPathUtils
    from src.frame.services import component_library as library
    from test.test_component_library import SPEC, SOURCE
    monkeypatch.setattr(SysPathUtils, "get_root_dir", classmethod(lambda cls: str(tmp_path)))
    for i, title in enumerate(("继续教育", "教师专业能力提升", "公共课程研修")):
        project = db.project_dao.add_one({"name":title, "remark":""})
        for j, name in enumerate(("学习进度核对", "同步课程信息")):
            db.task_tmpl_dao.add_one(dict(project_id=project, name=title+" · "+name,
                domain=f"demo{i}",business_type="learning",login_interval=8))
        library.register(title+" · 学习监控", SOURCE, [], dict(SPEC,code=f"monitor_demo_{i}"))
    for key in ("templates","projects","components"):
        desktop.nav_widget.buttons[key].click()
        config = desktop.config_center_page.settings
        widget = getattr(config,dict(templates="tab_create_task",projects="tab_project_page",components="components")[key])
        if key != "components":
            result = widget.get_records({},1,10)
            widget.render_table(True,"",result)
            widget.pager.set_status("")
            widget.table.setEnabled(True)
        QApplication.processEvents()
        assert widget.table.rowCount() >= 3
        capture(desktop, "populated-"+key)
        assert desktop.size().width() == 1000


def test_selected_excel_in_workspace(desktop, setup, source):
    desktop.dashboard.create.click()
    quick = desktop.config_center_page.settings.tab_quick_create
    quick.refresh_templates()
    quick.templates.setCurrentIndex(quick.templates.findData(setup[1]))

    def review(fn, *args, finished_callback, **kwargs):
        finished_callback(True, "", fn(*args, **kwargs))

    with patch.object(quick.scheduler, "submit_task", side_effect=review):
        quick._select_file(source["workbook_addr"])
        quick._flush_review()
        assert not quick.queue.isEnabled() and not quick.split.isChecked()
        quick.cells["start"].setText("2")
        quick._flush_review()
        assert not quick.queue.isEnabled()
        quick.cells["end"].setText("11")
        quick._flush_review()
        assert quick.queue.isEnabled() and len(quick.review.plan.members) == 10
        capture(desktop, "quick-range")
        quick.split.setChecked(True)
        quick.size_per_batch.setValue(4)
        quick._flush_review()
        assert [len(c) for c in quick.review.plan.chunks] == [4,4,2]
        assert desktop.width() == 1000
        desktop.resize(1280, 840)
        QApplication.processEvents()
        capture(desktop, "quick-split")


def test_capacity_settings_both_entries(desktop, tmp_path):
    from src.frame.services.device_capacity import DeviceCapacity
    from src.ui.widgets.capacity_dialog import CapacityDialog
    page = desktop.crm_connection_page
    dashboard = desktop.dashboard

    def edit(dialog):
        from PyQt5.QtCore import Qt
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        dialog.limit.setValue(30)
        next(b for b in dialog.findChildren(QPushButton) if b.text() == "＋").click()
        assert dialog.limit.value() == 31
        next(b for b in dialog.findChildren(QPushButton) if b.text() == "−").click()
        assert dialog.limit.value() == 30
        dialog.show()
        QApplication.processEvents()
        capture(dialog, "capacity-dialog")
        dialog.save_button.click()
        return dialog.result()

    with patch.object(CapacityDialog, "exec_", edit):
        dashboard.edit_capacity.click()
    assert dashboard.available.text().endswith("30 / 30")
    assert DeviceCapacity(tmp_path, False).state.value == 30
    desktop.nav_widget.buttons["settings"].click()
    settings = desktop.config_center_page.settings.tab_data_dict_page
    assert settings.capacity_edit.isVisible() and "30" in settings.capacity_value.text()
    settings.search.setText("并发上限")
    assert settings.capacity_edit.isVisible()

    def shrink(dialog):
        dialog.limit.setValue(6)
        dialog.save()
        return dialog.result()

    with patch.object(CapacityDialog, "exec_", shrink):
        settings.capacity_edit.click()
    settings.search.clear()
    assert "6 个名额" in settings.capacity_value.text()
    capture(desktop, "capacity-settings")
    desktop.nav_widget.buttons["home"].click()
    with patch.object(page, "occupancy", return_value=([], [], 9, 6)):
        dashboard.refresh_status()
        assert "超出上限 3" in dashboard.limit_note.text()
        capture(desktop, "capacity-over")
    page.bound = True
    page.limits.receive(page.limits.state, dict(capacity=6, capacity_revision=2))
    page.limits.edit(12, page.limits.state, True)
    sent = page.limits.state
    page.limits.receive(sent, dict(capacity=8, capacity_revision=4, capacity_conflict=True))
    dashboard.refresh_status()
    assert "较小值" in dashboard.limit_note.text()
    with patch.object(page, "occupancy", return_value=([None]*2, [], 4, 8)):
        from PyQt5.QtCore import Qt
        dialog = CapacityDialog(page, desktop)
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        dialog.limit.setValue(3)
        dialog.show()
        QApplication.processEvents()
        assert dialog.warning.isVisible() and "两端" in dialog.note.text()
        capture(dialog, "capacity-conflict")
        dialog.reject()
        dialog.deleteLater()
    page.bound = False
    page.limits.edit(100, page.limits.state, False)
