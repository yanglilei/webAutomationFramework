from types import SimpleNamespace

import pytest

from src.frame.common.exceptions import BusinessException
from src.frame.dto.driver_config import DriverConfigFormatter
from src.frame.services import remote_policy as policy
from src.frame.services.remote_execution import fingerprint


def test_browser_policy_is_local_and_does_not_attach(tmp_path, monkeypatch):
    browser = tmp_path / "browser.exe"
    browser.touch()
    local = dict(browser_type="1", browser_exe_position=str(browser), default_login_interval="7",
                 headless_mode="1", incognito_mode="1", hook_port="9333", is_selenium_wire="1")
    monkeypatch.setattr(policy, "local_settings", lambda: local)
    assert policy.heartbeat_policy() == dict(template_schema=4, launch_confirmed=True, global_login_interval=7)
    remote = SimpleNamespace(assignment=dict(login_interval=12, login_method="账号密码"), browser_identity="a"*64)
    snapshot = dict(base_template=dict(headless_mode=False, incognito_mode=False),
                    global_config=dict(hook_port="9333", driver_config={"hook_port":9333}, driver_path="legacy"))
    policy.apply_policy(snapshot, remote, local)
    values = snapshot["global_config"]
    config = DriverConfigFormatter.format(values)
    assert config.browser_exe_position == str(browser) and config.browser_type == "1"
    assert config.incognito_mode == config.headless_mode == "0"
    assert config.is_selenium_wire == "0" and not config.hook_port and not config.driver_path
    assert values["driver_config"] == {"headless_mode":0} and values["default_login_interval"] == "12"
    assert local["incognito_mode"] == "1" and local["hook_port"] == "9333"
    remote.browser_identity = None
    with pytest.raises(BusinessException):
        policy.apply_policy(snapshot, remote, local)
    remote.assignment["login_method"] = "无需登录"
    policy.apply_policy(snapshot, remote, local)
    assert values["incognito_mode"] == "0"
    snapshot["base_template"] = {}
    policy.apply_policy(snapshot, remote, local)
    assert values["headless_mode"] == "1"
    snapshot["base_template"] = {"hook_port":8888}
    with pytest.raises(BusinessException):
        policy.apply_policy(snapshot, remote, local)


def test_signed_interval_is_part_of_runtime_identity(tmp_path):
    component = tmp_path / "components/test.py"
    component.parent.mkdir()
    component.write_text("pass")
    snapshot = dict(execution_policy=True, task_tmpl=dict(start_node_id=1),
                    task_nodes=[dict(node_id=1, code="n", type="monitor", component_path="components/test.py",
                                node_params={}, pre_node_id=None, next_node_id=None)],
                    task_tmpl_config={}, base_template_fields=dict(login_interval=8))
    original = fingerprint(snapshot, tmp_path)
    snapshot["base_template_fields"]["login_interval"] = 0
    assert fingerprint(snapshot, tmp_path) != original


def test_launch_confirmation_precedes_terminal_and_is_queued_once():
    from src.frame.services.crm_agent import ConnectionWorker
    from src.frame.services.remote_execution import RemoteRun
    messages = []
    worker = SimpleNamespace(event=ConnectionWorker.event,
                             outbox=SimpleNamespace(append=lambda path, value: messages.append(value)))
    task = dict(attempt_id=3, lease="test", lease_seconds=90, template={"digest":"test"}, login_interval=10)
    run = RemoteRun(task)
    run.acknowledged = 2
    run.on_launch = lambda current: ConnectionWorker.confirm_launch(worker, current)
    run.on_finished = lambda current: ConnectionWorker.persist_terminal(worker, current)
    run.on_launch(run)
    ConnectionWorker.confirm_launch(worker, run)
    run.finish(False)
    ConnectionWorker.persist_terminal(worker, run)
    assert [(m["kind"], m["sequence"]) for m in messages] == [("launch_confirmed", 3), ("finished", 4)]
    missing = RemoteRun(dict(task, attempt_id=4))
    missing.on_finished = run.on_finished
    missing.finish(False)
    assert messages[-1]["kind"] == "stopped" and messages[-1]["sequence"] == 1
