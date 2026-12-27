"""A2 device-side checks with an isolated local database and no CRM credentials."""
import threading

import pytest

from src.frame.dao import base_db
from src.frame.dao.db_manager import db
from src.frame.services.crm_inventory import Inventory
from src.utils.sys_path_utils import SysPathUtils


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(base_db, "DB_FILE_PATH", str(tmp_path / "inventory.db"))
    monkeypatch.setattr(SysPathUtils, "get_root_dir", classmethod(lambda cls: str(tmp_path)))
    db.init_database()
    return db.project_dao.add_one({"name": "测试项目", "remark": ""})


def test_no_selection_needed(local, tmp_path):
    service, stop = Inventory(), threading.Event()
    assert not hasattr(service, "sync") and not hasattr(service, "match_registered")
    def sync():
        return service.scan(stop)
    assert sync() == {}
    def add(name):
        return db.task_tmpl_dao.add_one(dict(name=name, domain="测试域名", project_id=local,
                                            business_type="full", login_interval=0))
    active, broken, disabled, archived, draft = [add(name) for name in ("学习", "异常", "停用", "归档", "草稿")]
    db.task_tmpl_dao.update_by_id(disabled, {"status": 0})
    with db.get_db_connection(write=True) as conn:
        conn.execute("""INSERT INTO tb_crm_installations VALUES
            ('withdrawn', 'mock', 1, ?, 'digest', '{}', '[]', 'removed')""", (archived,))
        conn.execute("UPDATE tb_task_tmpl SET status=2 WHERE id=?", (archived,))
    folder = tmp_path / "components"
    folder.mkdir()
    plugin = folder / "test.py"
    plugin.write_text("raise RuntimeError('inventory must never execute source')", encoding="utf8")
    for pk, filename in ((active, "test.py"), (broken, "missing.py")):
        node = db.node_dao.add_one(dict(code=str(pk), name="节点", type="monitor",
            component_path="components/" + filename, node_params=dict(course_limit=2)))
        db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(pk, [dict(node_id=node)], start_node_id=node)
    rows = sync()
    assert [r["status"] for r in rows.values()] == ["active", "error", "disabled", "archived", "draft"]
    assert rows[active]["operation"] == "learning"
    db.task_tmpl_dao.update_by_id(active, {"name": "重命名"})
    assert sync()[active]["display_name"] == "重命名"
    before = sync()[active]["revision"]
    plugin.write_text("# changed content", encoding="utf8")
    assert sync()[active]["revision"] != before
    db.task_tmpl_dao.delete_by_id(active)
    assert active not in sync()


def test_large_scan_and_offline_deletion(local):
    inventory, stop = Inventory(), threading.Event()
    with db.task_tmpl_dao.get_db_connection(write=True) as conn:
        conn.executemany("""INSERT INTO tb_task_tmpl(project_id,name,business_type,domain,login_interval,status)
                        VALUES (?,?,'learning','example',0,0)""", [(local, f"课程 {i}") for i in range(2500)])
    assert len(inventory.scan(stop)) == 2500
    db.task_tmpl_dao.delete_by_id(10)
    rows = inventory.scan(stop)
    assert 10 not in rows and len(rows) == 2499
