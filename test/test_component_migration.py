import json
from pathlib import Path
import subprocess
import sys

import pytest

from src.frame.dao import base_db
from src.frame.dao.db_manager import db
from src.frame.services import component_library, component_migration, snapshot_service, template_package, template_transfer
from src.frame.services.batch_service import BatchService


@pytest.fixture
def installation(tmp_path, monkeypatch, request):
    monkeypatch.setattr(base_db, "DB_FILE_PATH", str(tmp_path / "data" / "frame_config.db"))
    monkeypatch.setattr(component_library, "root", lambda: tmp_path)
    from src.frame.dao import migrations
    from unittest.mock import patch
    # 用真实的历史迁移链建库，不能仅回退版本号而遗留新表。
    with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:getattr(request, "param", None)]):
        db.init_database()
    project = db.project_dao.add_one({"name": "迁移测试项目"})
    (tmp_path / "components").mkdir()
    return tmp_path, project


def node(root, name, *, filename="dev.py", kind="monitor", params=None, source=b"# test plugin"):
    path = root / "components" / filename
    if not path.exists():
        path.write_bytes(source)
    return db.node_dao.add_one(dict(code=name, name=name, type=kind, component_path=f"components/{filename}",
                                    node_params=params or {}))


def template(project, start, *, name="模板", following=None):
    pk = db.task_tmpl_dao.add_one(dict(project_id=project, name=name, domain="mock", business_type="learning",
                                      login_interval=0))
    nodes = [dict(node_id=start, next_node_id=following)]
    if following:
        nodes.append(dict(node_id=following, pre_node_id=start))
    db.task_tmpl_node_mapping_dao.update_by_task_tmpl_id(pk, nodes, start_node_id=start)
    return pk


def payloads():
    with db.get_db_connection() as conn:
        return dict(conn.execute("SELECT batch_id,payload FROM tb_batch_config_snapshot"))


def test_migrate_history_and_pending_batches_only(installation):
    root, project = installation
    first = node(root, "first", params={"lesson": 1})
    second = node(root, "second", params={"lesson": 3})
    remote = node(root, "remote", filename="remote.py")
    old_template = template(project, first, following=second)
    revision = db.node_dao.save_revision(first, {"node_params": {"lesson": 2}})
    managed_template = template(project, remote, name="正式模板")
    node(root, "register", filename="another.py", source=b"# another plugin")
    spec = dict(code="existing", version="1.0.0", kind="monitor", description="", change="",
                fields=[dict(key="lesson", label="课程", kind="integer")])
    component_library.register("现有组件", b"# test plugin", [], spec, "components/dev.py")
    service = BatchService()
    pending = service.create(old_template, 0, {}, node_overrides={first: {"lesson": 4}})
    finished = service.create(old_template, 0, {})
    reset = service.create(old_template, 0, {})
    formal = service.create(managed_template, 0, {})
    with db.get_db_connection(write=True) as conn:
        conn.execute("UPDATE tb_task_batch SET execute_status=2 WHERE id=?", (finished,))
        conn.execute("INSERT INTO tb_action(batch_ids) VALUES (?)", (str(reset),))
        conn.execute("INSERT INTO tb_crm_template_origin VALUES(?, 'key', 'revision', 1)", (managed_template,))
    original = payloads()

    report = component_migration.migrate_references(root)
    assert report["issues"] == []
    assert report["batch_ids"] == [pending]
    assert report["previously_submitted_batch_ids"] == [reset]
    assert {item["action"] for item in report["components"]} == {"复用", "登记"}
    assert payloads() == original
    assert not (root / "data" / "backups").exists()

    result = component_migration.migrate_references(root, expected_plan=report["plan_id"])
    assert Path(result["backup"]).is_file()
    assert Path(result["backup_components"]).is_dir()
    current_versions = component_library.versions()
    assert len(current_versions) == 2
    existing = next(row["component_path"] for row in current_versions if row["code"] == "existing")
    for node_id in (first, revision, second):
        assert db.node_dao.get_by_id(node_id)["component_path"] == existing
    assert db.node_dao.get_by_id(revision)["series_code"] == "first"
    assert db.node_dao.get_by_id(remote)["component_path"] == "components/remote.py"
    assert (root / "components" / "dev.py").is_file()
    after = payloads()
    for batch in (finished, reset, formal):
        assert after[batch] == original[batch]
    before_snapshot = json.loads(original[pending])
    after_snapshot = json.loads(after[pending])
    snapshot_service.validate(after_snapshot, old_template)
    for before, after_node in zip(before_snapshot["task_nodes"], after_snapshot["task_nodes"], strict=True):
        assert after_node["component_path"] == existing
        assert after_node["archive_digest"]
        for field in ("component_path", "component_definition", "archive_digest", "archive_pins"):
            after_node[field] = before.get(field)
    assert after_snapshot == before_snapshot
    remaining = component_migration.migrate_references(root)
    assert remaining["components"] == remaining["batch_ids"] == remaining["issues"] == []
    assert "backup" not in component_migration.migrate_references(root, expected_plan=remaining["plan_id"])


@pytest.mark.parametrize("installation", [9], indirect=True)
def test_cli_previews_legacy_schema_and_rejects_stale_plan(installation):
    root, _ = installation
    node_id = node(root, "legacy")
    script = Path(__file__).resolve().parents[1] / "migrate_component_references.py"
    args = [sys.executable, "-X", "utf8", str(script), "--root", str(root)]
    preview = subprocess.run(args, cwd=root, capture_output=True, encoding="utf-8", check=True)
    plan = json.loads(preview.stdout)["plan_id"]
    with db.get_db_connection() as conn:
        assert conn.execute("SELECT MAX(version) FROM tb_schema_version").fetchone()[0] == 9
    assert not (root / "data" / "backups").exists()
    source = root / "components" / "dev.py"
    source.write_bytes(b"# changed source")
    stale = subprocess.run([*args, "--apply", plan], cwd=root, capture_output=True, encoding="utf-8")
    assert stale.returncode == 2, stale.stderr
    assert "目标已变化" in stale.stderr
    assert not (root / "components" / "versions").exists()
    second_preview = subprocess.run(args, cwd=root, capture_output=True, encoding="utf-8", check=True)
    plan = json.loads(second_preview.stdout)["plan_id"]
    applied = subprocess.run([*args, "--apply", plan], cwd=root, capture_output=True, encoding="utf-8", check=True)
    assert json.loads(applied.stdout)["components"][0]["node_ids"] == [node_id]
    assert db.node_dao.get_by_id(node_id)["component_path"].startswith("components/versions/")


def test_migration_blocks_missing_files_and_rolls_back_interrupted_apply(installation, monkeypatch):
    root, project = installation
    node_id = node(root, "legacy")
    batch = BatchService().create(template(project, node_id), 0, {})
    source = root / "components" / "dev.py"
    source.rename(source.with_suffix(".missing"))
    report = component_migration.migrate_references(root)
    assert report["issues"][0]["node_ids"] == [node_id]
    with pytest.raises(ValueError, match="待处理项"):
        component_migration.migrate_references(root, expected_plan=report["plan_id"])
    source.with_suffix(".missing").rename(source)
    plan = component_migration.migrate_references(root)["plan_id"]
    before = payloads()[batch]
    apply = component_migration._apply

    def interrupted(*args):
        apply(*args)
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(component_migration, "_apply", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            component_migration.migrate_references(root, expected_plan=plan)
    assert payloads()[batch] == before
    assert not list((root / "components" / "versions").rglob("component.py"))
    assert not component_library.versions()
    assert component_migration.migrate_references(root, expected_plan=plan)["batch_ids"] == [batch]


def test_local_migration_rules_are_opt_in_and_versions_cannot_be_exported(installation):
    root, project = installation
    params = {
        "file_dir": r"C:\local-fixture\courses",
        "course_info": {"甲、乙": ["https://example.org/course"]},
        "is_support_hot_reload": True,
    }
    source = b'authorization = "Bearer test-fixture"\n' + br'path = r"C:\test-fixture"' + b"\n"
    node_id = node(root, "local", params=params, source=source)
    template_id = template(project, node_id)
    batch = BatchService().create(template_id, 0, {})
    plain = component_migration.migrate_references(root)
    assert plain["issues"][0]["local_rule"] == "source-credentials"
    only_paths = component_migration.migrate_references(root, local_rules={"source-paths"})
    assert only_paths["issues"][0]["local_rule"] == "source-credentials"

    rules = template_package.LOCAL_ARCHIVE_RULES
    plan = component_migration.migrate_references(root, local_rules=rules)
    assert plan["issues"] == []
    assert set(plan["components"][0]["local_rules"]) == rules
    with pytest.raises(ValueError, match="重新预览"):
        component_migration.migrate_references(root, expected_plan=plan["plan_id"])
    component_migration.migrate_references(root, expected_plan=plan["plan_id"], local_rules=rules)

    version, = component_library.versions()
    assert version["component_path"].startswith("components/versions/_local/")
    assert set(version["definition"]["local_rules"]) == rules
    saved = json.loads(payloads()[batch])
    assert saved["task_nodes"][0]["node_params"] == params
    assert db.node_dao.get_by_id(node_id)["node_params"] == params
    with pytest.raises(ValueError, match="仅本机"):
        component_library.package(version)
    with pytest.raises(ValueError, match="仅本机"):
        template_transfer.export_review(db.task_tmpl_dao, root, template_id, "2.1.0")
    empty = component_migration.migrate_references(root)
    assert empty["components"] == empty["issues"] == empty["batch_ids"] == []
