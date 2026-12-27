"""Run an existing platform query plugin against a local page through the real scheduler."""
import json
import shutil
import time
from pathlib import Path

from PyQt5.QtCore import QCoreApplication
import pytest

from src.frame.dao import base_db
from src.frame.dao.db_manager import db
from src.frame.services.crm_agent import DeviceProfile, EventOutbox
from src.frame.services.execution_service import task_manager
from src.frame.services.remote_execution import RemoteRun, load_capabilities, start_remote
from src.utils.sys_path_utils import SysPathUtils


def test_device_profile_storage(tmp_path):
    profile = DeviceProfile(tmp_path / "device.bin")
    expected = {"token": "synthetic-credential", "installation_id": "test"}
    profile.save(expected)
    assert profile.load() == expected
    assert b"synthetic-credential" not in profile.path.read_bytes()


def test_outbox_persists_events_until_acknowledged(tmp_path):
    import requests
    path=tmp_path/"events.bin"
    queue=EventOutbox(path,"device-test")
    queue.append("/events",{"attempt_id":1,"sequence":1,"lease":"synthetic-lease"})
    class Offline:
        def post(self, path, payload):
            raise requests.ConnectionError()
    with pytest.raises(requests.ConnectionError):
        queue.flush(Offline())
    restored=EventOutbox(path,"device-test")
    assert len(restored.events)==1 and b"synthetic-lease" not in path.read_bytes()
    class Online:
        def post(self, path, payload):
            assert payload["sequence"]==1
            return {"ack":1}
    restored.flush(Online())
    assert EventOutbox(path,"device-test").events==[]


def prepare_query_template(tmp_path, root, browser, workspace_url=None):
    component = tmp_path / "components/score/qzzsjy_score.py"
    component.parent.mkdir(parents=True)
    shutil.copyfile(root / "components/score/qzzsjy_score.py", component)
    # A real iframe with the structure the existing query plugin reads.
    content = tmp_path / "courses.html"
    content.write_text("""<meta charset="utf-8"><ul class="l_tcourse_item clearfix"><li><div class="l_tcourse_center h120">
    <dl><dt>测试课程</dt><dd>1</dd><dd>2</dd><dd>3</dd><dd>合格状态：合格</dd></dl>
    </div></li></ul>""", encoding="utf-8")
    workspace = tmp_path / "workspace.html"
    workspace.write_text('<iframe id="frame_content" src="courses.html"></iframe>', encoding="utf-8")
    db.init_database()
    p = db.project_dao.add_one({"name": "本地平台查询", "remark": ""})
    t = db.task_tmpl_dao.add_one(dict(project_id=p, domain="qzzsjy", start_mode=0, name="泉州终身教育分数查询",
                                     business_type="score", login_interval=0))
    n = db.node_dao.add_one(dict(code="qzzsjy-score", name="成绩查询", type="score",
                                component_path="components/score/qzzsjy_score.py",
                                node_params={"workspace_url": workspace_url or workspace.as_uri()}))
    db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(t, [{"node_id": n}], start_node_id=n)
    for key, value in (("browser_exe_position", str(browser)), ("headless_mode", "1"),
                       ("incognito_mode", "1"), ("default_login_interval", "0")):
        db.data_dict_dao.add_one(dict(key=key, name=key, value=value))
    return dict(template_id=t, key="qzzsjy.score", revision="1", platform="qzzsjy",
                operation="score", login_methods=["无需登录"])


def test_existing_qzzsjy_template_via_remote_batch(tmp_path, monkeypatch):
    root = Path(SysPathUtils.get_root_dir())
    browser = root / "Chrome/Application/chrome.exe"
    if not browser.is_file():
        pytest.skip("需要本机 Chromium 浏览器")
    monkeypatch.setattr(SysPathUtils, "get_root_dir", classmethod(lambda cls: str(tmp_path)))
    monkeypatch.setattr(SysPathUtils, "get_config_file_dir", classmethod(lambda cls: str(root / "conf")))
    monkeypatch.setattr(base_db, "DB_FILE_PATH", str(tmp_path / "config.db"))
    app = QCoreApplication.instance() or QCoreApplication([])
    binding = prepare_query_template(tmp_path, root, browser)
    cap, = load_capabilities([binding])
    run = RemoteRun(dict(attempt_id=9876, lease_seconds=90, template=cap, login_method="无需登录"))
    manager = task_manager()
    try:
        start_remote(run, binding, {})
        deadline = time.monotonic() + 45
        while not run.finished.is_set() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.03)
        assert run.finished.is_set()
        assert run.result == {"outcome": "success", "stage": "qualified"}
        with db.get_db_connection() as conn:
            row = conn.execute("SELECT user_info,success_user,fail_user FROM tb_task_batch WHERE batch_no=?",
                               (run.batch_no,)).fetchone()
            assert json.loads(row[0]) == {}
            assert tuple(row)[1:] == (1, 0)
    finally:
        if not run.finished.is_set():
            run.stop()
            manager.stop_remote(run.batch_no)
        deadline = time.monotonic() + 15
        while manager._executors_snapshot() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.03)


def test_outbox_saves_completion_while_previous_event_waits_for_network(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import requests

    path = tmp_path / "events.bin"
    queue = EventOutbox(path, "device-test")
    queue.append("/events", {"sequence": 1, "kind": "started"})
    request_sent, network_released = Event(), Event()

    class SlowConnection:
        def post(self, path, payload):
            request_sent.set()
            assert network_released.wait(5)
            raise requests.ConnectionError()

    with ThreadPoolExecutor(max_workers=2) as workers:
        replay = workers.submit(queue.flush, SlowConnection())
        try:
            assert request_sent.wait(5)
            terminal = workers.submit(queue.append, "/events", {"sequence": 2, "kind": "finished"})
            terminal.result(timeout=2)
        finally:
            network_released.set()
        with pytest.raises(requests.ConnectionError):
            replay.result(timeout=5)

    restored = EventOutbox(path, "device-test")
    delivered = []

    class Reconnected:
        def post(self, path, payload):
            delivered.append(payload["sequence"])

    restored.flush(Reconnected())
    assert delivered == [1, 2]
    assert not EventOutbox(path, "device-test").events


def test_managed_runtime_never_advertises_legacy_local_bindings(tmp_path, monkeypatch):
    from src.frame.services.crm_agent import ConnectionWorker, template_identity, template_store
    from src.frame.services.crm_template_selection import import_offers

    root = Path(SysPathUtils.get_root_dir())
    monkeypatch.setattr(SysPathUtils, "get_root_dir", classmethod(lambda cls: str(tmp_path)))
    monkeypatch.setattr(base_db, "DB_FILE_PATH", str(tmp_path / "config.db"))
    legacy = prepare_query_template(tmp_path, root, root / "Chrome/Application/chrome.exe")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([legacy]), encoding="utf-8")
    profile = {"address": "http://127.0.0.1:5080", "installation_id": "sample", "device_id": 1}
    storage = DeviceProfile(tmp_path / "device.bin")
    worker = ConnectionWorker(storage, None, "test")
    offers = import_offers(manifest, {legacy["template_id"]: "成绩查询"})
    template_store(storage).save(dict(identity=template_identity(profile), bindings=offers))
    _, reported, skipped = worker.reported_templates(profile)
    assert skipped == 0 and reported == []
    component = tmp_path / "components/score/qzzsjy_score.py"
    with component.open("a", encoding="utf-8") as output:
        output.write("\n# changed locally\n")
    assert worker.reported_templates(profile) == ([], [], 0)
