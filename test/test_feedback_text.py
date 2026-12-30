"""纯文本反馈协议。测试只用临时批次、离线组件和模拟设备。"""
import asyncio
import ast
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.frame.base.node_result import NodeActions
from src.frame.common.exceptions import BusinessException
from src.frame.dao.db_manager import db
from src.frame.services import local_feedback as local_store
from src.frame.services.crm_agent import send_feedback
from src.frame.services.feedback_contract import declaration
from src.frame.services.remote_execution import RemoteRun, RemoteUserManager
from src.frame.services.settings_service import SettingsService
from src.frame.services.template_package import review_registration
from test.test_crm_inventory import local
from test.test_component_library import component_app


def node(manager=None, cls=NodeActions):
    n = object.__new__(cls)
    n.node_config = dict(code="a", name="进度节点", component_definition={"feedback":{"mode":"text"}})
    n.user_manager = manager
    n.node_result = {}
    n.logger = Mock()
    n._task = SimpleNamespace(task_uuid="t1")
    return n


def remote(index=1):
    run = RemoteRun(dict(attempt_id=index, lease="mock", lease_seconds=3600, template=dict(digest="test")))
    run.item = 1
    return run


def test_offline_local_and_hot_settings(local, monkeypatch):
    service = SettingsService()
    assert service.progress_interval() == 60
    monkeypatch.setattr(local_store, "interval", 60)
    manager = SimpleNamespace(update_learning_status=Mock())
    n = node(manager)
    record = n._task.feedback_record = local_store.FeedbackRecord("b", 1, "id", "test")
    now = [0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    n.feedback.progress(" 【专题】进度 0% ")
    assert record.message == "【专题】进度 0%"
    now[0] = 5
    n.feedback.progress("10%")
    assert n.logger.info.call_count == 1
    service.save_editor({}, {}, {}, {}, (60, 3))
    assert service.progress_interval() == 3
    with pytest.raises(BusinessException):
        service.save_editor({}, {}, {}, {}, (60, 8))
    n.feedback.progress("20%")
    assert n.logger.info.call_count == 2
    for bad in (False, None, 0, "", " ", "一"*501, "a\nb"):
        n.feedback.progress(bad)
    assert record.message == "20%" and n.logger.warning.call_count == 1
    n.feedback.abnormal("专题未分配")
    assert record.status == "abnormal"
    n.feedback.completed("全部完成")
    assert record.status == "completed" and n.logger.info.call_count == 4
    before = vars(record).copy()
    n.resolve_decision(n.course_completed())
    assert vars(record) == before
    manager.update_learning_status.assert_not_called()


def test_local_source_ignores_legacy_feedback_in_snapshot(monkeypatch):
    """节点改回开发路径后，快照仍可能携带旧结构化声明和业务字段。"""
    from components.monitor_course.teacheredu_monitor_course import TeacherEDUMonitorCourse

    n = node(cls=TeacherEDUMonitorCourse)
    definition = json.dumps(dict(fields=[{"key": "subject"}],
                                 feedback=dict(progress=["learning"], result=["course_completed"])))
    n.node_config.update(component_path=str(Path("components/monitor_course/teacheredu_monitor_course.py").resolve()),
                         archive_digest=None, component_definition=definition)
    n.task_config = {"remote_run": None}
    record = n._task.feedback_record = local_store.FeedbackRecord("batch", 1, "task", "mock")
    n.course_name = "模拟专题"
    n._read_minutes = AsyncMock(side_effect=[(1, 45), (2, 45), (None, 45), (3, 45)])
    n._handle_pause = AsyncMock()
    n._finish_course = AsyncMock()
    monkeypatch.setattr(local_store, "interval", 20)
    clock = Mock()
    monkeypatch.setattr("src.frame.base.node_result.time", clock)

    async def poll():
        for second, minutes, logs in [(0, 1, 1), (10, 2, 1), (18, 2, 1), (20, 3, 2)]:
            clock.monotonic.return_value = second
            await n.single_poll_monitor()
            assert record.status == "in_progress"
            assert record.message == f"【模拟专题】当前进度 {minutes}分钟 / 45分钟"
            assert record.revision == 1 + minutes
            assert n.logger.info.call_count == logs

    asyncio.run(poll())
    n.logger.warning.assert_not_called()
    assert n.node_config["component_definition"] == definition
    before = vars(record).copy()
    n.resolve_decision(n.course_completed())
    assert vars(record) == before


@pytest.mark.parametrize("spec", [{"mode": "none"}, None])
def test_local_relative_path_uses_text_without_declaration(spec):
    n = node()
    n.node_config.update(component_path="components/monitor_course/demo.py",
                         component_definition={"feedback": spec})
    record = n._task.feedback_record = local_store.FeedbackRecord("batch", 1, "task", "mock")
    n.feedback.progress("进度 0%")
    assert record.message == "进度 0%"
    n.feedback.completed("已学完")
    n.resolve_decision(n.all_courses_completed())
    assert (record.status, record.message) == ("completed", "已学完")


@pytest.mark.parametrize("path, pinned, managed", [
    ("components/versions/legacy/2.0.0/component.py", False, False),
    ("components/crm_copies/copy/p1/component.py", False, False),
    ("components/crm_installed/v1/component.py", False, False),
    ("components/crm_updates/v1/component.py", False, False),
    ("components/crm_delivery/v1/component.py", False, False),
    ("components/monitor_course/demo.py", True, False),
    ("components/monitor_course/demo.py", False, True),
    ("outside/demo.py", False, False),
])
def test_protected_components_keep_structured_feedback(path, pinned, managed):
    manager = Mock()
    n = node(manager)
    n.task_config = {"remote_run": remote() if managed else None}
    spec = dict(progress=["learning"], result=["course_completed"],
                details={"minutes": {"label": "已学", "type": "number", "unit": "分钟"}})
    n.node_config.update(component_path=path, archive_digest="pinned" if pinned else None,
                         component_definition={"feedback": spec})
    n.feedback.progress("learning", minutes=5)
    manager.observe.assert_called_once_with("a", status="learning", details={"minutes": 5}, final=False)
    for _ in range(2):
        n.feedback.progress("未经校验的内容")
    manager.observe.assert_called_with("a", issue="invalid_data")
    assert n.logger.warning.call_count == 1
    assert "未经校验的内容" not in str(n.logger.warning.call_args)
    n.feedback.progress("learning", minutes=6)
    n.feedback.progress("无效状态")
    assert n.logger.warning.call_count == 2


def test_local_batch_latest_and_replay(local):
    template = db.task_tmpl_dao.add_one(dict(name="测试", domain="模拟", project_id=local,
                                             business_type="learning", login_interval=0))
    with db.get_db_connection(write=True) as conn:
        for batch in ("B1", "B2"):
            conn.execute("""INSERT INTO tb_task_batch(task_tmpl_id,task_tmpl_name,business_type,
              project_id,project_name,user_info,batch_no,action_id) VALUES (?, '测试','learning',?,'模拟','{}',?,2)""",
              (template,local,batch))
    writer = local_store.FeedbackWriter(db, Mock())
    for batch in ("B1", "B2"):
        n = node()
        n._task.task_uuid = batch+"-t1"
        writer.start(n._task,dict(batch_no=batch, action_id=2),"无账号任务")
        n.feedback.progress("当前进度 0%")
        asyncio.run(writer.flush())
        row = n._task.feedback_record
        old = vars(row).copy()
        n.feedback.progress("当前进度 10%")
        row.finish("已结束")
        asyncio.run(writer.flush())
        writer._write([old])
    assert len(local_store.page()[1]) == 2
    result, = local_store.page("B1", "无账号", "in_progress")[1]
    assert result["message"] == "当前进度 10%" and result["step"] == "进度节点"
    with db.get_db_connection(write=True) as conn:
        conn.execute("UPDATE tb_task_batch SET action_id=3 WHERE batch_no='B1'")
        conn.execute("DELETE FROM tb_task_batch WHERE batch_no='B2'")
    assert local_store.page()[1] == []


def test_remote_retry_and_mixed_ack(monkeypatch):
    now = [0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    a,b,c = [remote(x) for x in range(1,4)]
    group = [a,b,c]
    for run in group:
        n = node(RemoteUserManager(run,"test",""))
        n.feedback.progress("【视频】当前进度 0%")
        run.observe("b", login="success")
    point = a.observation["point"]
    assert point["step"] == "a" and point["status"] == "in_progress"
    protocol = Mock()
    protocol.post.side_effect = [OSError(), {"ack":[[1,2]], "rejected":[[2,2]]}, {"ack":[[3,2]]}]
    with pytest.raises(RuntimeError):
        send_feedback(protocol, group)
    send_feedback(protocol, group)
    assert protocol.post.call_count == 1
    now[0] = 10
    send_feedback(protocol, group)
    assert (a.sent_feedback, b.sent_feedback, c.sent_feedback) == (2,0,0)
    now[0] = 21
    send_feedback(protocol, group)
    last, = protocol.post.call_args.args[1]["items"]
    assert last["attempt_id"] == 3
    assert a.observation["point"] == point
    n.feedback.completed("已完成")
    assert c.next_feedback == 0


def test_1000_accounts_25_devices_30_minutes(monkeypatch):
    now = [0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    requests = []
    class Agent:
        def post(self, path, data):
            assert len(json.dumps(data).encode()) <= 262144
            assert len(data["items"]) <= 50
            requests.append(now[0])
            return dict(ack=[[r["attempt_id"],r["seq"]] for r in data["items"]])
    agent = Agent()
    for device in range(25):
        now[0] = 0
        runs = [remote(40*device+i+1) for i in range(40)]
        start = len(requests)
        for tick in range(600):
            now[0] = tick*3
            for r in runs:
                r.observe("a",status="in_progress",text=f"【专题】当前进度 {tick} 秒")
            send_feedback(agent,runs)
            assert all(r.observation["seq"]-r.sent_feedback < 9 for r in runs)
        assert len(requests)-start == 75
    assert len(requests) == 1875
    group = [remote(i+1) for i in range(50)]
    for r in group:
        r.observe("a",status="in_progress",text="🌍"*500)
    send_feedback(agent,group)
    assert len(requests) == 1877


def test_lnll_same_sample_and_restart():
    from components.monitor_course.lnll_monitor_course import LNLLMonitorCourse
    run = remote()
    n = node(RemoteUserManager(run,"test",""),LNLLMonitorCourse)
    n.course_name = "教学"
    n._handle_pause = AsyncMock()
    n._get_content_name = AsyncMock(return_value="设计")
    n._get_cur_video_progress = AsyncMock(return_value="03:30 / 10:00")
    n._is_cur_course_finished = AsyncMock(return_value=False)
    n.set_output_data = Mock()
    n.end_poll = Mock()
    asyncio.run(n.single_poll_monitor())
    assert run.observation["point"]["text"] == "【设计】当前进度 03:30 / 10:00"
    n.first_sys_time = 0
    asyncio.run(n.single_poll_monitor())
    assert n.end_poll.call_args.args[0].action == "switch"
    n.set_output_data.assert_called_once_with("restart_course",True)
    async def done(_):
        n._topic_progress = "100"
        return True
    n._is_cur_course_finished = done
    asyncio.run(n.single_poll_monitor())
    assert run.observation["point"]["text"] == "【教学】进度 100%，【设计】当前进度 03:30 / 10:00"
    assert run.observation["point"]["status"] == "in_progress"
    n._is_cur_course_finished = AsyncMock(return_value=False)
    asyncio.run(n.single_poll_monitor())
    assert "教学" not in run.observation["point"]["text"]
    assert n.progress_text(0,unit="percent").endswith("0%")
    assert not n.progress_text("加载中")
    assert n.progress_text("-00:45",unit="remaining").endswith("00:45")


def test_lnll_missing_video_is_not_completion():
    from components.enter_course.lnll_enter_course import LNLLEnterCourse
    run = remote()
    n = node(RemoteUserManager(run,"test",""),LNLLEnterCourse)
    n.excluded_courses = []
    n.get_random_choose_uncompleted_course = AsyncMock(return_value=1)
    n.enter_course_detail_page_and_start_learn = AsyncMock(return_value=(False,"加载失败"))
    assert asyncio.run(n.enter_course()).action == "failed"
    assert not run.observation
    n.get_random_choose_uncompleted_course.return_value = None
    n._skipped_unfinished = True
    assert asyncio.run(n.enter_course()).action == "finished"
    assert run.observation["point"]["status"] == "abnormal"
    n._skipped_unfinished = False
    n.get_all_completed_hours = AsyncMock(return_value=0)
    assert asyncio.run(n.enter_course()).action == "finished"
    assert run.observation["point"]["status"] == "abnormal"
    n.get_all_completed_hours.return_value = 50
    assert asyncio.run(n.enter_course()).action == "finished"
    assert run.observation["point"]["status"] == "completed"


def test_feedback_page_and_shortcut(local, monkeypatch, component_app):
    from src.ui.running_center import ui_feedback as ui
    app = component_app
    widget = ui.FeedbackPage()
    row = dict(batch_no="B1", task_tmpl_name="测试", account="无账号任务", execution="运行中",
               status="in_progress", message="【视频】0%", step="监控", sampled_at="2026-01-01T01:02:03.123456+00:00")
    def load(fn, *args, finished_callback):
        finished_callback(True, "", (["B1","B2"], [row] if args[0] != "B2" else []))
    monkeypatch.setattr(ui,"AsyncTaskScheduler",lambda:SimpleNamespace(submit_task=load))
    widget.show()
    app.processEvents()
    assert widget.table.item(0,4).text() == "进行中"
    assert "2026" in widget.table.item(0,6).text()
    widget.locate("B2")
    assert widget.table.rowCount() == 0
    widget.locate("")
    assert widget.table.rowCount() == 1
    widget.close()


def test_development_components_use_plain_text():
    paths = Path(__file__).resolve().parents[1] / "components"
    for kind in ("monitor_course","enter_course","score","user_info","others","login","do_exam"):
        for p in (paths/kind).glob("*.py"):
            source = p.read_bytes()
            review_registration(source)
            assert declaration(source) is None
            for call in ast.walk(ast.parse(source)):
                if isinstance(call,ast.Call) and ast.unparse(call.func).startswith("self.feedback."):
                    assert call.func.attr in ("progress","completed","abnormal")
                    assert len(call.args) == 1 and not call.keywords


def test_fjll_missing_page_stops_before_poll():
    from components.monitor_course.fjll_monitor_course import FJLLMonitorCourse
    n = node(cls=FJLLMonitorCourse)
    n.get_prev_output = Mock(return_value={})
    n.terminate = Mock()
    n.single_poll_monitor = AsyncMock()
    asyncio.run(n.monitor_current_course_until_finished())
    assert n._decision.action == "failed"
    n.single_poll_monitor.assert_not_called()


def test_failed_save_retries_on_close():
    writer = local_store.FeedbackWriter(db, Mock())
    task = SimpleNamespace(task_uuid="isolated")
    writer.start(task, dict(batch_no="B1", action_id=1), "无账号任务")
    task.feedback_record.finish("已停止")
    writer._write = Mock(side_effect=[OSError(), None])
    stopped = asyncio.Event()
    stopped.set()
    asyncio.run(writer.run(stopped))
    assert writer._write.call_count == 2 and not writer.records


def test_jsyxsq_zero_grade_missing_pass_and_empty_list():
    from components.enter_course.jsyxsq_enter_course import JSYXSQEnterCourse
    n = node(cls=JSYXSQEnterCourse)
    n.headers = {}
    response = SimpleNamespace(json=AsyncMock())
    n.context = SimpleNamespace(request=SimpleNamespace(get=AsyncMock(return_value=response),
                                                         post=AsyncMock(return_value=response)))
    # 直接调用被 tenacity 包装的业务方法，不模拟等待外部平台重试。
    response.json.return_value = dict(success=True, code=0, data=dict(grade=0, hgStatus="0"))
    assert asyncio.run(n._get_score.__wrapped__(n)) == (False, 0)
    with pytest.raises(KeyError):
        asyncio.run(n.is_study_qualified.__wrapped__(n, "s"))
    response.json.return_value = dict(success=True, code=0, data=dict(totalCount=0, list=[]))
    with pytest.raises(ValueError):
        asyncio.run(n._get_personal_course_list.__wrapped__(n,"s"))


def test_video_error_skips_without_completion():
    from components.monitor_course.study_enaea_monitor_course import StudyEnaeaMonitorCourse
    run = remote()
    n = node(RemoteUserManager(run, "mock", ""), StudyEnaeaMonitorCourse)
    n._handle_pause = AsyncMock()
    n._get_content_name = AsyncMock(return_value="专题视频")
    n._get_current_content_progress = AsyncMock(return_value="15%")
    n.is_video_load_error = AsyncMock(return_value=True)
    n.terminate = Mock()
    n.set_output_data = Mock()
    asyncio.run(n.single_poll_monitor())
    assert n._decision.action == "switch"
    n.set_output_data.assert_called_with("exclude_course_flag", True)
    assert run.observation["point"]["status"] == "in_progress"


def test_topic_duration_does_not_use_a_placeholder_or_switch_early():
    from components.monitor_course.teacheredu_monitor_course import TeacherEDUMonitorCourse
    run = remote()
    n = node(RemoteUserManager(run, "mock", ""), TeacherEDUMonitorCourse)
    n.course_name = "培训"
    n._handle_pause, n._finish_course = AsyncMock(), AsyncMock()

    def element(value):
        return SimpleNamespace(text_content=AsyncMock(return_value=value))

    n.get_elem_by_xpath = AsyncMock(side_effect=[None, element("0分钟"), element("课程时长：20 分钟"), None,
                                                element("课程时长：20 分钟"), element("20分钟")])
    asyncio.run(n.single_poll_monitor())
    assert run.observation["point"]["text"] == "【培训】当前进度 0分钟"
    asyncio.run(n.single_poll_monitor())
    assert run.observation["seq"] == 1
    n._finish_course.assert_not_called()
    asyncio.run(n.single_poll_monitor())
    n._finish_course.assert_awaited_once()
    assert run.observation["point"]["text"] == "【培训】当前进度 20分钟 / 20分钟"


def test_progress_editor_commit_and_invalid_input(local, component_app, monkeypatch):
    from src.ui.config_center import ui_global_settings as settings
    monkeypatch.setattr(local_store, "interval", 60)
    monkeypatch.setattr(settings, "confirm_changes", lambda *args: True)
    monkeypatch.setattr(settings.QMessageBox, "warning", Mock())
    editor = settings.GlobalSettingsPage()
    assert editor.interval.text() == "60"
    editor.interval.setText("0")
    editor.save()
    assert local_store.interval == editor.service.progress_interval() == 60
    editor.interval.setText("10")
    editor.save()
    assert local_store.interval == editor.service.progress_interval() == 10
    assert not editor.dirty_count()
    editor.close()
