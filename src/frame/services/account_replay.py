"""One batch loop owns replay tasks. Only masked row metadata crosses the UI boundary."""
import asyncio
import time
from threading import Lock

from src.frame.services.license_gate import gate as license_gate
from src.frame.services import resource_pool


def reopen(database, batch, row, task_id):
    """Archive the stopped attempt and reopen only its exact row in the live action."""
    with database.task_batch_dao.get_db_connection(write=True) as conn:
        keys = (batch["id"], batch["action_id"], row, task_id)
        archived = conn.execute("""INSERT INTO tb_local_account_history
            (batch_id,action_id,sheet_row,task_id,started_at,finished_at)
            SELECT a.batch_id,a.action_id,a.sheet_row,a.task_id,a.started_at,a.finished_at
            FROM tb_local_attempt a JOIN tb_task_batch b ON b.id=a.batch_id AND b.action_id=a.action_id
            JOIN tb_latest_feedback f ON f.task_id=a.task_id
            WHERE a.batch_id=? AND a.action_id=? AND a.sheet_row=? AND a.task_id=?
            AND a.result IN (0,2) AND b.execute_status=1 AND f.execution='已停止'""", keys)
        if not archived.rowcount:
            return False
        conn.execute("""UPDATE tb_local_attempt SET result=NULL,task_id=NULL,
            started_at=CURRENT_TIMESTAMP,finished_at=NULL
            WHERE batch_id=? AND action_id=? AND sheet_row=? AND task_id=?""", keys)
        from src.frame.services.batch_roster import latest
        failed = list(latest(conn, batch["id"]).values()).count(0)
        conn.execute("UPDATE tb_task_batch SET fail_user=? WHERE id=?", (failed, batch["id"]))
        return True


class ReplayQueue:
    def __init__(self):
        self.lock = Lock()
        self.pending = {}
        self.running = set()
        self.closed = False

    def change(self, row, task_id, cancel=False):
        with self.lock:
            if not cancel and not license_gate.allowed():
                return False
            if self.closed or not task_id or row in self.running:
                return False
            if cancel:
                if self.pending.get(row) != task_id:
                    return False
                del self.pending[row]
            elif row not in self.pending:
                self.pending[row] = task_id
            else:
                return False
            return True

    def waiting(self):
        with self.lock:
            return dict(self.pending)

    async def supervise(self, original, *, database, batch, accounts, dispatch, prepare, execute, logger):
        number = batch["batch_no"]
        jobs = set()

        async def replay(row, args, ticket):
            try:
                await execute(*args, ticket=ticket)
            except Exception:
                logger.exception("批次 %s 原表第 %s 行重新执行失败", number, row)
            finally:
                with self.lock:
                    self.running.discard(row)

        main = asyncio.create_task(original)
        try:
            while True:
                if main.done():
                    main.result()
                with self.lock:
                    if main.done() and not self.pending and not jobs:
                        self.closed = True
                        return
                    request = next(iter(self.pending.items()), None)
                # Original dispatch owns all reserved slots until its last account launches.
                if request and license_gate.allowed() and dispatch.ready_at is not None and time.monotonic() >= (dispatch.last_login or 0):
                    row, task_id = request
                    account = accounts.get(row)
                    ticket = resource_pool.reserve(number, account, False) if account else None
                    if ticket:
                        try:
                            args = await asyncio.to_thread(prepare, row, account)
                            await license_gate.checkpoint()
                            with self.lock:
                                if self.pending.get(row) != task_id:
                                    continue
                                del self.pending[row]
                                self.running.add(row)
                            if not reopen(database, batch, row, task_id):
                                continue
                            job = asyncio.create_task(replay(row, args, ticket))
                            jobs.add(job)
                            job.add_done_callback(jobs.discard)
                            ticket = None
                        except Exception:
                            with self.lock:
                                if self.pending.get(row) == task_id:
                                    del self.pending[row]
                            logger.exception("批次 %s 第 %s 行未重新执行，请核对原表和账号", number, row)
                        finally:
                            if ticket:
                                resource_pool.release(ticket)
                                with self.lock:
                                    self.running.discard(row)
                if main.done():
                    await asyncio.sleep(.15)
                else:
                    await asyncio.wait([main], timeout=.15)
        finally:
            with self.lock:
                self.closed = True
                self.pending.clear()
            tasks = [main, *jobs]
            for job in tasks:
                job.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
