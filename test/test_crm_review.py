"""Isolated A4 creation and review tests."""
import json
import threading

import pytest

from src.frame.dao.db_manager import db
from src.frame.services.crm_inventory import Inventory
from src.frame.services.crm_review import formal, mark_formal
from src.frame.services.template_transfer import export_review
from src.frame.services.template_service import TemplateService
from src.frame.services.template_package import unpack
from test.test_crm_inventory import local


def test_fork_and_offline_package(local, tmp_path):
    original, other = [db.task_tmpl_dao.add_one(dict(name=name, domain="测试", project_id=local,
                       business_type="full", login_interval=0)) for name in ("原版","其他")]
    folder = tmp_path / "components"
    folder.mkdir()
    src = folder / "sample.py"
    src.write_text("raise RuntimeError('never execute')", encoding="utf8")
    node = db.node_dao.add_one(dict(code="login", name="节点", type="monitor",
        component_path="components/sample.py", node_params=dict(course_limit=2, login_url="https://localhost")))
    for pk in (original, other):
        db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(pk, [dict(node_id=node,next_node_id=node)],
                                                            start_node_id=node)
    ref = dict(key="formal", revision="1")
    mark_formal([dict(ref, template_id=original)], [ref])
    assert formal(db.task_tmpl_dao, original)
    service = TemplateService()
    service.update_basic(original, {"name":"本地副本"})
    with service.dao.get_db_connection() as conn:
        copy = conn.execute("SELECT id FROM tb_task_tmpl WHERE name='本地副本'").fetchone()[0]
        assert conn.execute("SELECT count(*) FROM tb_task_tmpl_node_mapping WHERE node_id=?", (node,)).fetchone()[0] == 2
        row = conn.execute("""SELECT m.node_id,m.next_node_id,n.component_path FROM tb_task_tmpl_node_mapping m
                     JOIN tb_node n ON m.node_id=n.id WHERE task_tmpl_id=?""", (copy,)).fetchone()
        assert row[0] == row[1] and row[0] != node
        target = tmp_path / row[2]
    assert target != src and target.read_bytes() == src.read_bytes()
    labels = {r["id"]:r["crm_origin"] for r in service.list({})[0]}
    assert labels[copy] == "本地副本" and labels[original] == "CRM 历史关联"
    assert labels[other] == "本地模板"
    target.write_text("page = 'https://learn.example.org/#/home/course'", encoding="utf8")
    assert b"never execute" in src.read_bytes()
    raw, _ = export_review(service.dao, tmp_path, copy, "2.1.5")
    body = unpack(raw)
    assert "localhost" not in json.dumps(body)
    assert next(iter(body["nodes"].values()))["defaults"]["login_url"] is None
    target.with_name("requirements.txt").write_text("example==1.0", encoding="ascii")
    assert unpack(export_review(service.dao, tmp_path, copy, "2.1.5")[0])["plugins"] != body["plugins"]
    target.write_text("path = '/home/example/private'", encoding="utf8")
    with pytest.raises(ValueError):
        export_review(service.dao, tmp_path, copy, "2.1.5")
    db.task_tmpl_dao.delete_by_id(original)
    assert db.task_tmpl_dao.get_by_id(other)["start_node_id"] == node

def test_course_mode_and_preflight(local, tmp_path, monkeypatch):
    from src.frame.services.template_transfer import SubmissionIssues
    from src.frame.services import crm_agent
    monkeypatch.setattr(crm_agent, "Protocol", lambda *a: pytest.fail("local check opened a connection"))
    folder = tmp_path / "components"
    folder.mkdir()
    src = folder / "sample.py"
    src.write_text("raise RuntimeError('never execute')", encoding="utf8")
    pk = db.task_tmpl_dao.add_one(dict(name="教学模板", domain="https://learn.example.test/#/login",
        project_id=local, business_type="full", login_interval=0))
    node = db.node_dao.add_one(dict(code="enter", name="进入课程", type="enter_course",
        component_path="components/sample.py", node_params=dict(mode=1)))
    def bind(**params):
        db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(
            pk, [dict(node_id=node, node_params=params)], start_node_id=node)
    bind(mode=2)
    body = unpack(export_review(db.task_tmpl_dao, tmp_path, pk, "2.1.5")[0])
    assert body["nodes"]["enter"]["binding"]["mode"] == 2
    assert body["template"]["domain"] == "https://learn.example.test/#/login"
    bind(mode=3, unknown_option="do-not-echo")
    db.task_tmpl_dao.update_by_id(pk, {"domain":"https://learn.example.test/?q=do-not-echo"})
    src.with_name("requirements.txt").write_text("sample>=2", encoding="utf8")
    src.write_text("path = '/home/example/do-not-echo'", encoding="utf8")
    with pytest.raises(SubmissionIssues) as exc:
        export_review(db.task_tmpl_dao, tmp_path, pk, "2.1.5")
    invalid = Inventory().scan(threading.Event())[pk]
    assert invalid["status"] == "error" and not invalid["domain"]
    report = str(exc.value)
    assert all(text in report for text in ("进入课程", "mode", "unknown_option", "域名", "requirements", "本机路径"))
    assert "do-not-echo" not in report
