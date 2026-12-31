"""本地任务执行反馈。只保留最后一次业务读数，与远程设备队列完全隔离。"""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone

PREFERENCE = "progress_log_interval"
TIMEOUT_PREFERENCE = "feedback_timeout_minutes"
interval = 60
timeout_minutes = 20


def load_interval(conn):
    row = conn.execute("SELECT value FROM tb_user_preference WHERE key=?", (PREFERENCE,)).fetchone()
    return max(1, int(row[0])) if row else 60


def load_timeout_minutes(conn):
    row = conn.execute("SELECT value FROM tb_user_preference WHERE key=?", (TIMEOUT_PREFERENCE,)).fetchone()
    return max(1, int(row[0])) if row else 20


@dataclass
class FeedbackRecord:
    """每个 Task 独享，不能放入多账号共享的模板、快照或节点配置。"""
    batch_no: str
    action_id: int
    task_id: str
    account: str
    execution: str = "运行中"
    status: str = ""
    message: str = ""
    step: str = ""
    sampled_at: str = ""
    monitor_started_at: str = ""
    timeout_state: int = 0
    revision: int = 1
    sheet_row: int | None = None

    def enter_monitor(self, at=None):
        if not self.monitor_started_at:
            self.monitor_started_at = at or datetime.now(timezone.utc).isoformat()
            self.timeout_state = 0
            self.revision += 1

    def update(self, status, message, step, at):
        self.status, self.message, self.step, self.sampled_at = status, message, step, at
        self.timeout_state = 0
        self.revision += 1

    def finish(self, execution):
        # 结束只改变执行状态，不改变反馈正文、来源节点和采集时间。
        self.execution = execution
        self.revision += 1


class FeedbackWriter:
    """执行线程内合并变化，后台写入不可变副本。写入失败留待下一轮重试。"""
    def __init__(self, database, logger):
        self.dao = database.task_batch_dao
        self.logger = logger
        self.records = {}
        self.saved = {}
        self.warned = False

    def start(self, task, batch, account, sheet_row=None):
        record = FeedbackRecord(batch["batch_no"], batch["action_id"], task.task_uuid, account)
        record.sheet_row = sheet_row
        self.records[task.task_uuid] = task.feedback_record = record

    def _write(self, rows):
        with self.dao.get_db_connection(write=True) as conn:
            links = [r for r in rows if r.get("sheet_row") is not None]
            if links:
                conn.executemany("""UPDATE tb_local_attempt SET task_id=:task_id
                    WHERE batch_id=(SELECT id FROM tb_task_batch WHERE batch_no=:batch_no)
                    AND action_id=:action_id AND sheet_row=:sheet_row AND task_id IS NULL
                    AND result IS NULL AND NOT EXISTS (
                        SELECT 1 FROM tb_local_account_history WHERE task_id=:task_id)""", links)
            conn.executemany("""INSERT INTO tb_latest_feedback
                (batch_no,action_id,task_id,account,execution,status,message,step,sampled_at,
                 monitor_started_at,timeout_state,revision)
                VALUES (:batch_no,:action_id,:task_id,:account,:execution,:status,:message,:step,:sampled_at,
                        :monitor_started_at,:timeout_state,:revision)
                ON CONFLICT(task_id) DO UPDATE SET execution=excluded.execution,
                status=excluded.status,message=excluded.message,step=excluded.step,
                sampled_at=excluded.sampled_at,monitor_started_at=excluded.monitor_started_at,
                timeout_state=excluded.timeout_state,revision=excluded.revision
                WHERE excluded.revision > tb_latest_feedback.revision""", rows)

    async def flush(self):
        changes = [vars(r).copy() for k,r in self.records.items() if self.saved.get(k) != r.revision]
        if not changes:
            return
        try:
            await asyncio.to_thread(self._write, changes)
        except Exception:
            if not self.warned:
                self.logger.warning("本地反馈暂未保存，请检查本机数据库")
                self.warned = True
            return
        self.warned = False
        for row in changes:
            key = row["task_id"]
            if row["execution"] != "运行中":
                self.records.pop(key, None)
                self.saved.pop(key, None)
            else:
                self.saved[key] = row["revision"]

    async def run(self, stopped):
        while not stopped.is_set():
            try:
                await asyncio.wait_for(stopped.wait(), timeout=1)
            except asyncio.TimeoutError:
                await self.flush()
        # 执行刚结束时可能遇到短暂写锁。有限重试，不让数据库故障阻止批次退出。
        for delay in (0, 0.2, 0.5):
            if not self.records:
                break
            await asyncio.sleep(delay)
            await self.flush()
            if not self.warned:
                break


# 同一 SQL 表达式供列表、工作台和账号详情使用。忽略监控前的读数和已结束的执行。
ELAPSED_SQL = """CASE WHEN r.execution='运行中' AND julianday(r.monitor_started_at) IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM tb_local_dispatch d JOIN tb_task_batch live ON live.id=d.batch_id
        WHERE live.batch_no=r.batch_no AND d.action_id=r.action_id AND d.state<>'running')
    THEN CAST((julianday('now') - max(julianday(r.monitor_started_at),
         coalesce(julianday(r.sampled_at),0))) * 1440 AS INTEGER) END"""


def page(batch="", account="", status="", number=1, size=50, database=None):
    """显示最近一轮，SQL 分页。批次重置 action_id 后不会沿用上一轮反馈。"""
    if database is None:
        from src.frame.dao.db_manager import db
        database = db
    where, args = [], []
    if batch:
        where.append("b.batch_no=?")
        args.append(batch)
    if account:
        where.append("instr(r.account,?)>0")
        args.append(account)
    timeout_only = status == "__timeout__"
    if status and not timeout_only:
        where.append("r.status=?")
        args.append(status)
    with database.task_batch_dao.get_db_connection() as conn:
        threshold = load_timeout_minutes(conn)
        if timeout_only:
            where.append(f"({ELAPSED_SQL}) >= ? AND b.execute_status=1")
            args.append(threshold)
        sql = f"""SELECT r.*,b.task_tmpl_name,
            coalesce(({ELAPSED_SQL}) >= ? AND b.execute_status=1,0) feedback_timeout
            FROM tb_latest_feedback r JOIN tb_task_batch b
            ON b.batch_no=r.batch_no AND b.action_id=r.action_id"""
        where.append("NOT EXISTS (SELECT 1 FROM tb_local_account_history h WHERE h.task_id=r.task_id)")
        if where:
            sql += " WHERE " + " AND ".join(where)
        batches = [row[0] for row in conn.execute("SELECT batch_no FROM tb_task_batch ORDER BY id DESC")]
        rows = conn.execute(sql + " ORDER BY r.id DESC LIMIT ? OFFSET ?",
                            (threshold, *args, size + 1, (number - 1) * size))
        return batches, [dict(row) for row in rows]


def timeout_records(database=None):
    """只查询当前轮次仍在运行的本地账号。"""
    if database is None:
        from src.frame.dao.db_manager import db
        database = db
    with database.task_batch_dao.get_db_connection() as conn:
        rows = conn.execute(f"""SELECT r.batch_no, r.task_id, ({ELAPSED_SQL}) timeout_minutes
            FROM tb_latest_feedback r JOIN tb_task_batch b
            ON b.batch_no=r.batch_no AND b.action_id=r.action_id
            WHERE b.execute_status=1 AND timeout_minutes >= ?""", (load_timeout_minutes(conn),))
        return [dict(row) for row in rows]


def timeout_batch_numbers(database=None):
    return {row["batch_no"] for row in timeout_records(database)}
