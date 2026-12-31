"""Control only the bound device's runs. Queue recovery never reuses a local lease."""
import hashlib
from threading import Lock
from uuid import uuid4

from src.frame.common import constants
from src.frame.common.exceptions import BusinessException


def identity(profile):
    raw = "|".join((profile["address"].strip().rstrip("/"), profile["installation_id"], str(profile["device_id"])))
    return hashlib.sha256(raw.encode()).hexdigest()


def saved_identity(profile):
    try:
        value = profile.load()
        return identity(value) if value.get("token") else None
    except Exception:
        # A damaged or inaccessible binding must not forward its queue to the next device.
        return "local-only"


def recover(manager, issuer, requests, stopped):
    if not requests or stopped.is_set():
        return
    request = requests[0]["request_id"]
    # The manager checks the old action again in the same transaction as the new queue.
    with manager._registry_lock:
        with manager.db.task_batch_dao.get_db_connection() as conn:
            rows = [conn.execute("""SELECT * FROM tb_queue_recovery
                WHERE issuer=? AND interruption=? AND batch_no=?""",
                (issuer, item["interruption"], item["batch"])).fetchone() for item in requests]
        actions = {r["batch_id"]: r["action_id"] for r in rows if r and r["state"] == "waiting"}
        if not actions:
            return
        try:
            if constants.IS_NEED_ACTIVATION:
                from src.frame.common.activate_manager import ActivationManager
                if not ActivationManager().is_activate():
                    raise BusinessException("请先激活软件")
            if not stopped.is_set():
                manager.start_ids(list(actions), recover=actions, recovery_request=request)
        except Exception:
            # Occupancy conflicts, activation and changed snapshots need a local decision.
            with manager.db.task_batch_dao.get_db_connection(write=True) as conn:
                conn.executemany("""UPDATE tb_queue_recovery SET state='blocked',request_id=?,dirty=1
                    WHERE batch_id=? AND action_id=? AND state='waiting'""",
                    [(request, bid, old) for bid, old in actions.items()])


def receipts(manager, issuer, accepted):
    # Do not acknowledge an older snapshot over a simultaneous local confirmation.
    with manager._registry_lock, manager.db.task_batch_dao.get_db_connection(write=True) as conn:
        for item in accepted:
            conn.execute("""UPDATE tb_queue_recovery SET dirty=0,state=CASE WHEN state='blocked'
                THEN 'waiting' ELSE state END,request_id=NULL WHERE interruption=? AND issuer=?
                AND state=? AND request_id IS ?""",
                (item["interruption"], issuer, item["state"], item["request_id"]))
        conn.execute("""UPDATE tb_queue_recovery SET issuer=? WHERE issuer IS NULL AND state='waiting'""",
                     (issuer,))
        rows = conn.execute("""SELECT interruption,batch_no AS batch,group_no AS 'group',total,state,request_id
            FROM tb_queue_recovery WHERE issuer=? AND dirty=1 ORDER BY rowid LIMIT 100""", (issuer,))
        return [dict(r) for r in rows]


class Desktop:
    def __init__(self):
        self.enabled = False
        self.lock = Lock()
        self.pending = {}
        self.last_result = ""
        self.reports = []
        self.view = (False, 1, "all")
        self.result = (self.view, [], None)
        self.first = None
        self.paused = set()

    def request(self, task, attempt, action):
        with self.lock:
            if self.enabled and attempt not in self.pending:
                self.pending[attempt] = dict(task_id=task, attempt_id=attempt, action=action, request_id=uuid4().hex)
                self.last_result = ""

    def sync(self, worker, profile, accepted, commands):
        from src.frame.services.crm_agent import AgentError, Protocol
        issuer = identity(profile)
        self.reports = receipts(worker.manager, issuer, accepted)
        recover(worker.manager, issuer, commands, worker.shutdown)
        if commands:
            self.reports = receipts(worker.manager, issuer, [])
        if worker.shutdown.is_set():
            return
        client = Protocol(profile["address"], profile["token"])
        try:
            with self.lock:
                pending = list(self.pending.values())
            for item in pending:
                if worker.shutdown.is_set():
                    return
                try:
                    state = client.post("/desktop/control", item)["state"]
                except AgentError as exc:
                    if exc.status not in (404, 409, 422):
                        raise
                    state = "failed"
                if state in ("applied", "failed"):
                    action = {"pause":"暂停", "resume":"继续", "cancel":"停止"}[item["action"]]
                    with self.lock:
                        self.pending.pop(item["attempt_id"], None)
                        result = "已确认" if state == "applied" else "未执行，请刷新任务状态"
                        self.last_result = f"CRM #{item['task_id']} · {action}{result}"
                    if worker.manager:
                        worker.manager.logger.info(f"CRM 本机控制 设备#{profile['device_id']} 任务#{item['task_id']} "
                                                   f"轮次#{item['attempt_id']} {action} {state}")
            view = self.view
            history, page, category = view
            result = client.post("/desktop/tasks", dict(history=history, page=page, page_size=6, category=category))
            counts = result.get("counts")
            if counts is None:
                # Older servers always page by 25 and have no category counts.
                start = (page - 1) * 6
                block, offset = divmod(start, 25)
                if block + 1 != page:
                    result = client.post("/desktop/tasks", dict(history=history, page=block + 1))
                rows = result["rows"][offset:]
                if len(rows) < 6 and result["more"]:
                    result = client.post("/desktop/tasks", dict(history=history, page=block + 2))
                    rows.extend(result["rows"])
                counts = dict(all=start + len(rows), incomplete=result["more"], legacy=True)
                result["rows"] = rows[:6]
            self.result = (view, result["rows"], counts)
            if not history and page == 1:
                self.first = self.result
        finally:
            client.close()
