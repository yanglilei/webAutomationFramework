"""Bridge an approved CRM template to the normal local batch executor."""
import asyncio
import hashlib
import json
import threading
import time
from pathlib import Path

from src.frame.common.exceptions import BusinessException
from src.frame.common.user_manager import IUserManager
from src.frame.dao.db_manager import db
from src.frame.services import snapshot_service
from src.frame.services.batch_service import BatchService
from src.frame.services.execution_service import task_manager
from src.utils.sys_path_utils import SysPathUtils

REMOTE_PREFIX = "CRM-"


def fingerprint(snapshot, root, component_hashes=None, cache=None):
    """Stable across database IDs: use node codes, resolved settings and component content."""
    root = Path(root).resolve()
    nodes = snapshot["task_nodes"]
    codes = {str(n["node_id"]): n["code"] for n in nodes}
    normalized = []
    for node in nodes:
        component = (root / node["component_path"]).resolve()
        if not component.is_relative_to(root / "components"):
            raise BusinessException("CRM 模板仅支持受控组件目录")
        if component.suffix.lower() != ".py":
            raise BusinessException("当前 CRM 接入支持经过校验的 Python 组件")
        params = dict(node["node_params"])
        if params.get("is_support_hot_reload"):
            raise BusinessException("纳管模板需要固定组件版本，请关闭热更新")
        if "relogin_node_id" in params:
            params["relogin_node_id"] = codes.get(str(params["relogin_node_id"]))
        stamp = component.stat()
        key = (component, stamp.st_mtime_ns, stamp.st_size)
        component_digest = cache.get(key) if cache is not None else None
        if not component_digest:
            component_digest = hashlib.sha256(component.read_bytes()).hexdigest()
            if cache is not None:
                cache[key] = component_digest
        if component_hashes is not None:
            component_hashes[node["node_id"]] = component_digest
        normalized.append(dict(code=node["code"], type=node["type"],
                               component=component.relative_to(root).as_posix(),
                               sha256=component_digest,
                               params=params, next=codes.get(str(node["next_node_id"])),
                               previous=codes.get(str(node["pre_node_id"]))))
        if node.get("node_fields"):
            local_fields = json.loads(node["node_fields"])
            if local_fields:
                normalized[-1]["node_fields"] = local_fields
        if node.get("component_definition"):
            normalized[-1]["definition"] = json.loads(node["component_definition"])
    value = dict(start=codes[str(snapshot["task_tmpl"]["start_node_id"])],
                 nodes=sorted(normalized, key=lambda n: n["code"]),
                 config=snapshot["task_tmpl_config"])
    if snapshot.get("execution_policy"):
        value["execution_policy"] = {"schema": 4, "login_interval": snapshot["base_template_fields"]["login_interval"]}
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":")).encode()).hexdigest()


class RemoteUserManager(IUserManager):
    """Only named, verified stages leave the workstation; no Excel persistence."""
    def __init__(self, run, username, password):
        self.run = run
        self.username = username
        self.password = password
        self.stage = None
        self.login_failed = False

    def execution_allowed(self):
        return self.run.allowed()

    def observe(self, code, **values):
        """把节点观察值交给当前远程运行实例，不能在组件中直接请求 CRM。"""
        self.run.observe(code, **values)

    def record_execution_stage(self, stage):
        if stage in ("qualified", "not_qualified", "no_courses", "learning", "all_requirements_complete"):
            self.stage = stage

    def get_users(self):
        return [(self.username, self.password)]

    def update_learning_status(self, username, status_des, is_append_update_info=True):
        # Old free-form status is not evidence of a specific CRM learning state.
        return username == self.username

    def batch_update_learning_status(self, user_update_infos):
        return False

    def update_login_msg_by_username(self, username, login_error_desc, is_append_update_info=True):
        if username == self.username and login_error_desc:
            self.login_failed = True
        return username == self.username

    def update_subject_by_username(self, username, subject_str):
        return username == self.username

    def update_record_by_username(self, username, field_dict, is_append_update_info=False):
        return False

    def update_user_realname_by_username(self, username, realname):
        return False

    def get_cell_val(self, username, offset_by_username):
        return None

    def clear_credentials(self):
        self.password = ""
        self.username = ""


class ManagedRun:
    def __init__(self):
        self.pause_requested = threading.Event()
        self.cancel_requested = threading.Event()
        self.stop_requested = threading.Event()
        self.finished = threading.Event()
        self.started = threading.Event()
        self.reported_paused = False
        self.event_lock = threading.RLock()
        self.on_finished = None

    def notify_finished(self):
        try:
            if self.on_finished:
                self.on_finished(self)
        finally:
            self.finished.set()

    async def gate(self):
        while self.pause_requested.is_set() and self.allowed():
            await asyncio.sleep(.1)
        if not self.allowed():
            raise asyncio.CancelledError()

    def stop(self):
        self.stop_requested.set()


class RemoteRun(ManagedRun):
    def __init__(self, assignment, requested_at=None):
        super().__init__()
        self.assignment = assignment
        self.batch_no = f"{REMOTE_PREFIX}{assignment['attempt_id']}"
        self.deadline = (requested_at if requested_at is not None else time.monotonic()) + assignment["lease_seconds"]
        self.result = None
        self.manager = None
        self.snapshot_digest = assignment["template"]["digest"]
        self.browser_identity = None
        self.on_launch = None
        self.observation = {}
        self.sent_feedback = 0
        self.next_feedback = 0
        self.current_code = None
        self.item = 0

    def observe(self, code, *, status=None, details=None, text=None, at=None, final=False, **flags):
        """保存一份最新观察值。

        同一账号只保留最新点，避免高频轮询把 CRM 请求队列打满。终态仍由
        CRM 事件队列可靠重试，普通过程点在下一轮反馈线程中批量发送。
        """
        from datetime import datetime, timezone
        import re
        # Installed node codes are namespaced per delivery. CRM stores package step codes.
        if code:
            code = re.sub(r"^crm_[0-9a-f]{32}_", "", code, count=1)
        with self.event_lock:
            prev = self.observation
            value = dict(prev, seq=prev.get("seq",0)+1, node=code, **flags)
            if status:
                point = dict(status=status, details=details, step=code, item=max(1,self.item))
                if text is not None:
                    point.pop("details")
                    point["text"] = text
                old = prev.get("point",{})
                changed = any(old.get(k)!=v for k,v in point.items())
                if text is None and not changed and not prev.get("issue") and time.monotonic()<getattr(self,"next_sample",0):
                    return
                self.next_sample = time.monotonic()+60
                point["at"] = at or datetime.now(timezone.utc).isoformat()
                value.update(point=point, issue=None)
                if not old or old.get("item") != self.item or (final and changed) or old.get("status")!=status:
                    self.next_feedback = 0
            else:
                self.next_feedback = 0
            self.observation = value

    def hold(self, success):
        self.held_since = time.monotonic()
        if self.manager:
            self.manager.clear_credentials()
        self.observe(self.current_code, held="success" if success else "failed",
                     issue=None if success else "execution_failed")


    def allowed(self):
        return not self.stop_requested.is_set() and time.monotonic() < self.deadline - 5

    def renew(self, seconds, requested_at=None):
        self.deadline = (requested_at if requested_at is not None else time.monotonic()) + seconds

    def finish(self, success):
        if self.finished.is_set():
            return
        stage = self.manager.stage if self.manager else None
        if self.manager:
            self.manager.clear_credentials()
        if self.stop_requested.is_set() or not self.allowed():
            self.result = dict(outcome="review", stage=None)
        elif success:
            self.result = dict(outcome="success", stage=stage)
        else:
            self.result = dict(outcome="failed", stage="login_abnormal" if self.manager and self.manager.login_failed else None)
            self.observe(self.current_code, issue=self.observation.get("issue") or "execution_failed")
        if self.observation:
            self.result["feedback"] = self.observation
        self.notify_finished()


class LocalRun(ManagedRun):
    def __init__(self, batch_no, assignment, lease, total, requested_at):
        super().__init__()
        self.batch_no = batch_no
        self.local_id = assignment["local_id"]
        self.lease = lease
        self.slots = assignment["slots"]
        self.total = total
        self.deadline = requested_at + assignment["lease_seconds"]
        self.completed = self.failed = self.acknowledged = 0
        self.sent_counts = (0, 0)
        self.result = None
        self._lock = threading.Lock()
        self.started.set()

    def allowed(self):
        return not self.stop_requested.is_set() and time.monotonic() < self.deadline - 5

    def renew(self, seconds, requested_at=None):
        self.deadline = (requested_at if requested_at is not None else time.monotonic()) + seconds

    def count(self, success):
        with self._lock:
            self.completed += 1
            self.failed += int(not success)

    def counts(self):
        with self._lock:
            return self.completed, self.failed

    def finish(self, success):
        completed, failed = self.counts()
        if self.cancel_requested.is_set():
            self.result = "cancelled"
        elif not self.allowed() or completed != self.total:
            self.result = "review"
        else:
            self.result = "succeeded" if success and not failed else "failed"
        self.notify_finished()


def inspect_capabilities(bindings, cache, database=db):
    """Use one read transaction for one inventory; failed templates stay local."""
    if not bindings:
        return
    root = SysPathUtils.get_root_dir()
    with database.task_batch_dao.get_db_connection() as conn:
        conn.execute("BEGIN")
        for binding in bindings:
            try:
                snapshot = snapshot_service.capture(conn, int(binding["template_id"]))
                if any(not node.get("status", 1) for node in snapshot["task_nodes"]):
                    raise BusinessException("模板包含停用节点")
                if binding.get("automatic"):
                    t = snapshot["task_tmpl"]
                    operation = "learning" if t["business_type"] == "full" else t["business_type"]
                    methods = ["无需登录" if t["start_mode"] == 0 else "账号密码"]
                    if (operation != binding["operation"] or t["domain"].strip() != binding["platform"]
                            or methods != binding["login_methods"]):
                        raise BusinessException("本地模板匹配条件已变化")
                cap = {k: binding[k] for k in ("key", "revision", "platform", "operation", "login_methods")}
                cap["digest"] = fingerprint(snapshot, root, cache=cache)
            except (BusinessException, OSError, ValueError, KeyError, TypeError):
                cap = None
            yield binding, cap


def load_capabilities(bindings, database=db, cache=None):
    result = []
    with database.task_batch_dao.get_db_connection() as conn:
        for binding in bindings:
            snapshot = snapshot_service.capture(conn, int(binding["template_id"]))
            cap = {k: binding[k] for k in ("key", "revision", "platform", "operation", "login_methods")}
            cap["digest"] = fingerprint(snapshot, SysPathUtils.get_root_dir(), cache=cache)
            result.append(cap)
    return result


def start_remote(run, binding, credentials):
    """Use a persisted batch snapshot but keep the user's credentials in memory."""
    if not run.allowed():
        raise BusinessException("CRM 任务租约已过期")
    method = run.assignment["login_method"]
    if method == "账号密码":
        username, password = credentials["username"], credentials["password"]
        run.masked_account = username[:1] + "***" + username[-2:] if len(username) >= 5 else "***"
    else:
        username, password = run.batch_no, ""
    run.browser_identity = credentials.get("browser_identity")
    run.manager = RemoteUserManager(run, username, password)
    from src.frame.dao.db_manager import managed_db
    run.database = managed_db if binding.get("delivery") else db
    batch_id = BatchService(run.database).create(int(binding["template_id"]), 0, {}, batch_no=run.batch_no,
                                     total_user=1, run_mode=1, remote=True)
    task_manager().start_ids([batch_id], remote_runs={run.batch_no: run})
    run.started.set()
