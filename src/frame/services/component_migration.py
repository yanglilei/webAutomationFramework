"""Offline migration of local development-file references to component versions."""
from collections import defaultdict
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import sqlite3

from src.frame.common.exceptions import BusinessException
from src.frame.dao.base_db import config_object
from src.frame.dao.db_manager import db
from src.frame.dao.migrations import MIGRATIONS, _backup, migrate
from src.frame.services import component_library as library, snapshot_service as snapshots, template_package as wire
from src.frame.services.template_transfer import _requirements


@dataclass
class Usage:
    kind: str
    native: dict
    previous: dict = field(default_factory=dict)
    binding: dict = field(default_factory=dict)
    shared: dict = field(default_factory=dict)
    overrides: dict = field(default_factory=dict)
    local: dict = field(default_factory=dict)
    node_fields: list = field(default_factory=list)


@dataclass
class Source:
    path: Path
    key: str
    display_name: str
    node_ids: list = field(default_factory=list)
    usages: list = field(default_factory=list)


@dataclass
class Archive:
    source: Source
    definition: dict
    pins: list
    raw: bytes
    path: str | None = None

    def metadata(self):
        return dict(component_definition=json.dumps(self.definition), archive_pins=json.dumps(self.pins),
                    archive_digest=wire.sha(self.raw))


def _source_path(root, raw_path):
    if not raw_path or not str(raw_path).strip():
        raise ValueError("缺少组件路径")
    return (root / raw_path).resolve()


def _native(values, definition):
    defaults = wire.component_defaults(definition)
    login_url = values.get("login_url")
    if "login_url" in defaults and (login_url is None or isinstance(login_url, str) and not login_url.strip()):
        values = {key: value for key, value in values.items() if key != "login_url"}
    return {**defaults, **values}


def _check_usage(spec, usage):
    previous = wire.node_definition(usage.previous, usage.node_fields, usage.kind)
    spec = wire.node_definition(spec, usage.node_fields, usage.kind)
    if wire.canonical(_native(usage.native, spec)) != wire.canonical(_native(usage.native, previous)):
        raise ValueError("存档默认值会改变旧节点的参数")
    fields = {item["key"] for item in spec["fields"]}
    shared = {key: value for key, value in usage.shared.items() if key in fields}
    overrides = {key: value for key, value in usage.overrides.items() if key in fields}
    wire.local_archive_check(spec.get("local_rules", ()), "disable-hot-reload",
                             not (usage.overrides.get("is_support_hot_reload") or
                                  usage.shared.get("is_support_hot_reload")), "存档版本不能启用文件热加载")
    wire.check_component(spec, usage.kind, usage.native, shared)
    wire.check_component(spec, usage.kind, usage.native, usage.binding, overrides)
    wire.check_component(spec, usage.kind, usage.native, usage.binding, usage.local)


def _inferred_fields(usages, kind):
    types = {bool: "switch", int: "integer", float: "decimal", str: "text", list: "array", dict: "object"}
    keys = defaultdict(set)
    previous_fields = {}
    for use in usages:
        for item in use.previous.get("fields", []):
            key = item["key"]
            if key in previous_fields and previous_fields[key] != item:
                raise ValueError("旧组件参数定义不一致，请先登记兼容的组件版本")
            previous_fields[key] = item
        local = {item["key"] for item in use.node_fields}
        for layer in (use.native, use.binding, use.local):
            for key, value in layer.items():
                if key not in wire.PORTABLE | wire.LOCAL | local and key not in previous_fields:
                    keys[key].add(types.get(type(value)))
    fields = list(previous_fields.values())
    for key, kinds in sorted(keys.items()):
        if key in previous_fields:
            continue
        if None in kinds or (len(kinds) > 1 and kinds != {"integer", "decimal"}):
            raise ValueError("旧参数类型不统一或无法存档，请先登记兼容的参数定义")
        fields.append(dict(key=key, label=key, kind="decimal" if "decimal" in kinds else next(iter(kinds))))
    if kind == "login" and "login_url" not in previous_fields:
        urls = [_native(use.native, use.previous).get("login_url") for use in usages]
        if urls and all(isinstance(url, str) and url.strip() for url in urls):
            fields.append(dict(key="login_url", label="登录地址", kind="text", default=min(urls)))
    return fields


def _archive(root, source, rows, mapping, local_rules, allowed):
    if source.path.suffix.lower() != ".py":
        raise ValueError("当前组件存档只支持 Python，请先处理旧组件的文件格式")
    raw = library.inspect_file(source.path, local_rules=local_rules)
    pins = _requirements(source.path)
    if not all(wire.PIN.fullmatch(pin) for pin in pins):
        raise ValueError("组件依赖必须使用明确的 包名==版本号")
    wire.validate_pins(pins)
    library.verify_dependencies(pins)
    kinds = {use.kind for use in source.usages}
    if len(kinds) != 1:
        raise ValueError("同一旧文件使用了不同的节点类型")
    kind = next(iter(kinds))
    digest = wire.sha(raw)
    identifier = mapping.get(source.key)
    same_origin = [row for row in rows if row["development_path"] and
                   _source_path(root, row["development_path"]) == source.path]
    exact = [row for row in rows if row["digest"] == digest and row["pins"] == pins
             and row["definition"]["kind"] == kind]
    compatible = []
    for row in exact:
        if identifier and identifier.casefold() != f"{row['code']}@{row['version']}".casefold():
            continue
        archived_rules = row["definition"].get("local_rules", ())
        if not set(archived_rules) <= allowed:
            continue
        try:
            for use in source.usages:
                _check_usage(row["definition"], use)
            wire.validate_definition(row["definition"], local=True)
            archived = root / row["component_path"]
            if archived.resolve() != archived or not archived.is_relative_to(root / "components" / "versions"):
                raise ValueError("存档位置无效")
            if wire.sha(library.inspect_file(archived, local_rules=archived_rules)) != digest:
                raise ValueError("存档内容已变化")
            library.verify_archive(archived, pins)
        except (ValueError, OSError, TypeError):
            continue
        compatible.append(row)
    preferred = [row for row in compatible if row in same_origin] or compatible
    if len(preferred) == 1:
        row = preferred[0]
        return Archive(source, row["definition"], pins, raw, row["component_path"])
    if len(preferred) > 1:
        raise ValueError("存在多个兼容存档，请在映射文件中指定组件编号@版本")
    if identifier:
        raise ValueError("指定的存档内容、类型、依赖或参数与旧组件不一致")
    if source.path.is_relative_to(root / "components" / "versions"):
        raise ValueError("存档路径已存在，但未找到完整匹配的版本记录")
    codes = {row["code"] for row in same_origin if row["definition"]["kind"] == kind}
    if len(codes) > 1:
        raise ValueError("同一开发文件已登记到多个组件，请先登记并指定目标版本")
    code = next(iter(codes), f"legacy_{source.key[:24]}")
    versions = [tuple(map(int, row["version"].split("."))) for row in rows if row["code"].lower() == code.lower()]
    major, minor, patch = max(versions, default=(1, 0, -1))
    spec = dict(code=code, version=f"{major}.{minor}.{patch + 1}", kind=kind,
                description="从本地节点迁移", change="保留原组件源码", fields=_inferred_fields(source.usages, kind))
    from .feedback_contract import declaration
    spec["feedback"] = declaration(raw) or {"mode": "text"}
    if local_rules:
        spec["local_rules"] = sorted(local_rules)
    library.validate_registration(source.path.stem, raw, pins, spec, source.display_name, local=True)
    for use in source.usages:
        _check_usage(spec, use)
    return Archive(source, spec, pins, raw)


def _review_archive(root, source, rows, mapping, allowed):
    rules = set()
    while True:
        try:
            return _archive(root, source, rows, mapping, rules, allowed)
        except wire.LocalArchiveReviewError as exc:
            if exc.rule not in allowed or exc.rule in rules:
                raise
            rules.add(exc.rule)


def _pending_batches(conn, protected_templates):
    # 重置批次会清空 action_id，动作表仍可用于排除曾提交运行的批次。
    submitted = {int(batch_id) for row in conn.execute("SELECT batch_ids FROM tb_action")
                 for batch_id in row[0].split(",") if batch_id.strip().isdecimal()}
    rows = conn.execute("SELECT * FROM tb_task_batch WHERE execute_status=0 ORDER BY id")
    for row in rows:
        if row["task_tmpl_id"] not in protected_templates and not (row["batch_no"] or "").startswith("CRM-"):
            yield row, row["id"] in submitted or row["action_id"] is not None


def _scan(conn, root, mapping, allowed=()):
    issues, skipped_batches = [], []
    sources, batch_changes = {}, {}
    protected_templates = {row[0] for row in conn.execute("""SELECT template_id FROM tb_crm_template_origin WHERE formal=1
        UNION SELECT template_id FROM tb_crm_installations WHERE template_id IS NOT NULL""")}
    bindings = defaultdict(list)
    for row in conn.execute("""SELECT m.node_id,m.task_tmpl_id,m.node_params,c.task_tmpl_global_config_json
        FROM tb_task_tmpl_node_mapping m LEFT JOIN tb_task_tmpl_config c ON c.task_tmpl_id=m.task_tmpl_id
        ORDER BY m.id"""):
        bindings[row["node_id"]].append(row)
    versions = [dict(row, definition=json.loads(row["definition"]), pins=json.loads(row["pins"]))
                for row in conn.execute("SELECT * FROM tb_component_version WHERE deleted_at IS NULL ORDER BY id")]
    registered = {row["component_path"] for row in versions}

    def source_for(path):
        if path in registered:
            return None
        resolved = _source_path(root, path)
        if resolved not in sources:
            display = resolved.relative_to(root).as_posix() if resolved.is_relative_to(root) else resolved.name
            key = wire.sha(str(resolved.relative_to(root) if resolved.is_relative_to(root) else resolved).encode("utf-8"))
            sources[resolved] = Source(resolved, key, display)
        return sources[resolved]

    for row in conn.execute("SELECT * FROM tb_node ORDER BY id"):
        refs = bindings[row["id"]]
        if any(ref["task_tmpl_id"] in protected_templates for ref in refs):
            if row["component_path"] not in registered and any(ref["task_tmpl_id"] not in protected_templates for ref in refs):
                issues.append(dict(node_id=row["id"], reason="节点同时被 CRM 正式模板和本地模板引用，请先创建独立节点"))
            continue
        try:
            source = source_for(row["component_path"])
            if not source:
                continue
            source.node_ids.append(row["id"])
            native = config_object(row["node_params"], "节点参数")
            previous = config_object(row["received_definition"], "原组件定义")
            fields = wire.read_node_fields(row["node_fields"])
            source.usages.append(Usage(row["type"], native, previous, node_fields=fields))
            for ref in refs:
                source.usages.append(Usage(row["type"], native, previous,
                                           config_object(ref["node_params"], "模板节点参数"),
                                           config_object(ref["task_tmpl_global_config_json"], "模板参数"), node_fields=fields))
        except (BusinessException, ValueError, OSError) as exc:
            issues.append(dict(node_id=row["id"], reason=exc.strerror if isinstance(exc, OSError) else str(exc)))

    for row, submitted in _pending_batches(conn, protected_templates):
        batch_id = row["id"]
        if submitted:
            skipped_batches.append(batch_id)
            continue
        try:
            snapshot = snapshots.read(conn, row)
            legacy = snapshot is None
            if legacy:
                _, snapshot = snapshots.sync_preview(conn, dict(row))
            paths = {}
            for node in snapshot["task_nodes"]:
                source = source_for(node["component_path"])
                if not source:
                    continue
                node_id = str(node["node_id"])
                paths[node_id] = source.path
                base = snapshot["base_nodes"][node_id]
                source.usages.append(Usage(node["type"], base["native"],
                                           config_object(node.get("component_definition"), "原组件定义"), base["binding"],
                                           snapshot["base_template"], snapshot["overrides"],
                                           snapshot["node_overrides"].get(node_id, {}),
                                           wire.read_node_fields(node.get("node_fields", []))))
            if paths or legacy:
                batch_changes[batch_id] = (snapshot, paths)
        except (BusinessException, ValueError, TypeError, KeyError, OSError):
            issues.append(dict(batch_id=batch_id, reason="批次快照或旧版配置无法校验，请先在小怪兽中核对该批次"))

    archives = {}
    for path, source in sources.items():
        if not source.usages:
            continue  # 已在节点或批次预览中记录错误。
        try:
            archives[path] = _review_archive(root, source, versions, mapping, allowed)
        except (BusinessException, ValueError, TypeError, OSError) as exc:
            issue = dict(source=source.display_name, source_key=source.key, node_ids=source.node_ids,
                         reason=exc.strerror if isinstance(exc, OSError) else str(exc))
            if isinstance(exc, wire.LocalArchiveReviewError):
                issue["local_rule"] = exc.rule
            issues.append(issue)
    for batch_id, (snapshot, paths) in batch_changes.items():
        if paths and all(path in archives for path in paths.values()):
            updated = _replace_snapshot(snapshot, paths, archives, preview=True)
            try:
                resolved = snapshots.with_overrides(updated, updated["overrides"], updated["node_overrides"])
                if any(wire.canonical(old["node_params"]) != wire.canonical(new["node_params"])
                       for old, new in zip(snapshot["task_nodes"], resolved["task_nodes"]) if str(old["node_id"]) in paths):
                    raise ValueError("存档参数与原快照不一致")
            except (BusinessException, ValueError, TypeError, KeyError):
                issues.append(dict(batch_id=batch_id, reason="切换存档会改变批次参数或使其无效，请先核对覆盖值"))
    return archives, batch_changes, issues, skipped_batches


def _replace_snapshot(snapshot, paths, archives, *, preview=False):
    updated = deepcopy(snapshot)
    for node in updated["task_nodes"]:
        path = paths.get(str(node["node_id"]))
        if path:
            archive = archives[path]
            node.update(archive.metadata())
            if not preview:
                node["component_path"] = archive.path
    return updated


def _prepare(conn, root, mapping, allowed):
    archives, batches, issues, skipped = _scan(conn, root, mapping, allowed)
    items = [dict(source=archive.source.display_name, source_key=archive.source.key,
                  code=archive.definition["code"], version=archive.definition["version"],
                  action="复用" if archive.path else "登记", node_ids=archive.source.node_ids,
                  local_rules=archive.definition.get("local_rules", []),
                  batch_ids=[batch_id for batch_id, (_, paths) in batches.items() if archive.source.path in paths.values()])
             for archive in archives.values()]
    # 预览标识包含将写入的内容，执行时在写事务内重扫。
    state = [str(root), sorted(allowed), items,
             [(a.path, a.metadata(), [vars(u) for u in a.source.usages]) for a in archives.values()],
             [(n, snapshot, {key: str(path) for key, path in paths.items()})
              for n, (snapshot, paths) in batches.items()], skipped]
    report = dict(plan_id=wire.sha(wire.canonical(state)), components=items, batch_ids=list(batches),
                  previously_submitted_batch_ids=skipped, issues=issues)
    return report, archives, batches


def _schema_version(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='tb_schema_version' AND type='table'").fetchone():
        return 0
    return conn.execute("SELECT COALESCE(MAX(version),0) FROM tb_schema_version").fetchone()[0]


def _connection(conn):
    conn.row_factory = sqlite3.Row
    conn.create_function("monster_snapshot_writer", 0, lambda: 1)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _upgrade(conn):
    if _schema_version(conn) != len(MIGRATIONS):
        migrate(conn, db.get_init_sql(), logging.getLogger(__name__))


def _require_local_database(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"tb_node", "tb_task_tmpl", "tb_task_batch"} <= tables:
        raise ValueError("目标数据库缺少小怪兽本地配置表")


def _save_backup(database, archives):
    backup = _backup(database, len(MIGRATIONS))
    folder = backup.with_suffix(".components")
    folder.mkdir()
    for archive in archives.values():
        entry = folder / archive.source.key
        entry.mkdir()
        (entry / "source.py").write_bytes(archive.raw)
        req = archive.source.path.with_name("requirements.txt")
        if req.is_file():
            (entry / "requirements.txt").write_bytes(req.read_bytes())
    return backup, folder


def _apply(conn, root, archives, batches, created):
    for archive in archives.values():
        source = archive.source
        if not archive.path:
            provenance = (source.path.relative_to(root).as_posix() if source.path.is_relative_to(root)
                          else str(source.path))
            _, archive.path = library.write_archive(conn, root, source.path.stem, archive.raw, archive.pins,
                                                    archive.definition, provenance, created_folders=created)
        conn.executemany("UPDATE tb_node SET component_path=? WHERE id=?",
                         ((archive.path, node_id) for node_id in source.node_ids))
    for batch_id, (snapshot, paths) in batches.items():
        updated = _replace_snapshot(snapshot, paths, archives)
        conn.execute("""INSERT INTO tb_batch_config_snapshot(batch_id,payload) VALUES (?,?)
            ON CONFLICT(batch_id) DO UPDATE SET payload=excluded.payload""",
                     (batch_id, json.dumps(updated, ensure_ascii=False, allow_nan=False)))


def migrate_references(root, *, expected_plan=None, mapping=None, local_rules=()):
    root = Path(root).resolve(strict=True)
    database = root / "data" / "frame_config.db"
    if not database.is_file() or database.resolve() != database:
        raise ValueError("目标目录缺少有效的 data/frame_config.db")
    mapping = mapping or {}
    allowed = set(local_rules)
    if not allowed <= wire.LOCAL_ARCHIVE_RULES:
        raise ValueError("存在未知的本机存档校验规则")
    uri = database.as_uri()
    if expected_plan is None:
        with closing(_connection(sqlite3.connect(uri + "?mode=ro", uri=True))) as conn:
            _require_local_database(conn)
            if _schema_version(conn) == len(MIGRATIONS):
                conn.execute("BEGIN")
                return _prepare(conn, root, mapping, allowed)[0]
            with closing(_connection(sqlite3.connect(":memory:"))) as copy:
                conn.backup(copy)
                copy.execute("BEGIN IMMEDIATE")
                _upgrade(copy)
                return _prepare(copy, root, mapping, allowed)[0]

    created = []
    with closing(_connection(sqlite3.connect(uri + "?mode=rw", uri=True))) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _require_local_database(conn)
            old_version = _schema_version(conn)
            _upgrade(conn)
            report, archives, batches = _prepare(conn, root, mapping, allowed)
            if report["issues"] or report["plan_id"] != expected_plan:
                raise ValueError("预览有待处理项或目标已变化，请重新预览")
            if archives or batches or old_version != len(MIGRATIONS):
                backup, folder = _save_backup(database, archives)
                _apply(conn, root, archives, batches, created)
                report.update(backup=str(backup), backup_components=str(folder))
            conn.commit()
        except BaseException:
            conn.rollback()
            has_archives = conn.execute("SELECT 1 FROM sqlite_master WHERE name='tb_component_version'").fetchone()
            for folder in reversed(created):
                relative = (folder / "component.py").relative_to(root).as_posix()
                if has_archives and conn.execute("SELECT 1 FROM tb_component_version WHERE component_path=?", (relative,)).fetchone():
                    continue
                for name in ("component.py", "requirements.txt"):
                    (folder / name).unlink(missing_ok=True)
                folder.rmdir()
            raise
        return report
