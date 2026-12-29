import asyncio
from unittest.mock import AsyncMock, Mock
import pytest
from src.frame.services.remote_execution import RemoteRun
from src.frame.services.crm_agent import send_feedback
from src.frame.services.feedback_contract import check
from src.frame.base.node_result import NodeActions


def test_1000_users_25_devices():
    requests = []
    class Agent:
        def post(self, path, data):
            assert path == "/feedback"
            requests.append(len(data["items"]))
            return {"ack":[[r["attempt_id"], r["seq"]] for r in data["items"]]}
    agent = Agent()
    for device in range(25):
        runs = [RemoteRun(dict(attempt_id=device*40+i+1,lease="test",lease_seconds=60,template=dict(digest="test"))) for i in range(40)]
        for r in runs:
            r.item=1
            for n in range(10):
                r.observe("a",status="learning",details=dict(seconds=n))
            assert r.observation["point"]["details"]=={"seconds":9}
        send_feedback(agent,runs)
        for r in runs:
            r.observe("a",status="learning",details=dict(seconds=12))
        send_feedback(agent,runs)
        for r in runs:
            r.observe("crm_"+"f"*32+"_b",status="qualified",details={},final=True)
            r.observe("c",issue="read_failed")
            assert r.observation["point"]["step"]=="b"
        send_feedback(agent,runs)
    assert requests == [40]*50


def test_qualified_stages_and_failed_read():
    from components.enter_course.jsyxsq_enter_course import JSYXSQEnterCourse
    node=object.__new__(JSYXSQEnterCourse)
    node._get_all_stages_contains_online_video=AsyncMock(return_value=[])
    assert asyncio.run(node._get_first_unfinished_course())==(None,None)
    node._get_all_stages_contains_online_video=AsyncMock(side_effect=ValueError("no data"))
    with pytest.raises(ValueError):
        asyncio.run(node._get_first_unfinished_course())


def test_actions_and_validation():
    node = NodeActions()
    node.node_config = dict(code="a")
    node.user_manager = Mock()
    node.logger = Mock()
    node.node_result = {}
    assert node.course_completed().action=="switch"
    assert not node.resolve_decision(node.all_courses_completed())
    assert node.node_result["is_success"]
    assert node.no_courses().status=="no_courses"
    assert not node.resolve_decision(node.fail("failure"))
    assert not node.node_result["is_success"]
    with pytest.raises(ValueError):
        check(dict(progress=["learning"]), "learning", {"password":1})
