"""Local independent component archives. Never import a development or package file here."""
import json
import re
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


def development_files():
    base = root()
    for path in (base/"components").rglob("*.py"):
        relative = path.relative_to(base)
        if (path.name != "__init__.py" and relative.parts[1] not in
                {"versions", "crm_delivery", "crm_copies", "crm_updates", "crm_installed"} and path.resolve().is_relative_to(base/"components")):
            yield relative.as_posix()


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


def create_archive_folder(base: Path, code: str, version: str, *, local=False) -> Path:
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
    if conn.execute("SELECT id FROM tb_component_version WHERE code=? AND version=?",
                    (definition["code"], definition["version"])).fetchone():
        raise ValueError("组件编号和版本已存在，请更换版本号")
    folder = create_archive_folder(base, definition["code"], definition["version"], local=bool(definition.get("local_rules")))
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


def versions(query="", project="", *, kind: str | None = None):
    sql = """SELECT v.*, c.id AS component_id, c.name AS component_name, c.description AS component_description,
        COUNT(DISTINCT n.id) AS nodes, COUNT(DISTINCT t.id) AS templates
        FROM tb_component_version v JOIN tb_component c ON c.code=v.code
        LEFT JOIN tb_node n ON n.component_path=v.component_path
        LEFT JOIN tb_task_tmpl_node_mapping m ON n.id=m.node_id
        LEFT JOIN tb_task_tmpl t ON t.id=m.task_tmpl_id
        LEFT JOIN tb_project p ON p.id=t.project_id WHERE (c.name LIKE ? OR c.code LIKE ?)"""
    args = [f"%{query}%"]*2
    if project:
        sql += " AND p.name LIKE ?"
        args.append(f"%{project}%")
    if kind:
        sql += " AND json_extract(v.definition,'$.kind')=?"
        args.append(kind)
    with db.node_dao.get_db_connection() as conn:
        return [dict(r, definition=json.loads(r["definition"]), pins=json.loads(r["pins"]))
                for r in conn.execute(sql+" GROUP BY v.id ORDER BY v.id DESC", args)]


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


def _component_deletion_rows(conn, selected):
    return conn.execute("""SELECT c.id AS component_id, c.code, c.name,
        v.id AS version_id, v.version
        FROM tb_component c LEFT JOIN tb_component_version v ON v.code=c.code
        WHERE c.id IN (SELECT value FROM json_each(?)) ORDER BY c.code, v.id DESC""", (selected,)).fetchall()


def preview_component_deletion(component_ids: set[int]):
    with db.node_dao.get_db_connection() as conn:
        rows = _component_deletion_rows(conn, json.dumps(sorted(component_ids)))
        if {row["component_id"] for row in rows} != component_ids:
            raise ValueError("所选组件已变化，请刷新列表后重试")
        return [dict(row) for row in rows]


def delete_components(component_ids: set[int], *, expected_version_ids: set[int] | None = None):
    if not component_ids:
        return
    selected = json.dumps(sorted(component_ids))
    with db.node_dao.get_db_connection(write=True) as conn:
        rows = _component_deletion_rows(conn, selected)
        if {row["component_id"] for row in rows} != component_ids:
            raise ValueError("所选组件已变化，请刷新列表后重试")
        if expected_version_ids is not None:
            version_ids = {row["version_id"] for row in rows if row["version_id"] is not None}
            if version_ids != expected_version_ids:
                raise ValueError("所选组件的登记版本已变化，请刷新列表后重新确认删除范围")

        node = conn.execute("""SELECT c.code, n.id FROM tb_component c
            JOIN tb_component_version v ON v.code=c.code JOIN tb_node n ON n.component_path=v.component_path
            WHERE c.id IN (SELECT value FROM json_each(?)) LIMIT 1""", (selected,)).fetchone()
        if node:
            raise ValueError(f"组件 {node['code']} 仍被节点 {node['id']} 引用，请先处理节点引用")

        snapshot = conn.execute("""SELECT c.code, s.batch_id FROM tb_batch_config_snapshot s
            CROSS JOIN json_each(s.payload,'$.task_nodes') AS node
            JOIN tb_component_version v ON v.component_path=json_extract(node.value,'$.component_path')
            JOIN tb_component c ON c.code=v.code
            WHERE c.id IN (SELECT value FROM json_each(?)) LIMIT 1""", (selected,)).fetchone()
        if snapshot:
            raise ValueError(f"组件 {snapshot['code']} 仍被批次 {snapshot['batch_id']} 的快照引用")

        codes = {row["code"] for row in rows}
        conn.executemany("DELETE FROM tb_component_version WHERE code=?", [(code,) for code in sorted(codes)])
        conn.execute("DELETE FROM tb_component WHERE id IN (SELECT value FROM json_each(?))", (selected,))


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
    version = conn.execute("SELECT definition FROM tb_component_version WHERE component_path=?", (path,)).fetchone()
    if not version and (require_archive or re.search(r"(?:^|[/\\])components[/\\]versions[/\\]", path, re.I)):
        raise BusinessException("请选择已登记的组件版本")
    try:
        spec = wire.node_definition(json.loads(version[0]) if version else None, node_fields, kind)
        wire.check_component(spec, kind, config_object(values, "节点参数"))
    except ValueError as exc:
        raise BusinessException(str(exc)) from exc


def upgrade(target_id, selection=None, *, expected_path=None):
    """Preview or apply one explicit set of shared local nodes, with stale-path checks."""
    with db.node_dao.get_db_connection(write=selection is not None) as conn:
        target = conn.execute("SELECT * FROM tb_component_version WHERE id=?", (target_id,)).fetchone()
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
                SELECT development_path FROM tb_component_version WHERE code=?)))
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
