"""本机批次衔接、整批预留和异常重启后的人工恢复。"""
import asyncio
import math
from threading import RLock
import time

from src.frame.common.exceptions import BusinessException
from src.frame.services import resource_pool

LABELS = {"queued": "排队中", "paused": "已暂停", "running": "运行中", "confirm": "待确认恢复",
          "review": "中断待核对", "cancelled": "已取消 · 未启动", "stopped": "已停止"}


def detect_interruption(database, issuer=None):
    """仅在取得应用单实例锁、完成数据库升级后调用。旧版没有启动凭据，按未知处理。"""
    with database.task_batch_dao.get_db_connection(write=True) as conn:
        conn.execute("""INSERT OR IGNORE INTO tb_local_dispatch(batch_id,action_id,state,interrupted_at)
            SELECT id,COALESCE(action_id,0),'review',CURRENT_TIMESTAMP FROM tb_task_batch
            WHERE execute_status=1 AND batch_no NOT LIKE 'CRM-%'""")
        conn.execute("""UPDATE tb_task_batch SET execute_status=3 WHERE execute_status=1 AND EXISTS
            (SELECT 1 FROM tb_local_dispatch d WHERE d.batch_id=tb_task_batch.id
             AND d.action_id=tb_task_batch.action_id AND d.state='cancelled' AND d.first_dispatch IS NULL)""")
        conn.execute("""UPDATE tb_local_dispatch SET interrupted_at=CURRENT_TIMESTAMP,
            state=CASE WHEN state='paused' AND first_dispatch IS NULL THEN 'paused'
                        WHEN state='queued' AND first_dispatch IS NULL THEN 'confirm' ELSE 'review' END
            WHERE interrupted_at IS NULL AND batch_id IN
                (SELECT id FROM tb_task_batch WHERE execute_status=1 AND batch_no NOT LIKE 'CRM-%')""")

        conn.execute("""INSERT OR IGNORE INTO tb_queue_recovery
            (interruption,batch_id,action_id,batch_no,group_no,total,issuer)
            SELECT lower(hex(randomblob(16))), b.id,d.action_id,b.batch_no,
                   COALESCE(r.group_no,b.batch_no),b.total_user,?
            FROM tb_local_dispatch d JOIN tb_task_batch b ON b.id=d.batch_id AND b.action_id=d.action_id
            LEFT JOIN tb_local_roster r ON r.batch_id=b.id
            WHERE d.state='confirm' AND d.first_dispatch IS NULL AND d.interrupted_at IS NOT NULL
              AND b.execute_status=1 AND b.batch_no NOT LIKE 'CRM-%'""", (issuer,))


def close_interruption(database, ids):
    with database.task_batch_dao.get_db_connection(write=True) as conn:
        for bid, action in ids.items():
            row = conn.execute("""SELECT * FROM tb_local_dispatch WHERE batch_id=? AND action_id=?
                AND interrupted_at IS NOT NULL AND state IN ('confirm','review','paused')""", (bid, action)).fetchone()
            if not row:
                raise BusinessException("中断记录已由其他操作处理，请刷新")
            state = "stopped" if row["state"] == "review" else "cancelled"
            conn.execute("UPDATE tb_local_dispatch SET state=? WHERE batch_id=?", (state, bid))
            conn.execute("UPDATE tb_task_batch SET execute_status=3 WHERE id=? AND execute_status=1", (bid,))
            conn.execute("""UPDATE tb_queue_recovery SET state='cancelled',dirty=1,request_id=NULL
                WHERE batch_id=? AND action_id=?""", (bid, action))


def recovery_record(conn, bid, action):
    row = conn.execute("""SELECT * FROM tb_local_dispatch WHERE batch_id=? AND action_id=?
        AND interrupted_at IS NOT NULL AND state IN ('confirm','paused') AND first_dispatch IS NULL""",
                       (bid, action)).fetchone()
    if not row:
        raise BusinessException("仅能恢复确认未启动的批次，该记录可能已处理")
    attempts = [dict(r) for r in conn.execute(
        "SELECT * FROM tb_local_attempt WHERE batch_id=? AND action_id=?", (bid, action))]
    if any(r["result"] is not None or r["task_id"] for r in attempts):
        raise BusinessException("存在已启动记录，请单独核对")
    return dict(row), attempts


def register(conn, config):
    b = config["batch_info"]
    bid = b["id"]
    current = conn.execute("SELECT * FROM tb_local_dispatch WHERE batch_id=?", (bid,)).fetchone()
    config["prior_dispatch"] = dict(current) if current else None
    conn.execute("""INSERT OR REPLACE INTO tb_local_dispatch(batch_id,action_id,state,retry,previous_action)
        VALUES(?,?,'queued',?,?)""", (bid, b["action_id"], int(bool(config.get("retry"))),
                                      b["previous_action"]))
    if b.get("recovery"):
        conn.execute("DELETE FROM tb_local_attempt WHERE batch_id=? AND action_id=?", (bid, current["action_id"]))
        conn.execute("""UPDATE tb_queue_recovery SET state='restored',dirty=1,request_id=?
            WHERE batch_id=? AND action_id=?""", (config.get("recovery_request"), bid, current["action_id"]))


def rollback(conn, config):
    b = config["batch_info"]
    conn.execute("DELETE FROM tb_local_dispatch WHERE batch_id=? AND action_id=?", (b["id"], b["action_id"]))
    old = config.get("prior_dispatch")
    if old:
        conn.execute("""INSERT OR REPLACE INTO tb_local_dispatch(batch_id,action_id,state,first_dispatch,
            retry,previous_action,interrupted_at,updated_at) VALUES(:batch_id,:action_id,:state,
            :first_dispatch,:retry,:previous_action,:interrupted_at,:updated_at)""", old)
    if b.get("recovery"):
        conn.execute("""UPDATE tb_queue_recovery SET state='waiting',dirty=1,request_id=NULL
            WHERE batch_id=? AND action_id=?""", (b["id"], old["action_id"]))
        conn.executemany("""INSERT OR IGNORE INTO tb_local_attempt(batch_id,action_id,sheet_row,started_at)
            VALUES(:batch_id,:action_id,:sheet_row,:started_at)""", b["recovery"][1])
        conn.execute("UPDATE tb_task_batch SET execute_status=1,action_id=? WHERE id=?",
                     (old["action_id"], b["id"]))


class Dispatch:
    """一个提交批次的门控。所有跨线程操作按组加锁，不在名额锁内等待数据库或网络。"""
    def __init__(self, config, database, previous=None):
        batch = config["batch_info"]
        self.database = database
        self.bid, self.action = batch["id"], batch["action_id"]
        self.number = batch["batch_no"]
        self.group = config.get("group_no") or self.number
        self.previous = previous
        self.lock = previous.lock if previous else RLock()
        self.policy = config.get("policy", "finish")
        self.gap = config.get("gap", 0)
        self.state = "queued"
        self.last_login = self.ready_at = self.finished_at = None
        self.started = set()
        self.failed = set()
        self.count = 0
        self.message = "等待调度"

    def delay(self, now, *, include_login=True):
        prev = self.previous
        while prev and prev.state == "cancelled":
            prev = prev.previous
        if not prev:
            return 0
        point = prev.ready_at if self.policy == "launch" else prev.finished_at
        if point is None:
            return None
        login = prev.last_login if include_login else None
        return max(0, point + self.gap - now, (login or 0) - now)

    def _write(self, state):
        with self.database.task_batch_dao.get_db_connection(write=True) as conn:
            result = conn.execute("""UPDATE tb_local_dispatch SET state=?,updated_at=CURRENT_TIMESTAMP,
                first_dispatch=CASE WHEN ?='running' THEN CURRENT_TIMESTAMP ELSE first_dispatch END
                WHERE batch_id=? AND action_id=? AND interrupted_at IS NULL""",
                (state, state, self.bid, self.action))
            if result.rowcount != 1:
                raise BusinessException("调度记录已变化，请刷新")
        self.state = state

    def change(self, command, release):
        with self.lock:
            if command == "pause" and self.state == "queued":
                self._write("paused")
                resource_pool.unreserve(self.number)
            elif command == "resume" and self.state == "paused":
                self._write("queued")
            elif command == "cancel" and self.state in ("paused", "queued"):
                self._write("cancelled")
                resource_pool.unreserve(self.number)
                release.request()
            elif command == "stop" and self.state == "running":
                self._write("stopping")
                release.request()
            else:
                raise BusinessException("批次状态已改变，请刷新后选择对应操作")

    async def acquire(self, accounts):
        from src.frame.services.license_gate import gate as license_gate
        self.count = len(accounts)
        while True:
            await license_gate.checkpoint()
            with self.lock:
                if self.state == "cancelled":
                    raise asyncio.CancelledError()
                now = time.monotonic()
                delay = self.delay(now, include_login=False)
                if self.state == "paused":
                    self.message = "已暂停"
                elif delay is None:
                    self.message = "等待上一批启动" if self.policy == "launch" else "等待上一批完成"
                elif delay:
                    self.message = f"倒计时 {math.ceil(delay)} 秒"
                else:
                    n = resource_pool.request_batch(self.number, accounts)
                    self.message = f"预留 {n}/{self.count} · 缺 {self.count-n}"
                    if not n and self.count > resource_pool.capacity:
                        self.message = "超过当前设备容量"
                    elif not n and resource_pool.usage()["free"]:
                        self.message = "等待账号释放"
                    if n == self.count and self.delay(now):
                        self.message = f"已预留 {n} · 等登录 {math.ceil(self.delay(now))} 秒"
                    elif n == self.count:
                        # Hold the whole batch during the workbook check. Only begin()
                        # can lock it, after rechecking the latest capacity.
                        return
            await asyncio.sleep(.15)

    def begin(self):
        with self.lock:
            if self.state == "cancelled":
                raise asyncio.CancelledError()
            if self.state == "paused" or not resource_pool.commit_batch(self.number):
                return False
            self._write("running")
            return True

    def entered(self, account, failed=False):
        if account in self.started or account in self.failed:
            return
        (self.failed if failed else self.started).add(account)
        self.message = f"已启动 {len(self.started)}/{self.count} · 启动失败 {len(self.failed)}"
        if len(self.started) + len(self.failed) == self.count:
            self.ready_at = time.monotonic()

    def finish(self, status):
        with self.lock:
            resource_pool.unreserve(self.number)
            if self.state != "cancelled":
                self.finished_at = time.monotonic()
                if self.ready_at is None:
                    self.ready_at = self.finished_at
                self.state = "stopped" if status == 3 else "done"


def attach(configs, database):
    previous = {}
    dispatches = {}
    for config in configs:
        if config.get("remote_run") or "prior_dispatch" not in config:
            continue
        group = config.get("group_no")
        step = Dispatch(config, database, previous.get(group) if group else None)
        config["dispatch"] = step
        dispatches[step.number] = step
        if group:
            previous[group] = step
    return dispatches
