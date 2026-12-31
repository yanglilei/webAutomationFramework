"""模板管理。复制和保存默认参数均在一个写事务内完成。"""
from copy import deepcopy
import json

from src.frame.common.exceptions import BusinessException
from src.frame.config.config_definition import TEMPLATE
from src.frame.config.config_registry import REGISTRY, is_system_key
from src.frame.config.config_resolver import ConfigResolver
from src.frame.config.config_validator import convert
from src.frame.dao.base_db import config_object
from src.frame.dao.db_manager import db
from src.frame.dao.table_order import restrict_table_ids, table_order_by
from src.frame.dao.task_node_mapping_dao import validate_links
from src.frame.dao.task_tmpl_config_dao import TaskTmplConfigDAO
from src.frame.services.task_type_catalog import canonical_type, type_labels


# Alias t always refers to a row in the local task template table.
LOCAL_TEMPLATE = """NOT EXISTS (SELECT 1 FROM tb_crm_installations i WHERE i.template_id=t.id)
    AND NOT EXISTS (SELECT 1 FROM tb_crm_template_origin o WHERE o.template_id=t.id AND o.formal=1)"""


def enabled_local(conn):
    return conn.execute("""SELECT t.id,t.name,p.name AS project_name,p.archived FROM tb_task_tmpl t
                           JOIN tb_project p ON p.id=t.project_id WHERE t.status=1 AND """ + LOCAL_TEMPLATE)


def require_local(conn, template_id):
    version = conn.execute("SELECT MAX(version) FROM tb_schema_version").fetchone()[0]
    condition = LOCAL_TEMPLATE
    if version in (3, 4):
        condition = "1=1"  # Local-only schema, before the CRM association table.
    elif version == 5:
        condition = "NOT EXISTS (SELECT 1 FROM tb_crm_template_origin o WHERE o.template_id=t.id AND o.formal=1)"
    if not conn.execute("SELECT 1 FROM tb_task_tmpl t WHERE t.id=? AND " + condition,
                        (template_id,)).fetchone():
        raise BusinessException("模板已移除或由 CRM 管理，请先复制到本地后再创建任务")


class TemplateService:
    def __init__(self, database=db):
        self.db = database
        self.dao = database.task_tmpl_dao

    def list(self, condition, page=1, size=0, *, source=None):
        clauses, args = [], []
        if source == "local":
            clauses.append(LOCAL_TEMPLATE)
        elif source == "legacy":
            clauses.append("NOT (" + LOCAL_TEMPLATE + ")")
        elif source is not None:
            raise ValueError("未知模板来源")
        for key in ("business_type", "status"):
            value = condition.get(key)
            if value is not None and value != "":
                if key == "business_type" and value == "learning":
                    clauses.append("t.business_type IN (?, ?)")
                    args.extend(("learning", "full"))
                else:
                    clauses.append(f"t.{key}=?")
                    args.append(value)
        if condition.get("copy_ids"):
            ids = [int(pk) for pk in condition["copy_ids"]]
            clauses.append("t.id IN (" + ",".join(map(str, ids)) + ")")
        if condition.get("favorite") == 1:
            clauses.append("f.value='1'")
        if condition.get("name") and condition["name"].strip():
            value = "%" + condition["name"].strip() + "%"
            clauses.append("(t.name LIKE ? OR p.name LIKE ? OR t.domain LIKE ?)")
            args.extend([value]*3)
        restrict_table_ids(clauses, args, condition.get("_table_ids"), "t.id")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        base = """ FROM tb_task_tmpl t LEFT JOIN tb_project p ON p.id=t.project_id
            LEFT JOIN tb_node n ON n.id=t.start_node_id
            LEFT JOIN tb_crm_template_origin o ON o.template_id=t.id
            LEFT JOIN tb_crm_installations i ON i.template_id=t.id
            LEFT JOIN tb_user_preference f ON f.key='favorite:' || t.id
            LEFT JOIN tb_user_preference r ON r.key='recent:' || t.id"""
        with self.dao.get_db_connection() as conn:
            conn.execute("BEGIN")
            total = conn.execute("SELECT COUNT(*)"+base+where,args).fetchone()[0]
            sql = """SELECT t.*,p.name AS project_name,n.name AS start_node_name,CASE WHEN f.value='1' THEN '★' ELSE '' END AS favorite,
                CASE WHEN i.template_id IS NOT NULL THEN 'CRM 正式版'
                     WHEN o.formal=1 THEN 'CRM 历史关联'
                     WHEN o.formal=0 THEN '本地副本' ELSE '本地模板' END AS crm_origin,
                COALESCE(r.value,'') AS recent_used""" + base + where
            columns = {
                "id": "t.id", "name": "t.name", "project_name": "p.name",
                "start_node_name": "n.name", "status": "t.status",
            }
            sql += table_order_by(
                condition.get("_table_sort"), columns,
                "CASE WHEN f.value='1' THEN 0 ELSE 1 END, "
                "COALESCE(r.value,'') DESC, t.id DESC",
                "t.id",
            )
            if size > 0:
                sql += " LIMIT ? OFFSET ?"
                args.extend((size,(max(page,1)-1)*size))
            return [dict(r, business_type=canonical_type(r["business_type"]))
                    for r in conn.execute(sql,args)],total

    @staticmethod
    def _template(conn, template_id):
        row = conn.execute("SELECT * FROM tb_task_tmpl WHERE id=?",(template_id,)).fetchone()
        if not row:
            raise BusinessException("模板不存在，请刷新")
        return dict(row)

    @staticmethod
    def _basic_fields(conn, data, template_id=None):
        name=str(data.get("name") or "").strip()
        domain=str(data.get("domain") or "").strip()
        task_type=canonical_type(data.get("business_type"))
        if not name or not domain or not task_type:
            raise BusinessException("名称、域名和任务类型不能为空")
        if task_type not in type_labels(available_only=True):
            existing=conn.execute("SELECT business_type FROM tb_task_tmpl WHERE id=?", (template_id,)).fetchone()
            if not existing or canonical_type(existing[0]) != task_type:
                raise BusinessException("请选择已启用的任务类型")
        project = conn.execute("SELECT archived FROM tb_project WHERE id=?", (data.get("project_id"),)).fetchone()
        if not project:
            raise BusinessException("请选择有效项目")
        if project[0] and not conn.execute("SELECT 1 FROM tb_task_tmpl WHERE id=? AND project_id=?",
                                           (template_id,data["project_id"])).fetchone():
            raise BusinessException("项目已归档，请选择启用中的项目")
        if conn.execute("SELECT 1 FROM tb_task_tmpl WHERE name=? AND (? IS NULL OR id<>?)",
                        (name,template_id,template_id)).fetchone():
            raise BusinessException("模板名称已存在")
        start_mode=int(data.get("start_mode",1))
        if start_mode not in (0,1):
            raise BusinessException("启动模式无效")
        return {"name":name,"domain":domain,"business_type":task_type,"project_id":data["project_id"],
                "login_interval":convert(REGISTRY.get("default_login_interval"),data.get("login_interval",0)),
                "start_mode":start_mode,
                "is_quit_browser_when_finished":int(convert(REGISTRY.get("is_quit_browser_when_finished"),
                                                            data.get("is_quit_browser_when_finished",0)))}

    def create_draft(self,data):
        with self.dao.get_db_connection(write=True) as conn:
            fields=self._basic_fields(conn,data)
            return conn.execute(f"""INSERT INTO tb_task_tmpl({','.join(fields)},status)
                VALUES({','.join('?' for _ in fields)},0)""",tuple(fields.values())).lastrowid

    def update_basic(self,template_id,data):
        from src.frame.services.crm_review import formal, fork
        if formal(self.dao, template_id):
            with self.dao.get_db_connection() as conn:
                original = self._template(conn, template_id)
            name = data.get("name")
            fork(self, template_id, name if name != original["name"] else None, data)
            return True
        with self.dao.get_db_connection(write=True) as conn:
            previous=self._template(conn,template_id)
            fields=self._basic_fields(conn,{**previous,**data},template_id)
            conn.execute(f"""UPDATE tb_task_tmpl SET {','.join(k+'=?' for k in fields)},
                update_time=CURRENT_TIMESTAMP WHERE id=?""",(*fields.values(),template_id))
        return True

    @staticmethod
    def _next_copy_name(conn, original_name, reserved=()):
        prefix = f"{original_name}（副本"
        existing = {row[0] for row in conn.execute(
            "SELECT name FROM tb_task_tmpl WHERE instr(name, ?) = 1", (prefix,)
        )}
        name = f"{prefix}）"
        number = 2
        while name in existing or name in reserved:
            name = f"{prefix}{number}）"
            number += 1
        return name

    def suggest_copy_name(self, template_id):
        with self.dao.get_db_connection() as conn:
            original = self._template(conn, template_id)
            return self._next_copy_name(conn, original["name"])

    def copy(self, template_id, name=None):
        name = name.strip() if name is not None else None
        if name == "":
            raise BusinessException("请输入新模板名称")
        from src.frame.services.crm_review import origin, fork
        with self.dao.get_db_connection() as conn:
            tracked = origin(conn, template_id)
        if tracked:
            return fork(self, template_id, name)
        with self.dao.get_db_connection(write=True) as conn:
            original = self._template(conn,template_id)
            if conn.execute("SELECT 1 FROM tb_project WHERE id=? AND archived=1", (original["project_id"],)).fetchone():
                raise BusinessException("项目已归档，请先启用项目再复制模板")
            if name is None:
                name = self._next_copy_name(conn, original["name"])
            elif conn.execute("SELECT 1 FROM tb_task_tmpl WHERE name=?",(name,)).fetchone():
                raise BusinessException("模板名称已存在")
            validate_links(conn, template_id)
            config = TaskTmplConfigDAO._read(conn,template_id)
            # 节点库仍由各模板共享；复制的是模板绑定和其独立参数、执行关系。
            fields = ("project_id","domain","business_type","login_interval","is_quit_browser_when_finished",
                      "start_mode","start_node_id")
            values = [original[key] for key in fields]
            new_id = conn.execute(f"""INSERT INTO tb_task_tmpl(name,{','.join(fields)},status)
                VALUES({','.join('?' for _ in range(len(fields)+2))})""",
                (name,*values,0)).lastrowid
            conn.execute("""INSERT INTO tb_task_tmpl_node_mapping(task_tmpl_id,node_id,pre_node_id,next_node_id,node_params)
                SELECT ?,node_id,pre_node_id,next_node_id,node_params FROM tb_task_tmpl_node_mapping WHERE task_tmpl_id=?""",
                (new_id,template_id))
            if conn.execute("SELECT 1 FROM tb_task_tmpl_config WHERE task_tmpl_id=?",(template_id,)).fetchone():
                conn.execute("INSERT INTO tb_task_tmpl_config(task_tmpl_id,task_tmpl_global_config_json) VALUES (?,?)",
                             (new_id,json.dumps(config,ensure_ascii=False)))
            conn.execute("""INSERT INTO tb_workflow_layout(task_tmpl_id,positions)
                SELECT ?,positions FROM tb_workflow_layout WHERE task_tmpl_id=?""",(new_id,template_id))
            validate_links(conn,new_id)
            return new_id

    @staticmethod
    def _legacy_origin(conn, template_id):
        row = conn.execute("""SELECT t.id,t.name,t.update_time,o.crm_key,o.revision,o.formal,
                    i.template_id IS NOT NULL AS installed
                FROM tb_task_tmpl t LEFT JOIN tb_crm_template_origin o ON o.template_id=t.id
                LEFT JOIN tb_crm_installations i ON i.template_id=t.id WHERE t.id=?""",
                (template_id,)).fetchone()
        if row and row["installed"]:
            raise BusinessException("CRM 下发版本，请通过下发管理处理")
        if not row or row["formal"] != 1:
            raise BusinessException("没有可解除的 CRM 历史关联，请刷新模板列表")
        return dict(row)

    def legacy_origin(self, template_id):
        with self.dao.get_db_connection() as conn:
            return self._legacy_origin(conn, template_id)

    def unlink_legacy_origin(self, confirmed):
        """Only detach the exact legacy registration the operator confirmed."""
        with self.dao.get_db_connection(write=True) as conn:
            if self._legacy_origin(conn, confirmed["id"]) != confirmed:
                raise BusinessException("模板或 CRM 关联已变更，请刷新后重试")
            conn.execute("DELETE FROM tb_crm_template_origin WHERE template_id=? AND formal=1",
                         (confirmed["id"],))
            conn.execute("UPDATE tb_task_tmpl SET status=0 WHERE id=? AND status=2", (confirmed["id"],))

    def deletion_plan(self, rows, *, commit=False):
        """Recheck the exact confirmed selection under the SQLite write lock."""
        expected = {int(r["id"]): r for r in rows}
        ready, skipped = [], []
        with self.dao.get_db_connection(write=commit) as conn:
            if not commit:
                conn.execute("BEGIN")
            ids = sorted(expected)
            for start in range(0, len(ids), 400):
                chunk = ids[start:start+400]
                marks = ",".join("?" for _ in chunk)
                records = {r["id"]: dict(r) for r in conn.execute(f"""
                    SELECT t.id,t.name,t.status,t.update_time,o.formal,i.template_id IS NOT NULL installed
                    FROM tb_task_tmpl t LEFT JOIN tb_crm_template_origin o ON o.template_id=t.id
                    LEFT JOIN tb_crm_installations i ON i.template_id=t.id
                    WHERE t.id IN ({marks})""", chunk)}
                batches = {}
                states = {0: "待运行", 1: "运行中", 2: "已结束", 3: "已取消"}
                for pk, bid, number, state in conn.execute(f"""
                        SELECT task_tmpl_id,id,batch_no,execute_status FROM tb_task_batch
                        WHERE task_tmpl_id IN ({marks}) ORDER BY id""", chunk):
                    batches.setdefault(pk, {}).setdefault(state, []).append(f"#{bid} {number}")
                for pk in chunk:
                    old, row = expected[pk], records.get(pk)
                    if not row:
                        skipped.append(f"#{pk} {old['name']} · 模板已不存在")
                        continue
                    reasons = []
                    if row["installed"]:
                        reasons.append("CRM 正式版，请通过下发管理处理")
                    elif row["formal"]:
                        reasons.append("仅有 CRM 历史关联，核实后可在「模板操作」中解除")
                    if any(k in old and old[k] != row[k] for k in ("name", "status", "update_time")):
                        reasons.append("模板已变更，请刷新后重试")
                    if pk in batches:
                        groups = batches[pk]
                        total = sum(map(len, groups.values()))
                        reasons.append(f"关联批次共 {total} 个，保留任务历史，可改为停用")
                        reasons.extend(f"  {states.get(state, '未知状态')} {len(items)} 个　" + "、".join(items)
                                       for state, items in groups.items())
                    if reasons:
                        skipped.append(f"#{pk} {old['name']} · " + "\n".join(reasons))
                    else:
                        ready.append(row)
            if commit:
                conn.executemany("DELETE FROM tb_user_preference WHERE key=?",
                                 [(prefix+str(r["id"]),) for r in ready for prefix in ("favorite:", "recent:", "execution-policy:")])
                conn.executemany("DELETE FROM tb_task_tmpl WHERE id=?", [(r["id"],) for r in ready])
        return ready, skipped

    def set_status(self, ids, status):
        if status not in (0, 1):
            raise BusinessException("模板状态无效")
        ids = list(dict.fromkeys(ids))
        if not ids:
            return
        with self.dao.get_db_connection(write=True) as conn:
            for template_id in ids:
                require_local(conn, template_id)
                row = self._template(conn, template_id)
                if status == 1:
                    nodes = validate_links(conn,template_id)
                    if row["start_node_id"] not in {n["node_id"] for n in nodes}:
                        raise BusinessException(f"模板「{row['name']}」请先配置起点")
                conn.execute("UPDATE tb_task_tmpl SET status=?,update_time=CURRENT_TIMESTAMP WHERE id=?",
                             (status,template_id))

    def toggle_favorite(self, template_id):
        with self.dao.get_db_connection(write=True) as conn:
            self._template(conn,template_id)
            key = f"favorite:{template_id}"
            row = conn.execute("SELECT value FROM tb_user_preference WHERE key=?",(key,)).fetchone()
            flag = not (row and row[0]=="1")
            conn.execute("""INSERT INTO tb_user_preference(key,value) VALUES(?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value""",(key,"1" if flag else "0"))
            return flag

    def defaults(self, template_id):
        with self.dao.get_db_connection() as conn:
            conn.execute("BEGIN")
            row = self._template(conn,template_id)
            raw = TaskTmplConfigDAO._read(conn,template_id)
            global_values = {r["key"]:r["value"] for r in conn.execute("SELECT key,value FROM tb_data_dict")
                             if not is_system_key(r["key"])}
        resolver = ConfigResolver()
        inherited = resolver.resolve(global_values)
        effective = resolver.resolve(global_values,raw,template_fields=row)
        return row,raw,global_values,inherited,effective

    def raw_config(self, template_id):
        with self.dao.get_db_connection() as conn:
            self._template(conn,template_id)
            row=conn.execute("SELECT task_tmpl_global_config_json FROM tb_task_tmpl_config WHERE task_tmpl_id=?",
                             (template_id,)).fetchone()
            return row[0] if row else "{}"

    def repair_raw(self,template_id,expected,replacement):
        config=config_object(replacement,"模板高级参数")
        if any(is_system_key(key) for key in config):
            raise BusinessException("模板参数不能包含系统状态")
        with self.dao.get_db_connection(write=True) as conn:
            template=self._template(conn,template_id)
            row=conn.execute("SELECT task_tmpl_global_config_json FROM tb_task_tmpl_config WHERE task_tmpl_id=?",
                             (template_id,)).fetchone()
            if (row[0] if row else "{}")!=expected:
                raise BusinessException("模板原始配置已变化，请重新打开")
            globals_now={r["key"]:r["value"] for r in conn.execute("SELECT key,value FROM tb_data_dict")
                         if not is_system_key(r["key"])}
            ConfigResolver().resolve(globals_now,config,template_fields=template)
            conn.execute("""INSERT INTO tb_task_tmpl_config(task_tmpl_id,task_tmpl_global_config_json) VALUES (?,?)
                ON CONFLICT(task_tmpl_id) DO UPDATE SET task_tmpl_global_config_json=excluded.task_tmpl_global_config_json,
                update_time=CURRENT_TIMESTAMP""",(template_id,json.dumps(config,ensure_ascii=False,allow_nan=False)))

    def save_defaults(self, template_id, expected_row, expected_raw, expected_global, overrides, inherit, custom):
        """模板表旧字段与模板 JSON 的映射与批次解析兼容。"""
        with self.dao.get_db_connection(write=True) as conn:
            row = self._template(conn,template_id)
            raw = TaskTmplConfigDAO._read(conn,template_id)
            globals_now = {r["key"]:r["value"] for r in conn.execute("SELECT key,value FROM tb_data_dict")
                           if not is_system_key(r["key"])}
            if raw != expected_raw or any(row[k]!=expected_row[k] for k in
                                         ("login_interval","is_quit_browser_when_finished")) or globals_now != expected_global:
                raise BusinessException("模板或全局默认值已改变，请重新打开后编辑")
            config = {k:deepcopy(v) for k,v in raw.items() if REGISTRY.get(k) or k=="login_interval"}
            for key,value in custom.items():
                if is_system_key(key) or REGISTRY.get(key) or key=="login_interval":
                    raise BusinessException(f"{key} 请通过对应参数编辑")
                config[key] = deepcopy(value)
            interval = row["login_interval"]
            quit_browser = row["is_quit_browser_when_finished"]
            for key in inherit:
                field = REGISTRY.get(key)
                if not field or TEMPLATE not in field.scopes:
                    raise BusinessException(f"参数 {key} 不支持模板设置")
                config.pop(key,None)
                if key=="default_login_interval":
                    interval=0
                    config.pop("login_interval",None)
                elif key=="is_quit_browser_when_finished":
                    quit_browser=int(field.default)
            for key,value in overrides.items():
                field=REGISTRY.get(key)
                if not field or TEMPLATE not in field.scopes:
                    raise BusinessException(f"参数 {key} 不支持模板设置")
                value=convert(field,value)
                if key=="default_login_interval":
                    interval=value
                    config.pop("login_interval",None)
                    if value==0:
                        config[key]=0
                    else:
                        config.pop(key,None)
                elif key=="is_quit_browser_when_finished":
                    quit_browser=int(value)
                    config.pop(key,None)
                else:
                    config[key]=value
            # 清除继承/覆盖时对应的嵌套旧浏览器字段，避免旧值悄悄生效。
            from src.frame.config.config_registry import DRIVER_KEYS
            nested = config.get("driver_config")
            if nested is not None:
                nested = config_object(nested,"浏览器配置")
                for key in set(overrides)|set(inherit):
                    if key in DRIVER_KEYS:
                        nested.pop(key,None)
                if nested:
                    config["driver_config"] = nested
                else:
                    config.pop("driver_config",None)
            candidate={**row,"login_interval":interval,"is_quit_browser_when_finished":quit_browser}
            ConfigResolver().resolve(globals_now,config,template_fields=candidate)
            conn.execute("""UPDATE tb_task_tmpl SET login_interval=?,is_quit_browser_when_finished=?,
                update_time=CURRENT_TIMESTAMP WHERE id=?""",(interval,quit_browser,template_id))
            conn.execute("""INSERT INTO tb_task_tmpl_config(task_tmpl_id,task_tmpl_global_config_json) VALUES (?,?)
                ON CONFLICT(task_tmpl_id) DO UPDATE SET task_tmpl_global_config_json=excluded.task_tmpl_global_config_json,
                update_time=CURRENT_TIMESTAMP""",(template_id,json.dumps(config,ensure_ascii=False,allow_nan=False)))
