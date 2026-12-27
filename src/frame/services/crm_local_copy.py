"""Read the CRM installation catalog and create independent local templates."""
import json
import shutil
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

from src.frame.common.exceptions import BusinessException
from src.frame.dao.db_manager import db, managed_db
from src.frame.dao.task_node_mapping_dao import validate_links
from src.frame.dao.task_tmpl_config_dao import TaskTmplConfigDAO
from src.frame.services import crm_delivery, crm_review, snapshot_service, template_package
from src.frame.services.remote_execution import fingerprint
from src.frame.services.template_service import TemplateService
from src.frame.services.template_transfer import _requirements, _resolve
from src.utils.sys_path_utils import SysPathUtils


def binding(profile):
    if profile and all(profile.get(k) for k in ("delivery_key", "device_id", "installation_id")):
        return crm_delivery.issuer(profile)
    return None


def list_received(identity, search="", page=1, size=20, *, legacy=False, offset=None):
    """Never merge numeric IDs across stores. No plugin reads during pagination."""
    if not legacy and not identity:
        return [], 0
    database = db if legacy else managed_db
    base = """ FROM tb_task_tmpl t JOIN tb_project p ON p.id=t.project_id
        LEFT JOIN tb_crm_template_origin o ON o.template_id=t.id
        LEFT JOIN tb_crm_installations i ON i.template_id=t.id WHERE """
    if legacy:
        base += "((i.template_id IS NULL AND o.formal=1) OR i.issuer=?)"
    else:
        base += "i.issuer=?"
    args = [identity]
    if search.strip():
        base += " AND (t.name LIKE ? OR p.name LIKE ? OR t.domain LIKE ?)"
        args.extend(["%" + search.strip() + "%"] * 3)
    with database.task_tmpl_dao.get_db_connection() as conn:
        conn.execute("BEGIN")
        total = conn.execute("SELECT COUNT(*)" + base, args).fetchone()[0]
        query = """SELECT t.id,t.name,t.status,t.update_time,p.name AS project_name,t.business_type,
                   o.crm_key,o.revision,i.nonce,i.state,i.issuer,
                   CASE WHEN json_valid(i.spec) THEN json_extract(i.spec,'$.number') END AS number""" + base
        rows = [dict(row, legacy=legacy) for row in conn.execute(
            query + " ORDER BY t.id DESC LIMIT ? OFFSET ?", (*args, size, (page-1)*size if offset is None else offset))]
    return rows, total


def _check_source(conn, row, identity):
    pk = row["id"]
    ref = crm_review.origin(conn, pk)
    record = conn.execute("SELECT * FROM tb_crm_installations WHERE template_id=?", (pk,)).fetchone()
    if not ref or not ref["formal"] or (ref["crm_key"], ref["revision"]) != (row["crm_key"], row["revision"]):
        raise BusinessException("来源版本已变化，请刷新")
    if not record and row["legacy"] and not row["nonce"]:
        return ref, None
    if (not record or not identity or identity != record["issuer"] or record["nonce"] != row["nonce"]
            or record["state"] != "installed"):
        raise BusinessException("设备绑定或安装状态已变化，请刷新")
    spec = json.loads(record["spec"])
    if spec["key"] != ref["crm_key"] or spec["revision"] != ref["revision"]:
        raise BusinessException("安装版本不匹配")
    return ref, record


def _project(conn, name):
    matches = conn.execute("SELECT id FROM tb_project WHERE name=? LIMIT 2", (name,)).fetchall()
    if len(matches) > 1:
        raise BusinessException("本地有多个同名项目，请先核对项目")
    if matches:
        return matches[0][0]
    return conn.execute("INSERT INTO tb_project(name) VALUES(?)", (name,)).lastrowid


def _check_params(params):
    local = {("copy", k): v for k, v in params.items() if k in template_package.LOCAL}
    if local:
        _resolve({k: None for _, k in local}, {}, local, "copy")


def copy_received(row, enable, current_binding):
    """Lock the selected installation against removal until its local copy is committed."""
    service = TemplateService()
    pk = row["id"]
    root = Path(SysPathUtils.get_root_dir()).resolve()
    tag = uuid4().hex
    folder = root / "components" / "crm_copies" / ("copy_" + tag)
    if folder.resolve() != folder:
        raise BusinessException("副本目录不能重定向")
    created = False
    new_id = None
    try:
        # All cross-store operations lock the managed store first. Legacy records
        # already live in the destination, so they require only one transaction.
        source_context = (nullcontext(None) if row["legacy"] else
                          managed_db.task_tmpl_dao.get_db_connection(write=True))
        with source_context as managed, service.dao.get_db_connection(write=True) as dest:
            source = managed or dest
            ref, record = _check_source(source, row, current_binding())
            original = service._template(source, pk)
            if original["update_time"] != row["update_time"] or original["name"] != row["name"]:
                raise BusinessException("模板已更新，请刷新后重试")
            if original["status"] == 2:
                raise BusinessException("已归档模板不能复制")
            links = validate_links(source, pk)
            defaults = TaskTmplConfigDAO._read(source, pk)
            layout = source.execute("SELECT positions FROM tb_workflow_layout WHERE task_tmpl_id=?",
                                    (pk,)).fetchone()
            hashes = {}
            if record:
                snap = snapshot_service.capture(source, pk)
                if fingerprint(snap, root, component_hashes=hashes) != record["fingerprint"]:
                    raise BusinessException("安装内容已变化，请重新核对下发版本")
                crm_delivery.check_dependencies(record)
                dependencies = json.loads(record["dependencies"])
                _check_params(defaults)
                for link in links:
                    _check_params(link["native_node_params"])
                    _check_params(link["bind_node_params"])
            if any(n["status"] != 1 for n in links):
                raise BusinessException("模板含有停用的节点")
            name = service._next_copy_name(dest, original["name"])
            fields = dict(original, name=name)
            if managed:
                project = source.execute("SELECT name FROM tb_project WHERE id=?",
                                         (original["project_id"],)).fetchone()
                fields["project_id"] = _project(dest, project[0])
            fields = service._basic_fields(dest, fields)
            folder.mkdir(parents=True, exist_ok=False)
            created = True
            crm_review._copy_files(root, folder, links)
            if record:
                for link in links:
                    path = root / link["component_path"]
                    digest = template_package.sha(path.read_bytes())
                    if digest != hashes[link["node_id"]] or _requirements(path) != dependencies.get(digest):
                        raise BusinessException("复制时插件或依赖发生变化")
            new_id = crm_review.insert_copy(dest, tag, fields, original, links, defaults, layout, ref, 1)
            snapshot_service.capture(dest, new_id)  # Capture validates the complete remapped workflow.
            if not enable:
                dest.execute("UPDATE tb_task_tmpl SET status=0 WHERE id=?", (new_id,))
            if record and current_binding() != record["issuer"]:
                raise BusinessException("设备连接已变化，请刷新")
        return new_id, name
    except Exception:
        if created:
            # An acknowledgement can fail after commit. Never delete files that
            # belong to a committed copy, or retry it as a failed item.
            with service.dao.get_db_connection() as conn:
                if new_id and conn.execute("""SELECT 1 FROM tb_task_tmpl_node_mapping m
                        JOIN tb_node n ON n.id=m.node_id WHERE m.task_tmpl_id=? AND n.code=?""",
                        (new_id, f"copy_{tag}_0")).fetchone():
                    return new_id, name
            shutil.rmtree(folder)
        raise
