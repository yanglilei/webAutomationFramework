"""Release upgrade and rollback guards; all writes target temporary SQLite files."""
from contextlib import closing
import asyncio
import sqlite3
from unittest.mock import Mock,patch
import pytest

with patch.object(sqlite3,"connect",side_effect=AssertionError("导入不得连接业务库")):
    from src.frame.dao import base_db,migrations
    from src.frame.dao.db_manager import db
    from src.frame.services.batch_service import BatchService
    from src.frame.dto.driver_config import DriverConfigFormatter
    from src.frame.common.playwright_driver_manager import WebDriverManager


@pytest.mark.parametrize("previous_version", [3, 4, 5, 6, 7, 8])
def test_previous_version_upgrade_guard_and_backup(tmp_path,monkeypatch,previous_version):
    target=tmp_path/"upgrade.db"
    monkeypatch.setattr(base_db,"DB_FILE_PATH",str(target))
    current=migrations.MIGRATIONS
    with patch.object(migrations,"MIGRATIONS",current[:previous_version]):
        db.init_database()
    p=db.project_dao.add_one({"name":"P","remark":""})
    t=db.task_tmpl_dao.add_one(dict(project_id=p,domain="local",name="T",business_type="learning",login_interval=0))
    n=db.node_dao.add_one(dict(code="a",name="A",component_path="local",type="login"))
    db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(t,[{"node_id":n}],start_node_id=n)
    batch_id=BatchService().create(t,0,{})
    db.init_database()
    with closing(sqlite3.connect(target)) as old:
        assert old.execute("SELECT execute_status FROM tb_task_batch WHERE id=?",(batch_id,)).fetchone()[0]==0
        with pytest.raises(sqlite3.OperationalError,match="monster_snapshot_writer"):
            old.execute("UPDATE tb_task_batch SET action_id=99 WHERE id=?",(batch_id,))
        with pytest.raises(sqlite3.OperationalError,match="monster_snapshot_writer"):
            old.execute("DELETE FROM tb_task_batch WHERE id=?",(batch_id,))
    db.task_batch_dao.update_by_id(batch_id,{"priority":6})
    assert db.task_batch_dao.get_by_id(batch_id)["priority"]==6
    backup,=sorted((tmp_path/"backups").glob("*.db"))
    with closing(sqlite3.connect(backup)) as old:
        assert old.execute("SELECT MAX(version) FROM tb_schema_version").fetchone()[0]==previous_version
        assert old.execute("SELECT COUNT(*) FROM tb_batch_config_snapshot").fetchone()[0]==1
        names = {row[0] for row in old.execute("SELECT name FROM sqlite_master")}
        assert ("guard_batch_update" in names) == (previous_version >= 4)
        assert ("tb_crm_template_origin" in names) == (previous_version >= 5)
        assert ("tb_crm_installations" in names) == (previous_version >= 6)
        assert ("tb_component_version" in names) == (previous_version >= 7)


def test_upgrade_converts_only_local_archived_templates(tmp_path, monkeypatch):
    from src.frame.services.template_service import TemplateService

    target = tmp_path / "template-status.db"
    monkeypatch.setattr(base_db, "DB_FILE_PATH", str(target))
    with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:10]):
        db.init_database()
    project = db.project_dao.add_one({"name": "项目"})
    local, copied, managed, withdrawn, enabled = [
        db.task_tmpl_dao.add_one(dict(project_id=project, name=name, domain="local",
                                     business_type="learning", login_interval=0))
        for name in ("模板", "本地副本", "历史关联", "已撤回", "启用")
    ]
    node = db.node_dao.add_one(dict(code="start", name="起点", component_path="local", type="login"))
    db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(local, [{"node_id": node}], start_node_id=node)
    batch = BatchService().create(local, 0, {})
    with db.get_db_connection(write=True) as conn:
        conn.executemany("INSERT INTO tb_crm_template_origin VALUES (?, ?, '1', ?)",
                         [(copied, "copy", 0), (managed, "formal", 1)])
        conn.execute("""INSERT INTO tb_crm_installations VALUES
            ('withdrawn', 'mock', 1, ?, 'digest', '{}', '[]', 'removed')""", (withdrawn,))
        conn.executemany("UPDATE tb_task_tmpl SET status=2 WHERE id=?",
                         [(pk,) for pk in (local, copied, managed, withdrawn)])
        conn.execute("INSERT INTO tb_user_preference VALUES (?, '1')", (f"favorite:{copied}",))

    db.init_database()
    with db.get_db_connection() as conn:
        statuses = dict(conn.execute("SELECT id,status FROM tb_task_tmpl"))
        assert statuses == {local: 0, copied: 0, managed: 2, withdrawn: 2, enabled: 1}
        assert conn.execute("SELECT task_tmpl_id FROM tb_task_batch WHERE id=?", (batch,)).fetchone()[0] == local
        assert conn.execute("SELECT COUNT(*) FROM tb_batch_config_snapshot").fetchone()[0] == 1
    rows, total = TemplateService().list({"status": 0}, source="local")
    assert total == 2 and [row["id"] for row in rows] == [copied, local]
    backup, = (tmp_path / "backups").glob("*.db")
    with closing(sqlite3.connect(backup)) as old:
        assert old.execute("SELECT status FROM tb_task_tmpl WHERE id=?", (local,)).fetchone()[0] == 2


def test_browser_context_options_are_mutually_exclusive():
    manager=WebDriverManager(Mock())
    manager.get_screen_resolution=Mock(return_value=(1280,720))
    headless=asyncio.run(manager._set_context_options(DriverConfigFormatter.format({"headless_mode":"1"})))
    assert headless["viewport"]=={"width":1280,"height":720}
    assert not headless.get("no_viewport")
    headed=asyncio.run(manager._set_context_options(DriverConfigFormatter.format({"headless_mode":"0"})))
    assert headed["no_viewport"] is True and "viewport" not in headed
