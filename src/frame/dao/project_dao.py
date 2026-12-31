from typing import Dict, Optional, Any, List, Tuple

from src.frame.common.decorator.singleton import singleton
from src.frame.common.exceptions import BusinessException
from src.frame.dao.base_db import BaseDB
from src.frame.dao.table_order import restrict_table_ids, table_order_by
from src.frame.dao.task_tmpl_dao import TaskTmplDAO


@singleton
class ProjectDAO(BaseDB):
    """tb_project 表专属操作类"""

    def get_init_sql(self) -> str:
        """返回完整的建表/索引/触发器SQL"""
        sql = """
CREATE TABLE IF NOT EXISTS tb_project (
    id INTEGER PRIMARY KEY AUTOINCREMENT,  -- 数据库自增主键（内部关联用）
    name TEXT NOT NULL,
    remark TEXT DEFAULT '',
    create_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    update_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""
        return sql.strip()

    def add_one(self, project_info: Dict[str, Any]) -> int | None:
        if not project_info.get("name") or not project_info.get("name").strip():
            raise BusinessException("请填写项目名称！")
        if self.get_by_name(project_info["name"]):
            raise BusinessException("该项目已存在！")

        with self.get_db_connection(write=True) as conn:
            if not conn.execute("SELECT 1 FROM pragma_table_info('tb_project') WHERE name='archived'").fetchone():
                return conn.execute("INSERT INTO tb_project(name,remark) VALUES(?,?)",
                                    (project_info["name"], project_info.get("remark",""))).lastrowid
            info = self._validated(conn, project_info)
            return conn.execute("""INSERT INTO tb_project(name,code,description,remark,archived)
                VALUES(?,?,?,?,?)""", (info["name"],info["code"],info["description"],info["remark"],info["archived"])).lastrowid

    @staticmethod
    def _validated(conn, info, previous=None):
        name = (info.get("name") or "").strip()
        code = (info.get("code") or "").strip() or None
        if not name or len(name)>150 or len(code or "")>64:
            raise BusinessException("请填写项目名称（最多 150 字），编号限 64 字")
        if previous and previous["code"] and code != previous["code"]:
            raise BusinessException("已登记编号不能更改")
        if conn.execute("SELECT id FROM tb_project WHERE (name=? OR code=?) AND id<>?",
                        (name,code,previous["id"] if previous else -1)).fetchone():
            raise BusinessException("项目名称或编号已存在")
        for key in ("description", "remark"):
            if len(info.get(key) or "") > 500 and (not previous or previous[key]!=info[key]):
                raise BusinessException("说明或备注最多 500 字")
        if info.get("archived",0) not in (0,1):
            raise BusinessException("项目状态无效")
        return dict(name=name,code=code,description=info.get("description") or "",
                    remark=info.get("remark") or "",archived=info.get("archived",0))

    def get_by_name(self, project_name: str) -> Optional[Dict[str, Any]]:
        sql = """SELECT * FROM tb_project WHERE name = ?"""
        with self.get_db_connection() as conn:
            row = conn.execute(sql, (project_name,)).fetchone()
            node = self.dict_from_row(row)
        return node

    def get_by_id(self, project_id: str) -> Optional[Dict[str, Any]]:
        sql = "SELECT * FROM tb_project WHERE id = ?"
        with self.get_db_connection() as conn:
            row = conn.execute(sql, (project_id,)).fetchone()
            node = self.dict_from_row(row)
        return node

    def delete_one(self, project_id: int) -> bool:
        """删除项目时，先检查该项目是否被任务引用，如果被引用则不允许删除"""
        if any([len(row) != 0 for row in TaskTmplDAO().get_by_project_id(project_id)]):
            self.logger.error(f"删除项目失败 | 项目ID：{project_id} 正在被任务引用，请先解除引用关系")
            return False

        sql = """DELETE FROM tb_project WHERE id = ?"""
        try:
            with self.get_db_connection() as conn:
                conn.execute(sql, (project_id,))
            return True
        except:
            self.logger.exception(f"删除项目失败 | 项目ID：{project_id}")
            return False

    def update_by_id(self, project_id: str, update_info: Dict[str, Any]):
        """
        通用项目更新方法【推荐】：支持更新任意字段（主键id除外）
        :param project_id: 项目主键ID（必传，不可修改）
        :param update_info: 待更新字段字典，支持：name/remark
        :return: 操作结果 True/False
        """
        # 1. 安全校验：禁止修改主键ID
        if "id" in update_info:
            raise ValueError("项目主键ID不可修改！")

        with self.get_db_connection(write=True) as conn:
            previous = conn.execute("SELECT * FROM tb_project WHERE id=?", (project_id,)).fetchone()
            if not previous:
                raise BusinessException("项目不存在，请刷新")
            info = self._validated(conn, {**dict(previous), **update_info}, previous)
            conn.execute("""UPDATE tb_project SET name=?,code=?,description=?,remark=?,archived=?,
                update_time=datetime('now','localtime') WHERE id=?""",
                (info["name"],info["code"],info["description"],info["remark"],info["archived"],project_id))
        return True

    @staticmethod
    def _list_filters(name, ids, archived):
        clauses, params = [], []
        if name and name.strip():
            clauses.append("(name LIKE ? OR code LIKE ?)")
            params.extend([f"%{name.strip()}%"] * 2)
        if archived in (0, 1):
            clauses.append("archived=?")
            params.append(archived)
        restrict_table_ids(clauses, params, ids)
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), params

    def get_total_count(self, name: Optional[str] = None, *, ids=None, archived=None) -> int:
        where, params = self._list_filters(name, ids, archived)
        with self.get_db_connection() as conn:
            return conn.execute("SELECT COUNT(*) FROM tb_project" + where, params).fetchone()[0]

    def get_list_by_page(self, page_num=1, page_size=10, name=None, *, order=None, ids=None, archived=None) -> List[Dict]:
        where, params = self._list_filters(name, ids, archived)
        size = page_size if 1 <= page_size <= 100 else 10
        columns = {field: field for field in ("id", "name", "code", "archived", "create_time", "update_time")}
        sort_sql = table_order_by(order, columns, "create_time DESC, id DESC")
        sql = ("SELECT *, (SELECT COUNT(*) FROM tb_task_tmpl t WHERE t.project_id=tb_project.id) template_count "
               "FROM tb_project") + where + sort_sql + " LIMIT ? OFFSET ?"
        with self.get_db_connection() as conn:
            rows = conn.execute(sql, (*params, size, (max(1, page_num) - 1) * size)).fetchall()
        return [self.dict_from_row(row) for row in rows]

    def get_page_data(self, page_num=1, page_size=10, name=None, *, order=None, ids=None, archived=None):
        total = self.get_total_count(name, ids=ids, archived=archived)
        rows = self.get_list_by_page(page_num, page_size, name, order=order, ids=ids, archived=archived)
        return rows, total

    def get_all(self) -> List[Dict[str, Any]]:
        sql = """SELECT * FROM tb_project"""
        with self.get_db_connection() as conn:
            rows = conn.execute(sql).fetchall()
            rows_ = [self.dict_from_row(row) for row in rows]
            return rows_

    def delete_by_ids(self, project_ids: List[int]):
        with self.get_db_connection() as conn:
            project_ids_placeholders = ','.join(['?'] * len(project_ids))
            sql = """select * from tb_task_tmpl where project_id in (%s)""" % project_ids_placeholders
            rows = conn.execute(sql, project_ids).fetchall()
            task_list = [self.dict_from_row(row) for row in rows]
            if any([len(task)>0 for task in task_list]):
                raise BusinessException(f"项目ID：{project_ids} 正在被任务引用，请先解除引用关系")
            sql = """DELETE FROM tb_project WHERE id IN (%s)""" % project_ids_placeholders
            conn.execute(sql, project_ids)