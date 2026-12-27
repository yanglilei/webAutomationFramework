from typing import Dict, List, Optional, Any, Tuple
from uuid import uuid4

from src.frame.common.decorator.singleton import singleton
from src.frame.common.exceptions import BusinessException
from src.frame.dao.base_db import BaseDB, config_object
from src.frame.services import template_package as wire
from src.frame.dao.table_order import restrict_table_ids, table_order_by
from src.frame.dao.task_node_mapping_dao import mapping_rows, validate_links


@singleton
class NodeDAO(BaseDB):
    """tb_node 表专属操作类"""

    def get_init_sql(self) -> str:
        """返回完整的建表/索引/触发器SQL"""
        sql = """
CREATE TABLE IF NOT EXISTS tb_node (
    id INTEGER PRIMARY KEY AUTOINCREMENT,  -- 数据库自增主键（内部关联用）
    code TEXT NOT NULL UNIQUE,        -- 节点编号，用于节点版本和模板交换
    name TEXT NOT NULL,
    component_path TEXT NOT NULL,
    type TEXT NOT NULL,  -- 节点类型。login/enter_course/monitor/score/choose_course/exam/upload/download/collect
    description TEXT DEFAULT '',
    node_params TEXT NOT NULL DEFAULT '{}',
    node_fields TEXT NOT NULL DEFAULT '[]',
    status INTEGER NOT NULL DEFAULT 1,  -- ✅ 新增：0-停用，1-启用
    create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    update_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_tb_node_type ON tb_node(type);
CREATE INDEX IF NOT EXISTS idx_tb_code ON tb_node(code); -- 业务码加唯一索引
CREATE INDEX IF NOT EXISTS idx_tb_node_status ON tb_node(status); -- 新增状态索引，方便筛选启用节点
"""
        return sql.strip()

    def add_one(self, node_info: Dict[str, Any], *, require_archive=False) -> int:
        code = node_info.get("code") or f"node_{uuid4().hex}"
        sql = """INSERT INTO tb_node (code, name, component_path, type, description, node_params, node_fields)
                 VALUES (?, ?, ?, ?, ?, ?, ?)"""
        params = (code, node_info["name"], node_info["component_path"], node_info["type"],
                  node_info.get("description", ""), self.json_serialize(config_object(node_info.get("node_params"), "节点参数")),
                  self.json_serialize(wire.read_node_fields(node_info.get("node_fields", []))))
        with self.get_db_connection(write=True) as conn:
            from src.frame.services.component_library import validate_node
            if conn.execute("SELECT 1 FROM tb_node WHERE code=?", (code,)).fetchone():
                raise BusinessException(f"新增节点失败 | 节点编号：{code} 已存在")
            validate_node(conn, params[2], params[3], params[-2], node_fields=params[-1], require_archive=require_archive)
            return conn.execute(sql, params).lastrowid

    def get_by_id(self, node_id: str) -> Optional[Dict[str, Any]]:
        sql = "SELECT * FROM tb_node WHERE id = ?"
        with self.get_db_connection() as conn:
            row = conn.execute(sql, (node_id,)).fetchone()
            node = self.dict_from_row(row)
            if node: node["node_params"] = config_object(node["node_params"], f"节点 {node['id']} 参数")
        return node

    def get_by_task_tmpl_id(self, task_tmpl_id: int, *, raw=False):
        with self.get_db_connection() as conn:
            if raw:
                return mapping_rows(conn, task_tmpl_id)
            return validate_links(conn, task_tmpl_id)

    def get_list(self, node_type: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM tb_node"
        params = []
        if node_type: sql += " WHERE type = ?"; params.append(node_type)
        with self.get_db_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        node_list = [self.dict_from_row(row) for row in rows]
        for node in node_list: node["node_params"] = config_object(node["node_params"], f"节点 {node['id']} 参数")
        return node_list

    def get_by_code(self, code: str) -> Optional[Dict[str, Any]]:
        sql = "SELECT * FROM tb_node WHERE code = ?"
        with self.get_db_connection() as conn:
            row = conn.execute(sql, (code,)).fetchone()
            node = self.dict_from_row(row)
            if node: node["node_params"] = config_object(node["node_params"], f"节点 {node['id']} 参数")
        return node

    def delete_node(self, node_id: str) -> bool:
        return self.delete_by_ids([node_id])

    def history(self, node_id):
        with self.get_db_connection() as conn:
            return [dict(r) for r in conn.execute("""SELECT n.*,COUNT(DISTINCT m.task_tmpl_id) AS templates
                FROM tb_node n LEFT JOIN tb_task_tmpl_node_mapping m ON n.id=m.node_id
                WHERE COALESCE(n.series_code,n.code)=(SELECT COALESCE(series_code,code) FROM tb_node WHERE id=?)
                GROUP BY n.id ORDER BY n.revision DESC""", (node_id,))]

    def save_revision(self, node_id, values, *, require_archive=False):
        from src.frame.services.component_library import validate_node
        from src.frame.services.template_package import canonical
        with self.get_db_connection(write=True) as conn:
            row = conn.execute("SELECT * FROM tb_node WHERE id=?", (node_id,)).fetchone()
            if not row:
                raise BusinessException("节点已移除，请刷新")
            code = row["series_code"] or row["code"]
            last = conn.execute("SELECT MAX(revision) FROM tb_node WHERE COALESCE(series_code,code)=?",
                                (code,)).fetchone()[0]
            if row["revision"] != last:
                raise BusinessException("节点已有新版，请刷新后基于最新版本编辑")
            if values.get("code",code) != code:
                raise BusinessException("节点编号不可更改，请使用复制节点")
            if conn.execute("""SELECT 1 FROM tb_task_tmpl_node_mapping m JOIN tb_crm_template_origin o
                      ON m.task_tmpl_id=o.template_id WHERE m.node_id=? AND o.formal=1""",(node_id,)).fetchone():
                raise BusinessException("正式版正在使用此节点，请修改副本节点")
            params = config_object(values.get("node_params",row["node_params"]), "节点参数")
            fields = wire.read_node_fields(values.get("node_fields", row["node_fields"]))
            data = {**dict(row), **values}
            if data["status"] not in (0,1):
                raise BusinessException("节点状态无效")
            validate_node(conn, data["component_path"], data["type"], params, node_fields=fields,
                          require_archive=require_archive)
            if (all(data[k] == row[k] for k in ("component_path","name","type","description","status"))
                    and canonical(config_object(row["node_params"],"节点参数")) == canonical(params)
                    and canonical(wire.read_node_fields(row["node_fields"])) == canonical(fields)):
                return node_id
            received = row["received_definition"] if data["component_path"] == row["component_path"] else None
            if received:
                from src.frame.services.template_package import check_component
                try:
                    check_component(wire.node_definition(config_object(received,"组件定义"), fields, data["type"]),
                                    data["type"], params)
                except ValueError as exc:
                    raise BusinessException(str(exc)) from exc
            return conn.execute("""INSERT INTO tb_node
                (code,series_code,revision,name,type,component_path,description,status,node_params,node_fields,received_definition)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""", ("rev_"+uuid4().hex,code,last+1,data["name"],data["type"],
                data["component_path"],data["description"],data["status"],self.json_serialize(params),
                self.json_serialize(fields),received)).lastrowid

    def update_by_id(self, node_id: str, update_info: Dict[str, Any]) -> bool:
        allowed = {"name", "code", "type", "component_path", "description", "node_params", "node_fields", "status"}
        if not update_info or not update_info.keys() <= allowed:
            raise BusinessException("节点修改字段无效")
        fields = dict(update_info)
        if "node_params" in fields:
            fields["node_params"] = self.json_serialize(config_object(fields["node_params"], "节点参数"))
        if "node_fields" in fields:
            fields["node_fields"] = self.json_serialize(wire.read_node_fields(fields["node_fields"]))
        with self.get_db_connection(write=True) as conn:
            assignments = ", ".join(f"{key}=?" for key in fields)
            result = conn.execute(f"""UPDATE tb_node SET {assignments},
                update_time=datetime('now','localtime') WHERE id=?""", (*fields.values(), node_id))
            if not result.rowcount:
                raise BusinessException(f"节点 {node_id} 不存在")
            from src.frame.services.component_library import validate_node
            current = conn.execute("SELECT * FROM tb_node WHERE id=?", (node_id,)).fetchone()
            validate_node(conn, current["component_path"], current["type"], current["node_params"],
                          node_fields=current["node_fields"])
            if fields.keys() & {"node_fields", "node_params", "component_path", "type"}:
                for row in conn.execute("SELECT task_tmpl_id FROM tb_task_tmpl_node_mapping WHERE node_id=?",
                                        (node_id,)):
                    validate_links(conn, row[0], edited={int(node_id)})
        return True

    def delete_by_ids(self, node_ids: List[int]):
        if not node_ids:
            return True
        with self.get_db_connection(write=True) as conn:
            marks = ",".join("?" for _ in node_ids)
            if conn.execute(f"""SELECT 1 FROM tb_node n JOIN tb_node peer
                    ON COALESCE(peer.series_code,peer.code)=COALESCE(n.series_code,n.code)
                    WHERE n.id IN ({marks}) AND n.id<>peer.id LIMIT 1""", node_ids).fetchone():
                raise BusinessException("节点已有版本记录，请使用停用保留历史")
            used = conn.execute(f"""SELECT task_tmpl_id FROM tb_task_tmpl_node_mapping
                WHERE node_id IN ({marks}) OR pre_node_id IN ({marks}) OR next_node_id IN ({marks})
                UNION ALL SELECT id FROM tb_task_tmpl WHERE start_node_id IN ({marks}) LIMIT 1""",
                                list(node_ids) * 4).fetchone()
            if used:
                raise BusinessException(f"节点正在被模板 {used[0]} 引用，请先解除引用")
            conn.execute(f"DELETE FROM tb_node WHERE id IN ({marks})", node_ids)
        return True

    def update_status(self, node_id: str, status: int) -> bool:
        """
        快捷方法：单独更新节点启用/停用状态【高频使用】
        :param node_id: 节点ID
        :param status: 0=停用，1=启用
        :return: 操作结果 True/False
        """
        if status not in [0, 1]:
            raise ValueError("节点状态仅支持 0(停用) / 1(启用)")
        sql = "UPDATE tb_node SET status = ? WHERE id = ?"
        try:
            with self.get_db_connection() as conn:
                conn.execute(sql, (status, node_id))
            return True
        except:
            self.logger.exception(f"更新节点失败 | 节点编号：{node_id}")
            return False

    @staticmethod
    def _filters(node_type=None, name=None, code=None, project=None, ids=None):
        clauses, params = [], []
        if node_type and node_type.strip():
            clauses.append("type = ?")
            params.append(node_type.strip())
        if name and name.strip():
            clauses.append("(name LIKE ? OR component_path LIKE ?)")
            params.extend([f"%{name.strip()}%"] * 2)
        if code and code.strip():
            clauses.append("COALESCE(series_code,code) LIKE ?")
            params.append(f"%{code.strip()}%")
        if not project or not project.strip():
            clauses.append("revision=(SELECT MAX(r.revision) FROM tb_node r WHERE COALESCE(r.series_code,r.code)=COALESCE(tb_node.series_code,tb_node.code))")
        if project and project.strip():
            clauses.append("""id IN (
                SELECT m.node_id FROM tb_task_tmpl_node_mapping m
                JOIN tb_task_tmpl t ON t.id=m.task_tmpl_id
                JOIN tb_project p ON p.id=t.project_id WHERE p.name LIKE ?)""")
            params.append(f"%{project.strip()}%")
        restrict_table_ids(clauses, params, ids)
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), params

    def get_total_count(self, node_type=None, name=None, code=None, project=None, *, ids=None) -> int:
        where, params = self._filters(node_type, name, code, project, ids)
        with self.get_db_connection() as conn:
            return conn.execute("SELECT COUNT(*) FROM tb_node" + where, params).fetchone()[0]

    def get_list_by_page(self, page_num=1, page_size=10, node_type=None, name=None, code=None,
                         project=None, *, order=None, ids=None) -> List[Dict[str, Any]]:
        where, params = self._filters(node_type, name, code, project, ids)
        size = page_size if 1 <= page_size <= 100 else 10
        columns = {field: field for field in ("id", "name", "revision", "status", "create_time", "update_time")}
        sort_sql = table_order_by(order, columns, "create_time DESC, id DESC")
        sql = ("SELECT tb_node.*, COALESCE(series_code, code) AS display_code FROM tb_node"
               + where + sort_sql + " LIMIT ? OFFSET ?")
        with self.get_db_connection() as conn:
            rows = conn.execute(sql, (*params, size, (max(1, page_num)-1)*size))
            return [dict(row,code=row["display_code"]) for row in rows]

    def get_page_data(self, page_num=1, page_size=10, node_type=None, name=None, code=None,
                      project=None, *, order=None, ids=None) -> Tuple[List[Dict[str, Any]], int]:
        total = self.get_total_count(node_type, name, code, project, ids=ids)
        rows = self.get_list_by_page(page_num, page_size, node_type, name, code, project, order=order, ids=ids)
        return rows, total

    def get_all(self) -> List[Dict[str, Any]]:
        sql = """SELECT * FROM tb_node"""
        with self.get_db_connection() as conn:
            rows = conn.execute(sql).fetchall()
            rows_ = [self.dict_from_row(row) for row in rows]
            return rows_
