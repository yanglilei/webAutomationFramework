"""Read-only local inventory. Separate from the list of dispatch capabilities."""
import hashlib
import json
from pathlib import Path

from src.frame.common.exceptions import BusinessException
from src.frame.dao.db_manager import db
from src.frame.services import snapshot_service, template_package
from src.frame.services.remote_execution import fingerprint
from src.frame.services.task_type_catalog import canonical_type
from src.utils.sys_path_utils import SysPathUtils


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


class Inventory:
    def __init__(self):
        self.cache = {}
        self.candidates = {}

    def scan(self, shutdown, database=db):
        root = Path(SysPathUtils.get_root_dir()).resolve()
        files, cache, rows, candidates = {}, {}, {}, {}
        with database.task_tmpl_dao.get_db_connection() as conn:
            conn.execute("BEGIN")
            # One read snapshot. Only validate changed workflows; never execute plugin code here.
            globals_revision = _digest([tuple(r) for r in conn.execute(
                "SELECT key,value FROM tb_data_dict ORDER BY key")])
            links = {}
            for link in conn.execute("""SELECT m.task_tmpl_id,m.node_id,m.pre_node_id,m.next_node_id,
                    m.node_params,n.code,n.name,n.type,n.status,n.node_params,n.component_path
                    FROM tb_task_tmpl_node_mapping m LEFT JOIN tb_node n ON m.node_id=n.id ORDER BY m.id"""):
                if shutdown.is_set():
                    return None
                path = link["component_path"]
                if path not in files:
                    files[path] = None
                    try:
                        file = (root / path).resolve()
                        if file.is_relative_to(root / "components") and file.suffix.lower() == ".py":
                            stat = file.stat()
                            req = file.with_name("requirements.txt")
                            dep = req.stat() if req.exists() else None
                            files[path] = (stat.st_mtime_ns, stat.st_size, dep.st_mtime_ns if dep else None)
                    except (OSError, ValueError, RuntimeError, TypeError):
                        pass
                links.setdefault(link[0], []).append((*link, files[path]))
            components = {}
            for t in conn.execute("""SELECT t.id,t.name,t.domain,t.business_type,t.status,t.project_id,
                    t.login_interval,t.is_quit_browser_when_finished,t.start_mode,t.start_node_id,
                    c.task_tmpl_global_config_json,l.positions,p.name AS project_name
                    FROM tb_task_tmpl t LEFT JOIN tb_task_tmpl_config c ON c.task_tmpl_id=t.id
                    LEFT JOIN tb_workflow_layout l ON l.task_tmpl_id=t.id
                    LEFT JOIN tb_project p ON p.id=t.project_id ORDER BY t.id"""):
                if shutdown.is_set():
                    return None
                pk = t["id"]
                flow = links.get(pk, [])
                key = _digest([tuple(t), flow, globals_revision])
                if pk in self.cache and self.cache[pk][0] == key:
                    cache[pk] = self.cache[pk]
                    rows[pk] = cache[pk][1]
                    if pk in self.candidates:
                        candidates[pk] = self.candidates[pk]
                    continue
                status = {0: "disabled", 2: "archived"}.get(t["status"], "error")
                content = None
                if t["status"] == 1:
                    if t["start_node_id"] is None and not flow:
                        status = "draft"
                    elif flow and all(n[8] == 1 and n[-1] is not None for n in flow):
                        try:
                            snapshot = snapshot_service.capture(conn, pk)
                            content = fingerprint(snapshot, root, cache=components)
                            status = "active"
                        except (BusinessException, OSError, ValueError, KeyError, TypeError, OverflowError, RuntimeError):
                            status = "error"
                # Never send source paths, node parameters, credentials, logs or a global snapshot.
                try:
                    domain = template_package.platform(t["domain"])
                except ValueError:
                    # Keep the row discoverable but never sync credentials or an unsafe URL.
                    domain = ""
                    if status == "active":
                        status = "error"
                row = dict(local_id=pk, display_name=(t["name"].strip() or "未命名模板")[:150],
                           operation=canonical_type(t["business_type"])[:32], domain=domain,
                           status=status, revision=_digest([tuple(t), [n[:-1] for n in flow], content]))
                if status == "active" and t["domain"].strip() and len(t["domain"].strip()) <= 96:
                    candidates[pk] = dict(template_id=pk, display_name=row["display_name"],
                        operation=row["operation"], platform=t["domain"].strip(), digest=content,
                        login_methods=["无需登录" if t["start_mode"] == 0 else "账号密码"])
                rows[pk] = row
                cache[pk] = (key, row)
        self.cache, self.candidates = cache, candidates
        return rows
