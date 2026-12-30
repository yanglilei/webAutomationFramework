"""Local independent component archives. Never import a development or package file here."""
import json
import re
from datetime import datetime
from importlib import metadata
from pathlib import Path, PureWindowsPath

from src.frame.common.exceptions import BusinessException
from src.frame.dao.base_db import config_object
from src.frame.dao.db_manager import db
from src.frame.services import template_package as wire
from src.utils.sys_path_utils import SysPathUtils


def root():
    return Path(SysPathUtils.get_root_dir()).resolve()


def inspect_file(path, *, local_rules=()):
    path = Path(path)
    if path.stat().st_size > 2*1024**2:
        raise ValueError("组件文件不能超过 2 MiB")
    data = path.read_bytes()
    wire.review_source(data, local_rules=local_rules)
    return data


_MANAGED_FOLDERS = {"versions", "crm_delivery", "crm_copies", "crm_updates", "crm_installed"}


def is_development_file(path: str | Path, *, base: Path | None = None) -> bool:
    """组件库和运行时共用同一边界。快照可存相对路径，加载后通常是绝对路径。"""
    base = base or root()
    folder = base / "components"
    source = base / path
    if source.suffix.lower() != ".py" or source.name.lower() == "__init__.py":
        return False
    # 原始路径和解析后的目标都要检查，避免把存档、CRM 副本或目录外的链接当作开发源码。
    for candidate in (source, source.resolve()):
        if not candidate.is_relative_to(folder):
            return False
        parts = candidate.relative_to(folder).parts
        if not parts or parts[0].lower() in _MANAGED_FOLDERS:
            return False
    return True


def development_files():
    base = root()
    for path in (base/"components").rglob("*.py"):
        if is_development_file(path, base=base):
            yield path.relative_to(base).as_posix()


def legacy_files():
    """Show unmanaged development files and their references, without importing source."""
    base = root()
    paths = {path: set() for path in development_files()}
    with db.node_dao.get_db_connection() as conn:
        rows = conn.execute("""SELECT component_path, id FROM tb_node
            WHERE component_path LIKE '%.py'""")
        for row in rows:
            path = (base / row["component_path"]).resolve()
            if path.is_relative_to(base):
                key = path.relative_to(base).as_posix()
                if key in paths:
                    paths[key].add(row["id"])
        for row in conn.execute("SELECT development_path FROM tb_component_version WHERE development_path IS NOT NULL"):
            paths.pop(row[0], None)
    return sorted(paths.items(), key=lambda item: (-len(item[1]), item[0]))


def verify_archive(path, pins):
    file = Path(path).with_name("requirements.txt")
    if file.resolve() != file or not file.is_file() or file.stat().st_size > 65536 or file.read_bytes() != "\n".join(pins).encode("ascii"):
        raise ValueError("存档依赖文件已变化，请核对组件版本")
    verify_dependencies(pins)


def verify_dependencies(pins):
    for pin in pins:
        name, expected = pin.split("==")
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            installed = None
        if installed != expected:
            raise ValueError(f"本机缺少依赖或版本不符 {pin}")


def create_archive_folder(conn, base: Path, code: str, version: str, *, local=False) -> Path:
    code = code.lower()
    folder_name = code
    if code.endswith("."):
        folder_name += "~"
    if PureWindowsPath(folder_name).is_reserved():
        folder_name = "~" + folder_name

    archive_root = base / "components" / "versions"
    if local:
        archive_root = archive_root / "_local"
    longest = archive_root / folder_name / (version + "-00000000") / "requirements.txt"
    overflow = len(str(longest).encode("utf-16-le")) // 2 - 247
    if overflow > 0:
        prefix_length = len(folder_name) - overflow - 9
        if prefix_length < 1:
            raise ValueError("小怪兽目录路径过长，无法存档组件")
        folder_name = folder_name[:prefix_length] + "~" + wire.sha(code.encode("ascii"))[:8]

    parent = archive_root / folder_name
    if parent.resolve() != parent:
        raise ValueError("组件存档目录不能通过链接重定向")
    parent.mkdir(parents=True, exist_ok=True)
    sequence = 1
    while True:
        folder = parent / (version if sequence == 1 else f"{version}-{sequence}")
        # 回收站中的存档可能丢失或清理中断，不能让新版本复用仍被登记的路径。
        relative = (folder / "component.py").relative_to(base).as_posix()
        if conn.execute("SELECT 1 FROM tb_component_version WHERE component_path=?", (relative,)).fetchone():
            sequence += 1
            continue
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            sequence += 1


def register(name, raw, pins, definition, development_path=None, *, local=False):
    """本机登记新源码时自动写入纯文本标记，组件作者无需填写反馈字段。

    旧声明只做静态解析。导入归档时保留包内定义，不能改变已发布版本的摘要。
    """
    from .feedback_contract import declaration
    feedback = declaration(raw)
    if feedback is not None or development_path:
        definition = dict(definition, feedback=feedback or {"mode":"text"})
    pins = sorted(set(pins))
    validate_registration(name, raw, pins, definition, development_path, local=local)
    with db.node_dao.get_db_connection(write=True) as conn:
        pk, _ = write_archive(conn, root(), name, raw, pins, definition, development_path)
    return pk


def validate_registration(name, raw, pins, definition, development_path, *, local=False):
    wire.validate_component_registration(name, raw, pins, definition, local=local)


def write_archive(conn, base, name, raw, pins, definition, development_path, *, created_folders=None):
    """Write a validated version within the caller's transaction."""
    if conn.execute("SELECT id FROM tb_component_version WHERE code=? AND version=? AND deleted_at IS NULL",
                    (definition["code"], definition["version"])).fetchone():
        raise ValueError("组件编号和版本已存在，请更换版本号")
    folder = create_archive_folder(conn, base, definition["code"], definition["version"],
                                   local=bool(definition.get("local_rules")))
    if created_folders is not None:
        created_folders.append(folder)
    path = (folder / "component.py").relative_to(base).as_posix()
    conn.execute("""INSERT INTO tb_component(code,name,description) VALUES (?,?,?)
        ON CONFLICT(code) DO NOTHING""", (definition["code"], name, definition["description"]))
    pk = conn.execute("""INSERT INTO tb_component_version
        (name,code,version,component_path,development_path,definition,digest,pins)
        VALUES (?,?,?,?,?,?,?,?)""", (name, definition["code"], definition["version"], path,
        development_path, json.dumps(definition), wire.sha(raw), json.dumps(pins))).lastrowid
    with (folder/"component.py").open("xb") as stream:
        stream.write(raw)
    with (folder/"requirements.txt").open("xb") as stream:
        stream.write("\n".join(pins).encode("ascii"))
    return pk, path


_BATCH_COMPONENT_PATHS = """
    SELECT b.batch_id, json_extract(item.value,'$.component_path') AS archive_path
    FROM tb_batch_config_snapshot b CROSS JOIN json_each(b.payload,'$.task_nodes') item
"""


def batch_references(version_id):
    """只读取批次标识与展示字段，同一批次的多个节点只计一次。"""
    with db.node_dao.get_db_connection() as conn:
        rows = conn.execute(f"""SELECT b.id, b.batch_no, b.execute_status, b.project_name, b.task_tmpl_name
            FROM tb_task_batch b WHERE b.id IN (
                SELECT s.batch_id FROM ({_BATCH_COMPONENT_PATHS}) s
                JOIN tb_component_version v ON v.component_path=s.archive_path WHERE v.id=?
            ) ORDER BY b.id DESC""", (version_id,))
        return [dict(row) for row in rows]


def versions(query="", project="", *, kind: str | None = None, deleted=False, include_snapshots=False):
    # 节点选择器无需解析历史快照，管理页按路径一次汇总批次引用。
    snapshots = "0"
    join = ""
    if include_snapshots:
        snapshots = "COALESCE(s.batches, 0)"
        join = f"""LEFT JOIN (
            SELECT archive_path, COUNT(DISTINCT batch_id) AS batches
            FROM ({_BATCH_COMPONENT_PATHS}) GROUP BY archive_path
        ) s ON s.archive_path=v.component_path"""
    sql = f"""SELECT v.*, c.id AS component_id, c.name AS component_name, c.description AS component_description,
        COUNT(DISTINCT n.id) AS nodes, COUNT(DISTINCT t.id) AS templates, {snapshots} AS batches
        FROM tb_component_version v JOIN tb_component c ON c.code=v.code
        {join}
        LEFT JOIN tb_node n ON n.component_path=v.component_path
        LEFT JOIN tb_task_tmpl_node_mapping m ON n.id=m.node_id
        LEFT JOIN tb_task_tmpl t ON t.id=m.task_tmpl_id
        LEFT JOIN tb_project p ON p.id=t.project_id
        WHERE (v.deleted_at IS NOT NULL)=? AND (c.name LIKE ? OR c.code LIKE ? OR v.version LIKE ?)"""
    args = [deleted, f"%{query}%", f"%{query}%", f"%{query}%"]
    if project:
        sql += " AND p.name LIKE ?"
        args.append(f"%{project}%")
    if kind:
        sql += " AND json_extract(v.definition,'$.kind')=?"
        args.append(kind)
    with db.node_dao.get_db_connection() as conn:
        return [dict(r, definition=json.loads(r["definition"]), pins=json.loads(r["pins"]))
                for r in conn.execute(sql+" GROUP BY v.id ORDER BY v.deleted_at DESC, v.id DESC", args)]


def update_component(component_id: int, name: str, description: str):
    name, description = name.strip(), description.strip()
    if not 1 <= len(name) <= 160:
        raise ValueError("请填写 1 至 160 字的组件名称")
    if len(description) > 2048:
        raise ValueError("组件说明不能超过 2048 字")
    with db.node_dao.get_db_connection(write=True) as conn:
        updated = conn.execute("UPDATE tb_component SET name=?, description=? WHERE id=?",
                               (name, description, component_id))
        if not updated.rowcount:
            raise ValueError("组件已删除，请刷新列表")


def _selection(conn, ids, *, deleted=False):
    rows = conn.execute("""SELECT v.*, c.name AS component_name FROM tb_component_version v
        JOIN tb_component c ON c.code=v.code WHERE v.id IN (SELECT value FROM json_each(?))
        AND (v.deleted_at IS NOT NULL)=? ORDER BY v.code, v.id DESC""",
        (json.dumps(sorted(ids)), deleted)).fetchall()
    if not ids or {r["id"] for r in rows} != set(ids):
        raise ValueError("所选组件版本已变化，请刷新列表后重试")
    return rows


def _references(conn, ids):
    selected = json.dumps(sorted(ids))
    nodes = conn.execute("""SELECT v.code,v.version,n.id,n.name FROM tb_component_version v
        JOIN tb_node n ON n.component_path=v.component_path
        WHERE v.id IN (SELECT value FROM json_each(?)) ORDER BY n.id""", (selected,))
    refs = [f"{code} V{version} 被节点 {pk}（{name}）引用" for code, version, pk, name in nodes]
    snapshots = conn.execute(f"""SELECT DISTINCT v.code,v.version,s.batch_id FROM ({_BATCH_COMPONENT_PATHS}) s
        JOIN tb_component_version v ON v.component_path=s.archive_path
        WHERE v.id IN (SELECT value FROM json_each(?)) ORDER BY s.batch_id""", (selected,))
    refs.extend(f"{code} V{version} 被批次 {pk} 的快照引用" for code, version, pk in snapshots)
    return refs


def version_references(version_id):
    with db.node_dao.get_db_connection() as conn:
        return _references(conn, {version_id})


def _require_unused(conn, ids):
    references = _references(conn, ids)
    if references:
        raise ValueError("\n".join(references))


def trash_versions(selected):
    """按用户确认的版本 ID、版本号和路径复核，整批移入回收站。"""
    expected = {r["id"]: (r["version"], r["component_path"]) for r in selected}
    with db.node_dao.get_db_connection(write=True) as conn:
        rows = _selection(conn, expected)
        if any(expected[r["id"]] != (r["version"], r["component_path"]) for r in rows):
            raise ValueError("组件版本已变化，请刷新后重新确认")
        _require_unused(conn, expected)
        conn.execute("UPDATE tb_component_version SET deleted_at=? WHERE id IN (SELECT value FROM json_each(?))",
                     (datetime.now().isoformat(sep=" ", timespec="microseconds"), json.dumps(sorted(expected))))


def _trash_record(conn, selected):
    row, = _selection(conn, {selected["id"]}, deleted=True)
    if row["deleted_at"] != selected["deleted_at"] or row["component_path"] != selected["component_path"]:
        raise ValueError("回收站记录已变化，请刷新后重试")
    return row


def _archive_file(row):
    base = root()
    path = base / row["component_path"]
    versions_dir = base / "components" / "versions"
    if (path.resolve() != path or not path.is_relative_to(versions_dir) or path.name != "component.py"
            or path.parent.parent.parent not in (versions_dir, versions_dir / "_local")):
        raise ValueError("版本存档位置异常，请核对路径")
    return path


class VersionConflict(ValueError):
    pass


def restore_version(selected, version=None):
    with db.node_dao.get_db_connection(write=True) as conn:
        row = _trash_record(conn, selected)
        if row["purge_pending"]:
            raise ValueError("存档正在清理，请重试彻底删除")
        version = row["version"] if version is None else version.strip()
        if not wire.VERSION.fullmatch(version):
            raise VersionConflict("请输入三段式版本号，例如 1.0.1")
        if conn.execute("""SELECT 1 FROM tb_component_version
                WHERE code=? AND version=? AND deleted_at IS NULL""", (row["code"], version)).fetchone():
            raise VersionConflict(f"{row['code']} V{version} 已存在，请输入其他版本号")
        definition = dict(json.loads(row["definition"]), version=version)
        wire.validate_definition(definition, local=True)
        path = _archive_file(row)
        raw = inspect_file(path, local_rules=definition.get("local_rules", ()))
        if wire.sha(raw) != row["digest"]:
            raise ValueError("存档内容已变化，无法恢复")
        verify_archive(path, json.loads(row["pins"]))
        # 存档目录是独立的文件标识。改号只更新业务版本及导出定义。
        conn.execute("""UPDATE tb_component_version SET version=?, definition=?, deleted_at=NULL
            WHERE id=?""", (version, json.dumps(definition, ensure_ascii=False), row["id"]))


def _purge_files(conn, row):
    path = _archive_file(row)
    folder = path.parent
    pins = path.with_name("requirements.txt")
    base = root()
    for other in conn.execute("SELECT id,component_path,development_path FROM tb_component_version"):
        if other["development_path"] and (base / other["development_path"]).resolve().is_relative_to(folder):
            raise ValueError("存档目录中包含开发源码，无法清理")
        if other["id"] != row["id"] and (base / other["component_path"]).resolve().is_relative_to(folder):
            raise ValueError("存档目录由其他版本共用，无法清理")
    if folder.exists():
        for item in folder.iterdir():
            if item not in (path, pins) or item.is_symlink() or not item.is_file():
                raise ValueError("存档目录含有其他文件，请先核对")
        if path.exists() and wire.sha(path.read_bytes()) != row["digest"]:
            raise ValueError("存档源码已被修改，请先核对")
        if pins.exists() and pins.read_bytes() != "\n".join(json.loads(row["pins"])).encode("ascii"):
            raise ValueError("存档依赖清单已被修改，请先核对")
    return path, pins


def purge_version(selected):
    """先持久化清理意图。中途退出后仍能从回收站重试，避免恢复残缺存档。"""
    pk = selected["id"]
    with db.node_dao.get_db_connection(write=True) as conn:
        row = _trash_record(conn, selected)
        _require_unused(conn, {pk})
        _purge_files(conn, row)
        conn.execute("UPDATE tb_component_version SET purge_pending=1 WHERE id=?", (pk,))

    with db.node_dao.get_db_connection(write=True) as conn:
        row = _trash_record(conn, selected)
        _require_unused(conn, {pk})
        path, pins = _purge_files(conn, row)
        path.unlink(missing_ok=True)
        pins.unlink(missing_ok=True)
        if path.parent.exists():
            path.parent.rmdir()
        conn.execute("DELETE FROM tb_component_version WHERE id=?", (pk,))
        conn.execute("""DELETE FROM tb_component WHERE code=? AND NOT EXISTS (
            SELECT 1 FROM tb_component_version WHERE code=?)""", (row["code"], row["code"]))


def package(row):
    if row["definition"].get("local_rules"):
        raise ValueError("仅本机使用的组件版本不能导出")
    raw = inspect_file(root()/row["component_path"])
    if wire.sha(raw) != row["digest"]:
        raise ValueError("存档内容被修改，请核查原始文件")
    return wire.component_zip(row["name"], raw, row["pins"], row["definition"])


def validate_node(conn, path, kind, values, *, node_fields=None, require_archive=False):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tb_component_version'").fetchone():
        if require_archive:
            raise BusinessException("请选择已登记的组件版本")
        return
    version = conn.execute("SELECT * FROM tb_component_version WHERE component_path=?", (path,)).fetchone()
    if version and "deleted_at" in version.keys() and version["deleted_at"]:
        raise BusinessException("组件版本已移入回收站，请重新选择")
    if not version and (require_archive or re.search(r"(?:^|[/\\])components[/\\]versions[/\\]", path, re.I)):
        raise BusinessException("请选择已登记的组件版本")
    try:
        spec = wire.node_definition(json.loads(version["definition"]) if version else None, node_fields, kind)
        wire.check_component(spec, kind, config_object(values, "节点参数"))
    except ValueError as exc:
        raise BusinessException(str(exc)) from exc


def upgrade(target_id, selection=None, *, expected_path=None):
    """Preview or apply one explicit set of shared local nodes, with stale-path checks."""
    with db.node_dao.get_db_connection(write=selection is not None) as conn:
        target = conn.execute("SELECT * FROM tb_component_version WHERE id=? AND deleted_at IS NULL", (target_id,)).fetchone()
        if not target or (expected_path is not None and target["component_path"] != expected_path):
            raise ValueError("组件版本已变化，请刷新列表")
        spec = json.loads(target["definition"])
        rows = conn.execute("""SELECT n.*, v.version, v.definition, v.pins, m.node_params AS binding,
            t.name AS template, i.template_id AS managed, o.formal AS formal,
            tc.task_tmpl_global_config_json AS shared FROM tb_node n
            LEFT JOIN tb_component_version v ON v.component_path=n.component_path
            LEFT JOIN tb_task_tmpl_node_mapping m ON m.node_id=n.id
            LEFT JOIN tb_task_tmpl t ON t.id=m.task_tmpl_id
            LEFT JOIN tb_crm_installations i ON i.template_id=t.id
            LEFT JOIN tb_crm_template_origin o ON o.template_id=t.id
            LEFT JOIN tb_task_tmpl_config tc ON tc.task_tmpl_id=t.id
            WHERE n.revision=(SELECT MAX(r.revision) FROM tb_node r
                WHERE COALESCE(r.series_code,r.code)=COALESCE(n.series_code,n.code))
            AND ((v.code=? AND v.id<>?) OR (v.id IS NULL AND n.component_path IN (
                SELECT development_path FROM tb_component_version WHERE code=? AND deleted_at IS NULL)))
            ORDER BY n.id, t.id""", (target["code"],target_id,target["code"]))
        preview = {}
        for n in rows:
            if n["id"] not in preview:
                diff = wire.definition_diff(json.loads(n["definition"] or "null"), spec)
                if n["pins"] != target["pins"]:
                    diff.append("请核对目标依赖 " + "、".join(json.loads(target["pins"])))
                preview[n["id"]] = dict(id=n["id"], name=n["name"], version=n["version"] or "开发文件",
                    path=n["component_path"], templates=[], error="", diff=diff,
                    stamp=wire.sha(wire.canonical([n["type"],n["node_params"],n["node_fields"]])))
            item = preview[n["id"]]
            if n["template"]:
                item["templates"].append(n["template"])
            try:
                if n["managed"] or n["formal"]:
                    raise ValueError("CRM 正式版本不可修改")
                if not n["status"]:
                    raise ValueError("节点已停用")
                native = json.loads(n["node_params"])
                shared = json.loads(n["shared"] or "{}")
                merged = wire.node_definition(spec, n["node_fields"], n["type"])
                names = {f["key"] for f in merged["fields"]}
                wire.check_component(merged, n["type"], native, {k:v for k,v in shared.items() if k in names})
                wire.check_component(merged, n["type"], native, json.loads(n["binding"] or "{}"))
            except ValueError as exc:
                item["error"] = str(exc)
        if selection is not None:
            if not selection or any(item.get("error") or preview.get(item["id"]) != item for item in selection):
                raise ValueError("引用或参数已变化，请重新检查")
            if wire.sha(inspect_file(root()/target["component_path"], local_rules=spec.get("local_rules", ()))) != target["digest"]:
                raise ValueError("目标版本文件不一致")
            verify_archive(root()/target["component_path"], json.loads(target["pins"]))
            conn.executemany("UPDATE tb_node SET component_path=?,update_time=CURRENT_TIMESTAMP WHERE id=?",
                             [(target["component_path"],item["id"]) for item in selection])
        return list(preview.values())


def form_registry(spec):
    """Build a private UI registry. Never leak component keys into other nodes."""
    from src.frame.config.config_registry import ConfigRegistry, REGISTRY
    from src.frame.config.config_definition import ConfigDefinition, NODE, BATCH
    if not spec:
        return REGISTRY
    definitions = {f.key:f for f in REGISTRY.fields()}
    for f in spec["fields"]:
        kind, key = f["kind"], f["key"]
        fallback = {"text":"", "switch":False, "integer":0, "decimal":0.0, "object":{}, "array":[],
                    "choice":(f.get("options") or [""])[0]}
        minimum = f.get("minimum", -2147483647)
        maximum = f.get("maximum", 2147483647)
        if kind in ("integer","decimal"):
            fallback[kind] = max(minimum, min(maximum, fallback[kind]))
        system = REGISTRY.get(key)
        default = f.get("default", fallback[kind])
        if system and "default" not in f:
            default = system.default
            if kind in ("integer","decimal"):
                default = max(minimum,min(maximum,default))
        definitions[key] = ConfigDefinition(key, f["label"]+(" *" if f.get("required") else ""),
            "组件参数", "json" if kind in ("array","object") else kind, default,
            system.scopes if system else (NODE,BATCH), unit=f.get("unit",""), description=f.get("description",""),
            choices=tuple((v,v) for v in f.get("options",[])), minimum=minimum, maximum=maximum)
    return ConfigRegistry(definitions.values())


def editable(spec, key, layer):
    if not spec:
        return True
    if key == "is_support_hot_reload":
        return False
    f = next((f for f in spec["fields"] if f["key"] == key), {})
    if layer == "batch" and f.get("batch") is not None:
        return f["batch"]
    return f.get("template", True)


def extend_preview(resolved, spec):
    if spec:
        resolved.registry = form_registry(spec)
        for f in spec["fields"]:
            key = f["key"]
            if key not in resolved.values or resolved.sources[key] == "default":
                resolved.values[key] = resolved.registry.get(key).default
                resolved.sources[key] = "default"
    return resolved
