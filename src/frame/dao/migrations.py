"""应用启动时使用同一个写事务建表、升级和记录版本。"""
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from src.frame.common.exceptions import BusinessException


def _backup(path, version):
    folder = path.parent / "backups"
    folder.mkdir(exist_ok=True)
    name = f"{path.stem}-v{version}-{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:8]}.db"
    target = folder / name
    partial = target.with_suffix(".partial")
    # 迁移连接已持有写锁，另开只读连接备份，包含已提交的 WAL。
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source, \
            closing(sqlite3.connect(partial)) as dest:
        source.backup(dest)
        if dest.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise BusinessException("数据库备份校验失败，已停止升级")
    partial.rename(target)
    return target


def _protect_config(conn, logger):
    # 旧版模板配置使用 INSERT OR REPLACE，但关联字段没有唯一索引。
    for table, key in (("tb_task_tmpl_config", "task_tmpl_id"), ("tb_data_dict", "key")):
        older = f"id NOT IN (SELECT MAX(id) FROM {table} GROUP BY {key})"
        if conn.execute(f"SELECT 1 FROM {table} WHERE {older} LIMIT 1").fetchone():
            archive = f"{table}_v0_duplicates"
            conn.execute(f"CREATE TABLE {archive} AS SELECT * FROM {table} WHERE {older}")
            count = conn.execute(f"DELETE FROM {table} WHERE {older}").rowcount
            logger.warning(f"{table} 重复项按最大 ID 保留，其余 {count} 条原始记录归档至 {archive}")
        indexes = conn.execute(f"PRAGMA index_list({table})").fetchall()
        if not any(idx[2] and not idx[4] and
                   [r[2] for r in conn.execute("SELECT * FROM pragma_index_info(?)", (idx[1],))] == [key]
                   for idx in indexes):
            conn.execute(f"CREATE UNIQUE INDEX uq_{table}_{key} ON {table}({key})")

    conn.execute("""
        CREATE TRIGGER protect_template_batches BEFORE DELETE ON tb_task_tmpl
        WHEN EXISTS (SELECT 1 FROM tb_task_batch WHERE task_tmpl_id = OLD.id)
        BEGIN
            SELECT RAISE(ABORT, '模板仍有关联批次，请改为停用模板');
        END
    """)


def _batch_configuration(conn, logger):
    conn.execute("""CREATE TABLE IF NOT EXISTS tb_batch_config_snapshot (
        batch_id INTEGER PRIMARY KEY REFERENCES tb_task_batch(id) ON DELETE CASCADE,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        synced_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS tb_user_preference (
        key TEXT PRIMARY KEY, value TEXT NOT NULL
    )""")


def _workflow_layout(conn, logger):
    conn.execute("""CREATE TABLE IF NOT EXISTS tb_workflow_layout (
        task_tmpl_id INTEGER PRIMARY KEY REFERENCES tb_task_tmpl(id) ON DELETE CASCADE,
        positions TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")


def _release_guard(conn, logger):
    # 通过连接能力检查拦截旧版写入，避免其按实时模板执行快照批次。
    for operation in ("INSERT", "UPDATE", "DELETE"):
        conn.execute(f"""CREATE TRIGGER guard_batch_{operation.lower()} BEFORE {operation} ON tb_task_batch
            WHEN monster_snapshot_writer() <> 1
            BEGIN SELECT RAISE(ABORT, '请使用支持配置快照的新版程序'); END""")


def _crm_versions(conn, logger):
    conn.execute("""CREATE TABLE tb_crm_template_origin (
        template_id INTEGER PRIMARY KEY REFERENCES tb_task_tmpl(id) ON DELETE CASCADE,
        crm_key TEXT NOT NULL, revision TEXT NOT NULL, formal INTEGER NOT NULL
    )""")
    # Legacy editors and quick-create must not overwrite a formal workflow in place.
    conn.execute("""CREATE TRIGGER crm_formal_basic BEFORE UPDATE OF
        name,domain,business_type,project_id,start_mode,login_interval,is_quit_browser_when_finished,start_node_id
        ON tb_task_tmpl WHEN EXISTS(SELECT 1 FROM tb_crm_template_origin WHERE template_id=OLD.id AND formal=1)
        BEGIN SELECT RAISE(ABORT,'请通过任务模板管理编辑正式模板的独立副本'); END""")
    for table in ("tb_task_tmpl_config", "tb_task_tmpl_node_mapping", "tb_workflow_layout"):
        for action in ("INSERT", "UPDATE", "DELETE"):
            ref = "NEW" if action == "INSERT" else "OLD"
            conn.execute(f"""CREATE TRIGGER crm_guard_{table}_{action} BEFORE {action} ON {table}
                WHEN EXISTS(SELECT 1 FROM tb_crm_template_origin o JOIN tb_task_tmpl t ON t.id=o.template_id
                    WHERE o.template_id={ref}.task_tmpl_id AND o.formal=1)
                BEGIN SELECT RAISE(ABORT,'请先编辑独立副本'); END""")
    conn.execute("""CREATE TRIGGER crm_formal_node BEFORE UPDATE ON tb_node
        WHEN EXISTS(SELECT 1 FROM tb_task_tmpl_node_mapping m JOIN tb_crm_template_origin o
        ON m.task_tmpl_id=o.template_id WHERE m.node_id=OLD.id AND o.formal=1)
        BEGIN SELECT RAISE(ABORT,'正式版正在使用此节点，请修改副本节点'); END""")


def _crm_installations(conn, logger):
    conn.execute("""CREATE TABLE tb_crm_installations (
        nonce TEXT PRIMARY KEY, issuer TEXT NOT NULL, delivery_id INTEGER NOT NULL,
        template_id INTEGER UNIQUE REFERENCES tb_task_tmpl(id) ON DELETE SET NULL,
        fingerprint TEXT NOT NULL, spec TEXT NOT NULL, dependencies TEXT NOT NULL,
        state TEXT NOT NULL
    )""")
    conn.execute("""CREATE INDEX ix_crm_installed ON tb_crm_installations(issuer,state)""")
    conn.execute("""CREATE TRIGGER crm_removed_version BEFORE UPDATE OF status ON tb_task_tmpl
        WHEN NEW.status=1 AND EXISTS(SELECT 1 FROM tb_crm_installations WHERE
        template_id=OLD.id AND state='removed')
        BEGIN SELECT RAISE(ABORT,'此版本已卸载，请联系管理员重新下发'); END""")


def _component_versions(conn, logger):
    conn.execute("""CREATE TABLE tb_component_version (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, code TEXT NOT NULL COLLATE NOCASE,
        version TEXT NOT NULL, component_path TEXT NOT NULL UNIQUE, development_path TEXT,
        definition TEXT NOT NULL, digest TEXT NOT NULL, pins TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(code,version))""")
    conn.execute("ALTER TABLE tb_node ADD COLUMN received_definition TEXT")
    conn.execute("CREATE INDEX idx_node_component_path ON tb_node(component_path)")


def _project_metadata(conn, logger):
    conn.execute("ALTER TABLE tb_project ADD COLUMN code TEXT COLLATE NOCASE")
    conn.execute("ALTER TABLE tb_project ADD COLUMN description TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE tb_project ADD COLUMN archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1))")
    conn.execute("CREATE UNIQUE INDEX uq_project_code ON tb_project(code)")
    for action, condition in (("INSERT", ""), ("UPDATE OF project_id", "OLD.project_id <> NEW.project_id AND ")):
        conn.execute(f"""CREATE TRIGGER guard_archived_project_{action.split()[0]}
            BEFORE {action} ON tb_task_tmpl WHEN {condition}
            EXISTS(SELECT 1 FROM tb_project WHERE id=NEW.project_id AND archived=1)
            BEGIN SELECT RAISE(ABORT,'项目已归档，请先启用项目'); END""")


def _node_versions(conn, logger):
    # The original node keeps its primary key and code. Each successor gets a fresh
    # execution ID so existing workflow links and batch snapshots stay unchanged.
    conn.execute("ALTER TABLE tb_node ADD COLUMN series_code TEXT")
    conn.execute("ALTER TABLE tb_node ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
    conn.execute("CREATE UNIQUE INDEX uq_node_revision ON tb_node(COALESCE(series_code,code),revision)")


def _node_fields(conn, logger):
    if "node_fields" not in {row[1] for row in conn.execute("PRAGMA table_info(tb_node)")}:
        conn.execute("ALTER TABLE tb_node ADD COLUMN node_fields TEXT NOT NULL DEFAULT '[]'")


def _component_details(conn, logger):
    conn.execute("""CREATE TABLE tb_component (
        id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL COLLATE NOCASE UNIQUE,
        name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '')""")
    conn.execute("""INSERT INTO tb_component(code,name,description)
        SELECT code,name,json_extract(definition,'$.description') FROM tb_component_version
        WHERE id IN (SELECT MAX(id) FROM tb_component_version GROUP BY code)""")


def _local_template_status(conn, logger):
    # Status 2 still marks withdrawn CRM installations with retained task history.
    conn.execute("""UPDATE tb_task_tmpl AS t SET status=0 WHERE t.status=2
        AND NOT EXISTS (SELECT 1 FROM tb_crm_installations i WHERE i.template_id=t.id)
        AND NOT EXISTS (SELECT 1 FROM tb_crm_template_origin o WHERE o.template_id=t.id AND o.formal=1)""")


def _latest_feedback(conn, logger):
    """每次执行每个任务一行，删除批次时一并回收。只存脱敏账号。"""
    conn.execute("""CREATE TABLE IF NOT EXISTS tb_latest_feedback (
        id INTEGER PRIMARY KEY, batch_no TEXT NOT NULL REFERENCES tb_task_batch(batch_no) ON DELETE CASCADE,
        action_id INTEGER NOT NULL, task_id TEXT NOT NULL UNIQUE, account TEXT NOT NULL,
        execution TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL,
        step TEXT NOT NULL, sampled_at TEXT NOT NULL, revision INTEGER NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_latest_feedback_batch ON tb_latest_feedback(batch_no,action_id,status)")


def _feedback_timing(conn, logger):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(tb_latest_feedback)")}
    if "monitor_started_at" not in columns:
        conn.execute("ALTER TABLE tb_latest_feedback ADD COLUMN monitor_started_at TEXT NOT NULL DEFAULT ''")
    if "timeout_state" not in columns:
        conn.execute("ALTER TABLE tb_latest_feedback ADD COLUMN timeout_state INTEGER NOT NULL DEFAULT 0")


def _component_recycle_bin(conn, logger):
    # 旧表的 UNIQUE(code, version) 也会占用已删除版本号，改为仅约束在用记录。
    conn.execute("""CREATE TABLE component_version_new (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, code TEXT NOT NULL COLLATE NOCASE,
        version TEXT NOT NULL, component_path TEXT NOT NULL UNIQUE, development_path TEXT,
        definition TEXT NOT NULL, digest TEXT NOT NULL, pins TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, deleted_at TEXT,
        purge_pending INTEGER NOT NULL DEFAULT 0 CHECK (purge_pending=0 OR deleted_at IS NOT NULL))""")
    conn.execute("""INSERT INTO component_version_new
        (id,name,code,version,component_path,development_path,definition,digest,pins,created_at)
        SELECT id,name,code,version,component_path,development_path,definition,digest,pins,created_at
        FROM tb_component_version""")
    conn.execute("DROP TABLE tb_component_version")
    conn.execute("ALTER TABLE component_version_new RENAME TO tb_component_version")
    conn.execute("""CREATE UNIQUE INDEX uq_active_component_version
        ON tb_component_version(code, version) WHERE deleted_at IS NULL""")


def _local_rosters(conn, logger):
    conn.execute("""CREATE TABLE tb_local_roster (
        batch_id INTEGER PRIMARY KEY REFERENCES tb_task_batch(id) ON DELETE CASCADE,
        group_no TEXT NOT NULL, ordinal INTEGER NOT NULL, plan TEXT NOT NULL,
        members TEXT NOT NULL, skipped TEXT NOT NULL DEFAULT '[]',
        UNIQUE(group_no, ordinal))""")
    conn.execute("""CREATE TABLE tb_local_attempt (
        batch_id INTEGER NOT NULL REFERENCES tb_local_roster(batch_id) ON DELETE CASCADE,
        action_id INTEGER NOT NULL, sheet_row INTEGER NOT NULL,
        result INTEGER, task_id TEXT, started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, finished_at TIMESTAMP,
        PRIMARY KEY(batch_id, action_id, sheet_row))""")


def _local_dispatch(conn, logger):
    conn.execute("""CREATE TABLE tb_local_dispatch (
        batch_id INTEGER PRIMARY KEY REFERENCES tb_task_batch(id) ON DELETE CASCADE,
        action_id INTEGER NOT NULL, state TEXT NOT NULL, first_dispatch TEXT,
        retry INTEGER NOT NULL DEFAULT 0, previous_action INTEGER, interrupted_at TEXT,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")


def _desktop_receipts(conn, logger):
    conn.execute("""CREATE TABLE tb_queue_recovery (
        interruption TEXT PRIMARY KEY, batch_id INTEGER NOT NULL, action_id INTEGER NOT NULL,
        batch_no TEXT NOT NULL, group_no TEXT NOT NULL, total INTEGER NOT NULL,
        issuer TEXT, state TEXT NOT NULL DEFAULT 'waiting', request_id TEXT,
        dirty INTEGER NOT NULL DEFAULT 1, UNIQUE(batch_id,action_id))""")
    conn.execute("""CREATE TABLE tb_delivery_history (
        issuer TEXT NOT NULL, nonce TEXT NOT NULL, name TEXT NOT NULL, number INTEGER NOT NULL,
        state TEXT NOT NULL, reason TEXT, checked INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(issuer,nonce))""")


def _local_account_history(conn, logger):
    conn.execute("""CREATE TABLE tb_local_account_history (
        id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL REFERENCES tb_local_roster(batch_id) ON DELETE CASCADE,
        action_id INTEGER NOT NULL, sheet_row INTEGER NOT NULL, task_id TEXT NOT NULL UNIQUE,
        started_at TEXT, finished_at TEXT)""")
    conn.execute("CREATE INDEX ix_account_history_batch ON tb_local_account_history(batch_id, action_id)")


MIGRATIONS = (
    _protect_config, _batch_configuration, _workflow_layout, _release_guard, _crm_versions,
    _crm_installations, _component_versions, _project_metadata, _node_versions, _component_details,
    _local_template_status, _node_fields, _latest_feedback, _component_recycle_bin, _local_rosters, _local_dispatch, _desktop_receipts,
    _feedback_timing, _local_account_history,
)


def migrate(conn, schema, logger):
    """调用方负责事务。不要用 executescript，它会提前提交当前事务。"""
    if not conn.in_transaction:
        raise RuntimeError("数据库迁移需要独立写事务")
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    version = 0
    if "tb_schema_version" in tables:
        version = conn.execute("SELECT COALESCE(MAX(version), 0) FROM tb_schema_version").fetchone()[0]
    if version > len(MIGRATIONS):
        raise BusinessException("数据库版本高于当前程序，请使用新版程序")
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    if tables and path and version < len(MIGRATIONS):
        backup = _backup(Path(path), version)
        logger.info(f"升级前数据库已备份到 {backup}")

    statement = ""
    for line in schema.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""
    if statement.strip():
        conn.execute(statement)
    conn.execute("""CREATE TABLE IF NOT EXISTS tb_schema_version (
        version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    for index, step in enumerate(MIGRATIONS[version:], start=version + 1):
        step(conn, logger)
        conn.execute("INSERT INTO tb_schema_version (version) VALUES (?)", (index,))
