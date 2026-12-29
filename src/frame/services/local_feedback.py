"""本地任务执行反馈。只保留最后一次业务读数，与远程设备队列完全隔离。"""
import asyncio
from dataclasses import dataclass

PREFERENCE = "progress_log_interval"
interval = 60


def load_interval(conn):
    row = conn.execute("SELECT value FROM tb_user_preference WHERE key=?", (PREFERENCE,)).fetchone()
    return max(1, int(row[0])) if row else 60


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
    revision: int = 1

    def update(self, status, message, step, at):
        self.status, self.message, self.step, self.sampled_at = status, message, step, at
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

    def start(self, task, batch, account):
        record = FeedbackRecord(batch["batch_no"], batch["action_id"], task.task_uuid, account)
        self.records[task.task_uuid] = task.feedback_record = record

    def _write(self, rows):
        with self.dao.get_db_connection(write=True) as conn:
            conn.executemany("""INSERT INTO tb_latest_feedback
                (batch_no,action_id,task_id,account,execution,status,message,step,sampled_at,revision)
                VALUES (:batch_no,:action_id,:task_id,:account,:execution,:status,:message,:step,:sampled_at,:revision)
                ON CONFLICT(task_id) DO UPDATE SET execution=excluded.execution,
                status=excluded.status,message=excluded.message,step=excluded.step,
                sampled_at=excluded.sampled_at,revision=excluded.revision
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
    if status:
        where.append("r.status=?")
        args.append(status)
    sql = """SELECT r.*,b.task_tmpl_name FROM tb_latest_feedback r
        JOIN tb_task_batch b ON b.batch_no=r.batch_no AND b.action_id=r.action_id"""
    if where:
        sql += " WHERE " + " AND ".join(where)
    with database.task_batch_dao.get_db_connection() as conn:
        batches = [row[0] for row in conn.execute("SELECT batch_no FROM tb_task_batch ORDER BY id DESC")]
        rows = conn.execute(sql + " ORDER BY r.id DESC LIMIT ? OFFSET ?", (*args,size+1,(number-1)*size))
        return batches, [dict(r) for r in rows]
