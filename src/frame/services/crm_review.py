"""Historical CRM associations and independent local workflow copies."""
import json
from pathlib import Path
from uuid import uuid4

from src.frame.common.exceptions import BusinessException
from src.frame.dao.db_manager import db
from src.frame.dao.task_node_mapping_dao import node_ref, validate_links
from src.frame.dao.task_tmpl_config_dao import TaskTmplConfigDAO
from src.frame.services import template_package as wire
from src.frame.services.template_transfer import _file, export_review
from src.utils.sys_path_utils import SysPathUtils


def mark_formal(bindings, registered):
    known = {(t["key"], t["revision"]) for t in registered}
    records = [(int(b["template_id"]), b["key"], b["revision"]) for b in bindings
               if (b["key"], b["revision"]) in known]
    if not records:
        return
    with db.task_tmpl_dao.get_db_connection(write=True) as conn:
        conn.executemany("""INSERT INTO tb_crm_template_origin(template_id,crm_key,revision,formal)
            SELECT id,?,?,1 FROM tb_task_tmpl WHERE id=?
            ON CONFLICT(template_id) DO UPDATE SET crm_key=excluded.crm_key,
                revision=excluded.revision,formal=1""", [(key, rev, pk) for pk, key, rev in records])


def origin(conn, pk):
    return conn.execute("SELECT crm_key,revision,formal FROM tb_crm_template_origin WHERE template_id=?",
                        (pk,)).fetchone()


def formal(dao, pk):
    with dao.get_db_connection() as conn:
        row = origin(conn, pk)
        return bool(row and row["formal"])


def _copy_files(root, directory, links):
    copies = {}
    for link in links:
        src = _file(root, link["component_path"])
        if src not in copies:
            folder = directory / ("p" + str(len(copies)+1))
            folder.mkdir()
            dest = folder / src.name
            for file in (src, src.with_name("requirements.txt")):
                if file != src and not file.exists():
                    continue
                if file.resolve() != file or not file.is_file() or file.stat().st_size > wire.MAX_BYTES:
                    raise BusinessException("插件或依赖文件无效，无法隔离复制")
                with (folder / file.name).open("xb") as target:
                    target.write(file.read_bytes())
            copies[src] = dest.relative_to(root).as_posix()
        link["component_path"] = copies[src]


def fork(service, template_id, name=None, changes=None):
    root = Path(SysPathUtils.get_root_dir()).resolve()
    parent = root / "components" / "crm_copies"
    if parent.resolve() != parent:
        raise BusinessException("副本目录不能重定向")
    tag = uuid4().hex
    folder = parent / ("copy_" + tag)
    created = False
    try:
        with service.dao.get_db_connection(write=True) as conn:
            original = service._template(conn, template_id)
            ref = origin(conn, template_id)
            if not ref:
                raise BusinessException("来源版本已变化，请刷新")
            fields = dict(original, **(changes or {}))
            fields["name"] = name or service._next_copy_name(conn, original["name"])
            fields = service._basic_fields(conn, fields)
            links = validate_links(conn, template_id)
            folder.mkdir(parents=True, exist_ok=False)
            created = True
            _copy_files(root, folder, links)
            defaults = TaskTmplConfigDAO._read(conn, template_id)
            layout = conn.execute("SELECT positions FROM tb_workflow_layout WHERE task_tmpl_id=?",
                                  (template_id,)).fetchone()
            return insert_copy(conn, tag, fields, original, links, defaults, layout, ref, original["status"])
    except Exception:
        if created:
            # Only clean up this invocation's exclusive, unpublished copy directory.
            import shutil
            shutil.rmtree(folder, ignore_errors=True)
        raise


def insert_copy(conn, tag, fields, original, links, defaults, layout, ref, status):
    """Allocate local IDs and remap every reference, even for an independent source database."""
    ids = {}
    for i, n in enumerate(links):
        ids[n["node_id"]] = conn.execute("""INSERT INTO tb_node
            (code,name,type,component_path,description,status,received_definition,node_fields) VALUES(?,?,?,?,?,?,?,?)""",
            (f"copy_{tag}_{i}", n["name"]+"（副本）", n["type"], n["component_path"],
             n["description"], n["status"], n.get("component_definition"), n.get("node_fields") or "[]")).lastrowid

    def remap(params):
        data = dict(params)
        if "relogin_node_id" in data:
            ref_id = node_ref(data["relogin_node_id"])
            if ref_id is not None:
                data["relogin_node_id"] = ids[ref_id]
        return json.dumps(data, ensure_ascii=False)

    pk = conn.execute(f"""INSERT INTO tb_task_tmpl({','.join(fields)},start_node_id,status)
        VALUES({','.join('?' for _ in fields)},?,?)""",
        (*fields.values(), ids.get(original["start_node_id"]), status)).lastrowid
    conn.execute("INSERT INTO tb_task_tmpl_config(task_tmpl_id,task_tmpl_global_config_json) VALUES(?,?)",
                 (pk, remap(defaults)))
    for n in links:
        node_id = ids[n["node_id"]]
        conn.execute("UPDATE tb_node SET node_params=? WHERE id=?", (remap(n["native_node_params"]), node_id))
        conn.execute("""INSERT INTO tb_task_tmpl_node_mapping
            (task_tmpl_id,node_id,pre_node_id,next_node_id,node_params) VALUES(?,?,?,?,?)""",
            (pk, node_id, ids.get(node_ref(n["pre_node_id"])), ids.get(node_ref(n["next_node_id"])),
             remap(n["bind_node_params"])))
    if layout:
        positions = {ids[int(k)]: v for k, v in json.loads(layout[0]).items() if int(k) in ids}
        conn.execute("INSERT INTO tb_workflow_layout(task_tmpl_id,positions) VALUES(?,?)",
                     (pk, json.dumps(positions)))
    validate_links(conn, pk)
    conn.execute("INSERT INTO tb_crm_template_origin VALUES(?,?,?,0)", (pk, ref[0], ref[1]))
    return pk


def local_digest(pk, version):
    raw, _ = export_review(db.task_tmpl_dao, SysPathUtils.get_root_dir(), pk, version)
    return json.loads(raw)["digest"]
