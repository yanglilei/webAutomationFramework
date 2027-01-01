"""Desktop protocol worker. Network requests never run on the Qt GUI thread."""
import json
import socket
import threading
from concurrent.futures import ThreadPoolExecutor

from src.frame.services.license_gate import gate as license_gate
from src.frame.services.crm_inventory import Inventory
from src.frame.services.remote_policy import heartbeat_policy
from src.frame.services import remote_diagnostics
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import requests
from PyQt5.QtCore import QThread, pyqtSignal

from src.frame.services.remote_execution import RemoteRun, LocalRun, inspect_capabilities
from src.frame.common.exceptions import BusinessException
from src.frame.services.task_type_catalog import canonical_type, update_task_types


class AgentError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"CRM 请求失败（{status}）")


class DeviceProfile:
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        if not self.path.exists():
            return {}
        import win32crypt

        data = win32crypt.CryptUnprotectData(self.path.read_bytes(), None, None, None, 0)[1]
        return json.loads(data.decode("utf-8"))

    def save(self, value):
        import win32crypt

        protected = win32crypt.CryptProtectData(json.dumps(value).encode(), "CRM device", None, None, None, 1)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".partial")
        temp.write_bytes(protected)
        temp.replace(self.path)


def template_store(profile):
    return DeviceProfile(profile.path.with_name("crm_templates.bin"))


def template_identity(profile):
    return [profile["address"].strip().rstrip("/"), profile["installation_id"], profile["device_id"]]


def configured_templates(storage, profile):
    saved = template_store(storage).load()
    return saved["bindings"] if saved.get("identity") == template_identity(profile) else None


class Protocol:
    def __init__(self, address, token=None):
        address = address.strip().rstrip("/")
        parsed = urlsplit(address)
        if (parsed.scheme != "https" and not (parsed.scheme == "http" and
                parsed.hostname in ("127.0.0.1", "::1", "localhost"))) or not parsed.hostname:
            raise ValueError("CRM 地址必须为 HTTPS（本机测试可使用回环 HTTP）")
        if parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError("请填写 CRM 服务地址，不含路径或账号")
        self.address = address
        self.session = requests.Session()
        if token:
            self.session.headers["Authorization"] = "Bearer " + token

    def post(self, path, payload):
        if path in ("/templates/submit", "/templates/submission-status", "/template-imports",
                    "/template-imports/status", "/templates/inventory",
                    "/templates/match", "/templates/batch-match"):
            raise BusinessException("已停用本地模板上传")
        response = self.session.post(self.address + "/api/v1/agent" + path, json=payload,
                                     timeout=(3, 45 if path == "/component-releases" else 5), allow_redirects=False)
        if response.status_code != 200:
            raise AgentError(response.status_code)
        return response.json()

    def close(self):
        self.session.close()


class EventOutbox:
    """Device-bound encrypted event journal, replayed in sequence on reconnect."""
    def __init__(self, path, device_id):
        self.storage = DeviceProfile(path)
        self.device_id = device_id
        saved = self.storage.load()
        self.events = saved.get("events", []) if saved.get("device_id") == device_id else []
        self.lock = threading.RLock()
        self.flush_lock = threading.Lock()

    def save(self):
        self.storage.save(dict(device_id=self.device_id, events=self.events))

    def append(self, path, payload):
        with self.lock:
            self.events.append(dict(path=path, payload=payload))
            try:
                self.save()
            except Exception:
                self.events.pop()
                raise

    def flush(self, protocol, *, strict=False):
        with self.flush_lock:
            while True:
                with self.lock:
                    if not self.events:
                        return
                    item = self.events[0]
                rejected = None
                try:
                    protocol.post(item["path"], item["payload"])
                except AgentError as exc:
                    if exc.status not in (404, 409, 422):
                        raise
                    # A stale lease must never be replayed as a fresh attempt.
                    rejected = exc
                with self.lock:
                    self.events.pop(0)
                    try:
                        self.save()
                    except Exception:
                        self.events.insert(0, item)
                        raise
                if strict and rejected:
                    raise rejected


class ConnectionWorker(QThread):
    status = pyqtSignal(str)
    delivery_prompt = pyqtSignal(object)
    catalog_changed = pyqtSignal(object)
    reviews_changed = pyqtSignal(object)
    intake = pyqtSignal(str, bool, bool)
    start_execution = pyqtSignal(object, object, object)

    def __init__(self, profile, manager, software_version, *, pairing=None, limits=None):
        super().__init__()
        self.profile = profile
        self.manager = manager
        self.software_version = software_version
        self.pairing = pairing
        self.shutdown = threading.Event()
        self.paused_intake = threading.Event()
        from src.frame.services.crm_desktop import Desktop
        self.desktop = Desktop()
        self.active = {}
        self.local_active = {}
        self.limits = limits
        self.capacity = limits.state.value if limits else 1
        self.connection_profile = None
        self.outbox = None
        self.catalog_token = self.stamp = self.sent = None
        self.registered = []
        self.issues = {}
        self.component_cache = {}
        self.last_verify = 0
        self.previous_catalog = None
        from src.frame.services.crm_delivery import Deliveries
        self.deliveries = Deliveries(manager, software_version, self.delivery_prompt.emit)
        self.delivery_enabled = False
        from src.frame.services.crm_components import ComponentCache
        self.components = ComponentCache()
        self.runtime_inventory = Inventory()
        self.modern = False
        self.inventory_job = None

        self.automatic_bindings = []

    def _sync_deliveries(self):
        from src.frame.dao.db_manager import managed_db
        from src.frame.services.crm_delivery import bindings
        profile = self.connection_profile
        client = Protocol(profile["address"], profile["token"])
        try:
            try:
                self.deliveries.sync(client, profile)
            except (requests.RequestException, AgentError, OSError):
                self.status.emit("模板下发暂未完成，稍后自动重试")
            self.runtime_inventory.scan(self.shutdown, managed_db)
            installed = bindings(profile, self.runtime_inventory)
            self.components.sync(client, profile)
            return installed
        finally:
            client.close()

    def refresh_inventory(self, response, pool):
        # Downloading an installation must not hold up lease renewal.
        self.modern = response.get("managed_runtime") == 1
        key = response.get("delivery_key")
        if key and self.connection_profile:
            if not self.connection_profile.get("delivery_key"):
                self.profile.save(dict(self.connection_profile, delivery_key=key))
                self.connection_profile["delivery_key"] = key
            if self.connection_profile["delivery_key"] != key:
                raise ValueError("CRM 签名公钥已变化，请核实后重新绑定")
        self.delivery_enabled = bool(key and self.connection_profile)
        if not (self.modern and self.delivery_enabled):
            self.automatic_bindings = []
            return
        if self.inventory_job is not None:
            if not self.inventory_job.done():
                return
            try:
                self.automatic_bindings = self.inventory_job.result()
            except Exception:
                self.automatic_bindings = []
                self.status.emit("托管版本检查失败，稍后自动重试")
        if not self.shutdown.is_set():
            self.inventory_job = pool.submit(self._sync_deliveries)

    def can_claim(self, free, response):
        return bool(license_gate.allowed() and free and not self.shutdown.is_set() and not self.paused_intake.is_set()
                    and not response.get("local_paused") and response.get("accepting", True))

    def stop(self):
        self.shutdown.set()

    @staticmethod
    def event(run, sequence, kind, **payload):
        return dict(attempt_id=run.assignment["attempt_id"], lease=run.assignment["lease"],
                    event_id=f"{run.assignment['attempt_id']}-{sequence}", sequence=sequence,
                    kind=kind, **payload)

    def pair(self, profile):
        address, code, name, manifest = self.pairing
        installation = profile.get("installation_id") or str(uuid4())
        protocol = Protocol(address)
        try:
            sent = self.limits.state if self.limits else None
            response = protocol.post("/pair", dict(installation_id=installation, name=name or socket.gethostname(),
                                                   code=code, **({"capacity": sent.value} if sent else {})))
        finally:
            protocol.close()
        if not manifest and profile.get("address", "").strip().rstrip("/") == address.strip().rstrip("/"):
            manifest = profile.get("manifest")
        profile = dict(address=address, installation_id=installation, manifest=manifest,
                       token=response["token"], device_id=response["device_id"], delivery_key=response.get("delivery_key"))
        self.profile.save(profile)
        if sent:
            self.limits.receive(sent, response, paired=True)
            self.capacity = self.limits.state.value
        self.pairing = None
        return profile

    @staticmethod
    def read_bindings(path):
        if not path:
            return []
        bindings = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(bindings, list) or not 1 <= len(bindings) <= 1000:
            raise ValueError("模板映射必须为 1 至 1000 个项目的 JSON 数组")
        if any(not isinstance(b, dict) or not all(k in b for k in (
                "template_id", "key", "revision", "platform", "operation", "login_methods")) for b in bindings):
            raise ValueError("本地模板映射字段不完整")
        if len({(b["key"], b["revision"]) for b in bindings}) != len(bindings):
            raise ValueError("模板标识与版本重复")
        return [dict(binding, operation=canonical_type(binding["operation"])) for binding in bindings]

    def reported_templates(self, profile):
        from src.frame.dao.db_manager import managed_db
        self.issues = {}
        if time.monotonic() - self.last_verify > 60:
            self.component_cache.clear()
            self.last_verify = time.monotonic()
        bindings, capabilities, skipped = [], [], 0
        normalized = [b for b in self.automatic_bindings if b.get("delivery")]
        for binding, cap in inspect_capabilities(normalized, self.component_cache, managed_db):
            if cap is None:
                self.issues[binding["key"], binding["revision"]] = "配置异常或本地已停用"
                skipped += 1
                continue
            if binding.get("digest") and binding["digest"] != cap["digest"]:
                self.issues[binding["key"], binding["revision"]] = "内容已变更"
                skipped += 1
                continue
            if binding.get("delivery"):
                cap["delivery"] = binding["delivery"]
            if binding.get("package_digest"):
                cap["package_digest"] = binding["package_digest"]
            bindings.append(binding)
            capabilities.append(cap)
        return bindings, capabilities, skipped

    def sync_templates(self, protocol, caps):
        current = {(c["key"], c["revision"]): c for c in caps if c.get("delivery")}
        if current == self.sent:
            return
        previous = self.sent or {}
        changes = [dict(key=k, revision=r, remove=True) for k, r in previous.keys()-current.keys()]
        changes.extend(v for k, v in current.items() if previous.get(k) != v)
        upload = None
        try:
            for offset in range(0, max(1, len(changes)), 100):
                response = protocol.post("/templates/sync", dict(
                    full=self.sent is None, base=self.catalog_token, upload=upload, offset=offset,
                    changes=changes[offset:offset+100], final=offset+100 >= len(changes)))
                upload = response.get("upload")
        except AgentError as exc:
            if exc.status == 409:
                self.sent = self.catalog_token = None
            raise
        self.catalog_token = response["token"]
        self.sent = current

    def update_catalog(self, response):
        if "registered" in response:
            self.registered = response["registered"]
            self.stamp = response["stamp"]
        remote = response.get("catalog_token")
        if remote != self.catalog_token:
            self.sent = None
            self.catalog_token = remote
            return False
        states = {key: dict(status="待登记") for key in (self.sent or {})}
        for t in self.registered:
            states[t["key"], t["revision"]] = dict(t, status="已登记" if t["enabled"] else "已停用")
        for key, value in self.issues.items():
            states[key] = dict(status=value)
        if states != self.previous_catalog:
            if self.connection_profile:
                try:
                    cache = DeviceProfile(self.profile.path.with_name("crm_catalog.bin"))
                    cache.save(dict(identity=template_identity(self.connection_profile), rows=self.registered))
                except OSError:
                    self.status.emit("无法缓存 CRM 模板名称")
            self.previous_catalog = states
            self.catalog_changed.emit(states)
        return True

    def stop_expired(self):
        for run in [*list(self.active.values()), *list(self.local_active.values())]:
            if not run.finished.is_set() and not run.allowed():
                run.stop()
                if run.started.is_set():
                    self.manager.stop_remote(run.batch_no)

    def watch_leases(self):
        while not self.shutdown.wait(1):
            self.stop_expired()

    def register_local(self, key, lease, batch_no, name, total, accounts, retain_browsers=False):
        if self.shutdown.is_set():
            raise BusinessException("CRM 已断开，暂不能开始纳管任务")
        profile = self.connection_profile
        if not profile:
            return None
        protocol = Protocol(profile["address"], profile["token"])
        try:
            requested_at = time.monotonic()
            result = protocol.post("/local-tasks/register", dict(local_key=key, lease=lease,
                batch_no=batch_no, template_name=name, total=total, accounts=accounts, retain_browsers=retain_browsers))
        except AgentError as exc:
            if exc.status == 409:
                return None
            raise BusinessException("CRM 本地任务登记失败")
        except requests.RequestException:
            return None
        finally:
            protocol.close()
        run = LocalRun(batch_no, result, lease, total, requested_at)
        run.on_finished = self.persist_terminal
        self.local_active[run.local_id] = run
        if self.shutdown.is_set():
            run.stop()
        return run

    def send_event(self, run, protocol, kind, **payload):
        with run.event_lock:
            sequence = getattr(run, "acknowledged", 0) + 1
            self.outbox.append("/events", self.event(run, sequence, kind, **payload))
            run.acknowledged = sequence
        self.outbox.flush(protocol, strict=True)

    def persist_terminal(self, run):
        with run.event_lock:
            if getattr(run, "terminal_queued", False):
                return
            try:
                if isinstance(run, LocalRun):
                    completed, failed = run.counts()
                    self.outbox.append(f"/local-tasks/{run.local_id}/events", dict(lease=run.lease,
                        sequence=run.acknowledged+1,kind="finished",completed=completed,failed=failed,state=run.result))
                elif getattr(run, "acknowledged", 0):
                    cancel = run.cancel_requested.is_set()
                    self.outbox.append("/events", self.event(run, run.acknowledged+1,"stopped" if cancel else "finished",
                                       **({"feedback":run.observation} if cancel else run.result)))
                elif "login_interval" in run.assignment:
                    # Installation changed before 'started'. Close the lease without opening a browser.
                    self.outbox.append("/events", self.event(run, 1, "stopped"))
                else:
                    return
                run.terminal_queued = True
            except Exception:
                self.status.emit("执行结果保存失败，等待重新同步")

    def confirm_launch(self, run):
        # Enqueue before any terminal result, even for tasks that finish within a heartbeat.
        with run.event_lock:
            if not run.allowed() or run.finished.is_set() or getattr(run, "terminal_queued", False):
                raise BusinessException("任务已停止")
            if run.on_launch is not None:
                event = self.event(run, run.acknowledged + 1, "launch_confirmed")
                self.outbox.append("/events", event)
                run.acknowledged += 1
                run.on_launch = None

    def handle_assignment(self, protocol, assignment, bindings, requested_at):
        run = RemoteRun(assignment, requested_at)
        if getattr(self, "connection_profile", None) and assignment.get("task_id"):
            run.diagnostic_scope = remote_diagnostics.scope(self.connection_profile, assignment)
        if assignment.get("confirm_launch"):
            run.on_launch = self.confirm_launch
        run.components = self.components
        run.on_finished = self.persist_terminal
        self.active[assignment["attempt_id"]] = run
        template = assignment["template"]
        binding = next((b for b in bindings if b["key"] == template["key"]
                        and b["revision"] == template["revision"]), None)
        if binding is None:
            run.finish(False)
            return
        if binding.get("package_digest"):
            from src.frame.services.crm_review import local_digest
            try:
                if binding.get("delivery"):
                    from src.frame.services.crm_delivery import current, saved
                    run.delivery_nonce = binding["delivery"]
                    installation = saved(binding["delivery"])
                    actual = current(installation) if installation and installation["state"] == "installed" else None
                else:
                    actual = local_digest(binding["template_id"], self.software_version)
                if actual != binding["package_digest"]:
                    run.finish(False)
                    return
            except (BusinessException, OSError, ValueError, KeyError, TypeError, ImportError):
                run.finish(False)
                return
        # The server records the start before an external operation can begin.
        self.send_event(run, protocol, "started")
        credentials = protocol.post(f"/tasks/{assignment['attempt_id']}/credentials", {"lease": assignment["lease"]})
        self.send_event(run, protocol, "progress", completed=0, total=1)
        if self.shutdown.is_set() or not run.allowed():
            credentials.clear()
            run.stop()
            run.finish(False)
            return
        self.start_execution.emit(run, binding, credentials)

    def transmit_completion(self, protocol):
        for pk, run in list(self.active.items()):
            with run.event_lock:
                self._transmit_remote(pk, run)
        for pk, run in list(self.local_active.items()):
            with run.event_lock:
                self._transmit_local(pk, run)
        self.outbox.flush(protocol)

    def _transmit_remote(self, pk, run):
        if getattr(run, "terminal_queued", False):
            self.active.pop(pk, None)
            return
        if run.finished.is_set():
            self.persist_terminal(run)
            if getattr(run, "terminal_queued", False) or not getattr(run, "acknowledged", 0):
                self.active.pop(pk, None)
            return
        if run.started.is_set() and not run.stop_requested.is_set():
            paused = run.pause_requested.is_set() and self.manager.managed_paused(run.batch_no)
            resumed = not run.pause_requested.is_set() and self.manager.managed_resumed(run.batch_no)
            if (paused and not run.reported_paused) or (resumed and run.reported_paused):
                self.outbox.append("/events", self.event(run, run.acknowledged + 1, "paused" if paused else "resumed"))
                run.acknowledged += 1
                run.reported_paused = paused

    def _transmit_local(self, pk, run):
        if getattr(run, "terminal_queued", False):
            self.local_active.pop(pk, None)
            return
        if run.finished.is_set():
            self.persist_terminal(run)
            if getattr(run, "terminal_queued", False):
                self.local_active.pop(pk, None)
            return
        counts = run.counts()
        paused = run.pause_requested.is_set() and self.manager.managed_paused(run.batch_no)
        resumed = not run.pause_requested.is_set() and self.manager.managed_resumed(run.batch_no)
        changed = (paused and not run.reported_paused) or (resumed and run.reported_paused)
        if counts != run.sent_counts or changed:
            event = dict(lease=run.lease, sequence=run.acknowledged + 1, completed=counts[0], failed=counts[1],
                         kind=("paused" if paused else "resumed") if changed else "progress")
            self.outbox.append(f"/local-tasks/{pk}/events", event)
            run.acknowledged += 1
            run.sent_counts = counts
            if changed:
                run.reported_paused = paused

    def process_commands(self, protocol, commands):
        for command in commands:
            path = f"/commands/{command['id']}/ack"
            run = (self.active.get(command["attempt_id"]) if command["attempt_id"] is not None
                   else self.local_active.get(command["local_id"]))
            if not run:
                protocol.post(path, {"state": "failed"})
                continue
            ack = protocol.post(path, {"state": "received"})
            if ack and ack.get("state") in ("applied", "failed"):
                continue
            action = command["action"]
            if action == "release":
                self.manager.stop_remote(run.batch_no)
                continue
            if action == "cancel":
                run.cancel_requested.set()
                run.stop()
                if run.started.is_set():
                    self.manager.stop_remote(run.batch_no)
                continue
            if action == "pause":
                run.pause_requested.set()
                self.manager.pause_task(run.batch_no, reason="CRM 暂停")
                if self.manager.managed_paused(run.batch_no):
                    protocol.post(path, {"state": "applied"})
            elif action == "resume":
                run.pause_requested.clear()
                self.manager.resume_task(run.batch_no, reason="CRM 继续")
                if self.manager.managed_resumed(run.batch_no):
                    protocol.post(path, {"state": "applied"})

    def run(self):
        protocol = None
        feedback_pool = ThreadPoolExecutor(max_workers=1,thread_name_prefix="crm-feedback")
        sending = None
        feedback_protocol = None
        desktop_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="crm-desktop")
        desktop_job = None
        diagnostic_job = None
        diagnostic_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="crm-diagnostics")
        inventory_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="crm-inventory")
        watcher = threading.Thread(target=self.watch_leases, daemon=True)
        watcher.start()
        try:
            profile = self.profile.load()
            if self.limits is None:
                from src.frame.services.device_capacity import DeviceCapacity
                self.limits = DeviceCapacity(self.profile.path.parent, bool(profile.get("token")))
            if self.pairing:
                profile = self.pair(profile)
            if not profile.get("token"):
                self.status.emit("未绑定")
                return
            protocol = Protocol(profile["address"], profile["token"])
            feedback_protocol = Protocol(profile["address"], profile["token"])
            if profile.get("local_paused"):
                self.paused_intake.set()
            self.connection_profile = profile
            self.outbox = EventOutbox(self.profile.path.with_name("crm_events.bin"),
                                     profile["address"]+"|"+profile["installation_id"]+"|"+str(profile["device_id"]))
            from src.frame.services import resource_pool
            generation, sequence = None, 0
            while not self.shutdown.is_set():
                self.stop_expired()
                try:
                    self.transmit_completion(protocol)
                    bindings, capabilities, skipped = self.reported_templates(profile)
                    if self.catalog_token is not None:
                        self.sync_templates(protocol, capabilities)
                    used, accounts = resource_pool.snapshot()
                    sent_limit = self.limits.state
                    free = max(0, sent_limit.value - len(self.active) - used)
                    sequence += 1
                    snapshot = dict(generation=generation, sequence=sequence, accounts=accounts) if generation else dict(start=True)
                    requested_at = time.monotonic()
                    paused = self.paused_intake.is_set()
                    if paused != profile.get("local_paused", False):
                        try:
                            self.profile.save(dict(profile, local_paused=paused))
                            profile["local_paused"] = paused
                        except OSError:
                            self.status.emit("接单设置未能保存，重启后请核对")
                    reports = self.desktop.reports if self.desktop.enabled else []
                    response = protocol.post("/heartbeat", dict(protocol=1, software_version=self.software_version,
                        local_paused=paused, resources=snapshot, desktop=1, diagnostics=1, recoveries=reports,
                        capacity_change=sent_limit.payload(), reported_capacity=sent_limit.value,
                        catalog=True, inventory=2, delivery=1, feedback_protocol=3, **heartbeat_policy(), stamp=self.stamp, available=free if self.sent is not None else 0,
                        leases=[dict(attempt_id=pk, lease=r.assignment["lease"])
                                for pk, r in list(self.active.items()) if not r.stop_requested.is_set()],
                        local_leases=[dict(local_id=pk, lease=r.lease)
                                      for pk, r in list(self.local_active.items()) if not r.stop_requested.is_set()]))
                    pending = response.get("diagnostic")
                    if pending and (diagnostic_job is None or diagnostic_job.done()):
                        diagnostic_job = diagnostic_pool.submit(remote_diagnostics.respond, dict(profile), pending)
                    try:
                        update_task_types(response.get("task_types"))
                    except OSError:
                        self.status.emit("任务类型目录暂时无法保存，请检查本地数据目录")
                    self.refresh_inventory(response, inventory_pool)
                    synced = self.update_catalog(response)
                    generation = response.get("generation")
                    self.limits.receive(sent_limit, response)
                    self.capacity = self.limits.state.value
                    if self.sent is None:
                        self.catalog_token = response.get("catalog_token")
                        self.sync_templates(protocol, capabilities)
                        synced = False
                    for pk, run in list(self.active.items()):
                        if pk in response["renewed"]:
                            run.renew(response["lease_seconds"], requested_at)
                        else:
                            run.stop()
                            self.manager.stop_remote(run.batch_no)
                    for pk, run in list(self.local_active.items()):
                        if pk in response.get("local_renewed", []):
                            run.renew(response["lease_seconds"], requested_at)
                        else:
                            run.stop()
                            self.manager.stop_remote(run.batch_no)
                    self.desktop.enabled = response.get("desktop") == 1
                    self.desktop.paused = set(response.get("paused_attempts", []))
                    self.process_commands(protocol, response.get("commands", []))
                    if self.desktop.enabled and (desktop_job is None or desktop_job.done()):
                        if desktop_job and desktop_job.exception():
                            self.status.emit("托管操作暂未同步，将在下次心跳重试")
                        desktop_job = desktop_pool.submit(self.desktop.sync, self, profile, reports,
                                                          response.get("recoveries", []))
                    if sending is None or sending.done():
                        if sending and sending.exception():
                            self.status.emit("进度暂未同步，将在下次心跳重试")
                        sending = feedback_pool.submit(send_feedback, feedback_protocol, list(self.active.values()))
                    summary = (f"托管版本 {len(bindings)} 个" if self.modern else "请升级 CRM 以启用独立接单")
                    if response.get("resource_conflict"):
                        summary += " · 账号占用冲突，请核对其他设备"
                    if skipped:
                        summary += f" · {skipped} 个模板有变更或已停用，请核对"
                    self.status.emit(f"已连接 CRM · 设备 {profile['device_id']} · {summary} · 容量 {self.capacity}")
                    self.intake.emit(response.get("device_name", socket.gethostname()), paused,
                                     response.get("accepting", True))
                    # 心跳发出后本地可能刚开始预留，领取前复核。最终占用在执行器内原子确认。
                    free = min(free, resource_pool.usage()["free"])
                    if synced and response.get("ready") and self.components.ready and self.can_claim(free, response):
                        requested_at = time.monotonic()
                        result = protocol.post("/tasks/claim", dict(generation=generation, sequence=sequence))
                        for assignment in result["tasks"]:
                            if self.shutdown.is_set():
                                break
                            try:
                                self.handle_assignment(protocol, assignment, bindings, requested_at)
                            except (requests.RequestException, AgentError, ValueError, KeyError):
                                run = self.active.get(assignment["attempt_id"])
                                if run:
                                    run.finish(False)
                    delay = min(5, response["heartbeat_seconds"])
                except AgentError as exc:
                    generation = None
                    if exc.status in (401, 403):
                        self.status.emit("设备授权或连接配置无效，请重新绑定")
                        break
                    self.status.emit("CRM 请求异常，正在重连")
                    delay = 2
                except requests.RequestException:
                    generation = None
                    self.status.emit("CRM 连接异常，正在重连")
                    delay = 2
                self.shutdown.wait(delay)
        except Exception as exc:
            self.status.emit(f"CRM 接入失败：{type(exc).__name__}，请核对配置")
        finally:
            self.shutdown.set()
            watcher.join()
            self.desktop.enabled = False
            diagnostic_pool.shutdown(wait=True, cancel_futures=True)
            desktop_pool.shutdown(wait=True, cancel_futures=True)
            inventory_pool.shutdown(wait=True, cancel_futures=True)
            feedback_pool.shutdown(wait=True, cancel_futures=True)
            if feedback_protocol:
                feedback_protocol.close()
            self.connection_profile = None
            for run in [*list(self.active.values()), *list(self.local_active.values())]:
                run.stop()
                self.manager.stop_remote(run.batch_no)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and any(not r.finished.is_set() for r in
                    [*list(self.active.values()), *list(self.local_active.values())]):
                time.sleep(.1)
            if protocol and self.outbox:
                try:
                    self.transmit_completion(protocol)
                except (AgentError, requests.RequestException):
                    pass
            if protocol:
                protocol.close()


def send_feedback(protocol, runs):
    """批量发送在线账号的最新反馈，每台设备每批最多 50 个账号。"""
    pending = {}
    for run in runs:
        if not isinstance(run, RemoteRun):
            continue
        with run.event_lock:
            if (run.finished.is_set() or not run.allowed()
                    or run.observation.get("seq",0)<=max(run.sent_feedback, getattr(run,"rejected_feedback",0)) or run.next_feedback>time.monotonic()):
                continue
            pk = run.assignment["attempt_id"]
            pending[pk] = (run, dict(run.observation,attempt_id=pk,lease=run.assignment["lease"]))
    # 以 requests 的默认 JSON 转义方式计费。中文和 emoji 可能占多个转义字节。
    batches, batch, size = [], [], 16
    for _, item in pending.values():
        cost = len(json.dumps(item, ensure_ascii=True).encode()) + 2
        if batch and (len(batch) >= 50 or size + cost > 256 * 1024):
            batches.append(batch)
            batch, size = [], 16
        batch.append(item)
        size += cost
    if batch:
        batches.append(batch)
    failed = False
    for items in batches:
        try:
            result = protocol.post("/feedback", {"items": items})
        except Exception:
            # 故障时不确认，保留最新值。避免首批故障导致后续账号一直无法上报。
            result = {}
            failed = True
        confirmed = {tuple(pair) for pair in result.get("ack", [])}
        rejected = {tuple(pair) for pair in result.get("rejected", [])}
        for sent in items:
            pk, seq = sent["attempt_id"], sent["seq"]
            run, _ = pending[pk]
            with run.event_lock:
                if (pk, seq) in confirmed:
                    run.sent_feedback = seq
                    delay = 24
                elif (pk, seq) in rejected:
                    # 永久无效的样本不再重试，但其后新产生的样本仍正常发送。
                    run.rejected_feedback = seq
                    delay = 0
                else:
                    delay = 10
                # 请求期间仍在采集。普通进度继续合并，新的结论和节点切换优先发送。
                current = run.observation
                point = current.get("point", {})
                previous = sent.get("point", {})
                if current.get("seq") == seq or (
                        point.get("status") in ("learning", "in_progress")
                        and point.get("step") == previous.get("step")
                        and current.get("issue") == sent.get("issue")
                        and current.get("login") == sent.get("login")
                        and current.get("held") == sent.get("held")):
                    run.next_feedback = time.monotonic() + delay
    if failed:
        raise RuntimeError("部分进度暂未同步")
