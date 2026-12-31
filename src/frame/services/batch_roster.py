"""本地 Excel 批次。原行号决定执行范围，组号独立于每次提交的 action_id。"""
from dataclasses import dataclass, field
import hmac
import secrets
import json
from uuid import uuid4

from openpyxl.utils.cell import coordinate_from_string

from src.frame.common.exceptions import BusinessException
from src.frame.services import resource_pool, user_import_service as imports


_SESSION_KEY = secrets.token_bytes(32)


def _protect(key):
    import win32crypt
    return win32crypt.CryptProtectData(key, "Roster comparison", None, None, None, 1).hex()


def _comparison_key(previous):
    # Never persist a plaintext key, password or an unkeyed password digest.
    if previous and previous.get("comparison"):
        try:
            import win32crypt
            key = win32crypt.CryptUnprotectData(bytes.fromhex(previous["comparison"]), None, None, None, 1)[1]
            if len(key) == 32:
                return key, True
        except (ImportError, ValueError, TypeError, OSError):
            pass
        except Exception:
            # DPAPI is bound to the original Windows user. Moving the DB is supported.
            pass
    return (_SESSION_KEY if previous is not None else secrets.token_bytes(32)), False


def ranges(rows, col=""):
    parts = []
    for row in rows:
        if not parts or parts[-1][1] + 1 != row:
            parts.append([row, row])
        else:
            parts[-1][1] = row
    return "、".join(f"{col}{a}:{col}{b}" if a != b else f"{col}{a}" for a, b in parts)


def member(row, name):
    name = name.strip()
    return [row, imports.account_digest([name]), (name[:2] if len(name) > 2 else "") + "***"]


def get_group(conn, batch_id):
    return [dict(r) for r in conn.execute("""SELECT r.*, b.batch_no,b.execute_status,b.action_id,b.create_time,
        b.task_tmpl_id,b.priority,b.remark,b.total_user,b.success_user,b.fail_user,s.payload
        FROM tb_local_roster r JOIN tb_task_batch b ON b.id=r.batch_id
        JOIN tb_batch_config_snapshot s ON s.batch_id=r.batch_id
        WHERE group_no=(SELECT group_no FROM tb_local_roster WHERE batch_id=?) ORDER BY ordinal""", (batch_id,))]


def assert_editable(group):
    if not group or any(b["execute_status"] or b["action_id"] is not None for b in group):
        raise BusinessException("仅整组均未启动的待运行任务可以编辑")


def occupied(conn, template_id, exclude=(), *, pending=True):
    # 旧任务没有行清单。运行中的旧表无法核实账号时，不能冒险放行。
    matches = {}
    for batch in conn.execute("""SELECT b.id,b.batch_no,b.user_info,b.user_mode,b.execute_status,
            b.action_id,r.members,r.group_no,r.skipped,s.payload
        FROM tb_task_batch b LEFT JOIN tb_local_roster r ON r.batch_id=b.id
        LEFT JOIN tb_batch_config_snapshot s ON s.batch_id=b.id
        WHERE b.task_tmpl_id=? AND b.execute_status IN (0,1) AND b.user_mode IN (1,2)
        AND b.batch_no NOT LIKE 'CRM-%' ORDER BY b.execute_status, b.id""", (template_id,)):
        active = batch["execute_status"] == 1
        if batch["id"] in exclude or not (active or pending):
            continue
        if batch["members"]:
            people = json.loads(batch["members"])
            if active:
                running = {r[0] for r in conn.execute(
                    "SELECT sheet_row FROM tb_local_attempt WHERE batch_id=? AND action_id=?",
                    (batch["id"], batch["action_id"]))}
                if running:
                    people = [p for p in people if p[0] in running]
        else:
            try:
                info = json.loads(batch["user_info"])
                if batch["user_mode"] == 1:
                    users, errors = imports.review_excel(info)
                    expected = json.loads(batch["payload"] or "{}").get("user_range_signature")
                    if errors or (expected and imports.account_digest(u["username"] for u in users) != expected):
                        raise ValueError
                else:
                    users = info
                people = [member(i, u["username"]) for i, u in enumerate(users, 1)]
            except Exception:
                if active:
                    raise BusinessException(f"无法核实运行中批次 {batch['batch_no']} 的账号，请稍后重试") from None
                continue
        state = "排队或运行中" if active else "待运行"
        label = f"{batch['group_no'] or ''} {batch['batch_no']} · {state}".strip()
        for _, key, _ in people:
            matches[key] = (active, label)
    return matches


@dataclass
class Preview:
    source: dict
    template_id: int
    size: int
    members: list
    blanks: list
    missing: dict
    busy: dict
    pending: dict
    errors: list
    choices: tuple
    signatures: list
    policy: str = "finish"
    gap: int = 0
    sheet_rows: int | None = field(default=None, compare=False)
    comparison_key: bytes = field(default=b"", repr=False, compare=False)
    checks: dict = field(default_factory=dict, repr=False)
    comparable: bool = field(default=False, compare=False)

    @property
    def chunks(self):
        step = self.size or len(self.members) or 1
        return [self.members[i:i+step] for i in range(0, len(self.members), step)]

    def descriptions(self):
        a, p = (coordinate_from_string(self.source[f"{key}_start_cell"])[0] for key in ("username", "password"))
        for n, chunk in enumerate(self.chunks, 1):
            rows = [m[0] for m in chunk]
            yield f"第 {n} 批 · {len(rows)} 人    账号 {ranges(rows, a)}    密码 {ranges(rows, p)}"

    def notes(self):
        if self.blanks:
            yield f"空行已跳过 {len(self.blanks)} 行 · {ranges(self.blanks)}"
        for row, reason in self.missing.items():
            yield f"第 {row} 行 · {reason}"
        for items in (self.busy, self.pending):
            for row, reason in items.items():
                yield f"第 {row} 行 · {reason}"


def preview(conn, template_id, source, size=0, choices=(False, False, False), exclude=(),
            policy="finish", gap=0, *, previous=None, comparison_key=None):
    if policy not in ("launch", "finish") or type(gap) is not int or not 0 <= gap <= 86400:
        raise BusinessException("请检查批次运行方式与间隔")
    if type(size) is not int or size < 0 or "selected_rows" in source:
        raise BusinessException("请选择连续的原表范围，并核对每批人数")
    stats = {}
    valid, missing, blanks, errors = imports.scan_excel(source, sheet_stats=stats)
    matches = occupied(conn, template_id, exclude) if template_id else {}
    busy, pending, people = {}, {}, []
    for i, user in valid.items():
        person = member(i, user["username"])
        if person[1] in matches:
            active, label = matches[person[1]]
            (busy if active else pending)[i] = f"{person[2]} · {label}"
            if active or choices[2]:
                continue
        people.append(person)
    if missing and not choices[0]:
        errors.append("请补全缺项，或确认跳过缺项行。")
    if busy and not choices[1]:
        errors.append("请确认跳过已排队或运行中的账号。")
    if not people:
        errors.append("没有可提交的账号，请调整范围。")
    if min(size or len(people), len(people)) > resource_pool.capacity:
        errors.append(f"单批超过设备容量 {resource_pool.capacity} 人，请缩小范围或按人数拆分。")
    plan = Preview(source, template_id, size, people, blanks, missing, busy, pending, errors, choices, [])
    plan.sheet_rows = stats.get("rows")
    plan.comparison_key, plan.comparable = (comparison_key, False) if comparison_key else _comparison_key(previous)
    for row, digest, _ in people:
        payload = f"{row}:{digest}:{valid[row]['password']}".encode()
        plan.checks[str(row)] = hmac.digest(plan.comparison_key, payload, "sha256").hex()
    if len(plan.chunks) > 1:
        plan.policy, plan.gap = policy, gap
    plan.signatures = [imports.account_digest(valid[m[0]]["username"] for m in chunk) for chunk in plan.chunks]
    return plan


def save_group(conn, plan, *, overrides, node_overrides, scope, priority, original=None):
    from src.frame.services import snapshot_service as snapshots
    from src.frame.services.batch_service import prepare_snapshot, insert_batch
    from src.frame.services.template_service import require_local

    require_local(conn, plan.template_id)
    if type(priority) is not int or not 1 <= priority <= 10:
        raise BusinessException("优先级必须在 1 到 10 之间")
    if not conn.execute("SELECT 1 FROM tb_task_tmpl WHERE id=? AND status=1", (plan.template_id,)).fetchone():
        raise BusinessException("模板已停用，请重新选择")
    if original:
        assert_editable(original)
        if get_group(conn, original[0]["batch_id"]) != original or scope != "batch":
            raise BusinessException("原组已变化或保存范围不正确，请重新打开编辑")
    original = original or []
    fresh = preview(conn, plan.template_id, plan.source, plan.size, plan.choices,
                    {b["batch_id"] for b in original}, plan.policy, plan.gap, comparison_key=plan.comparison_key)
    if fresh != plan or fresh.errors:
        raise BusinessException("名单、容量或重复账号已变化，请重新检查预览并确认")
    snapshot = prepare_snapshot(conn, plan.template_id, overrides, node_overrides, scope)
    group = original[0]["group_no"] if original else "G" + uuid4().hex[:12]
    settings = dict(size=plan.size, source=plan.source, blanks=plan.blanks, missing=plan.missing,
                    busy=plan.busy, pending=plan.pending if plan.choices[2] else {})
    settings["sheet_rows"] = fresh.sheet_rows
    try:
        settings["comparison"] = _protect(fresh.comparison_key)
    except Exception:
        # Old or non-Windows installations can still create and run local batches.
        pass
    else:
        settings["checks"] = fresh.checks
    if len(plan.chunks) > 1:
        settings.update(policy=plan.policy, gap=plan.gap)
    metadata = json.dumps(settings, ensure_ascii=False)
    ids = []
    created = original[0]["create_time"] if original else conn.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
    for i, chunk in enumerate(plan.chunks):
        info = dict(plan.source, selected_rows=[p[0] for p in chunk])
        snapshot["user_range_signature"] = plan.signatures[i]
        if i < len(original):
            batch_id = original[i]["batch_id"]
            conn.execute("""UPDATE tb_task_batch SET task_tmpl_id=?,user_info=?,total_user=?,priority=? WHERE id=?""",
                         (plan.template_id, json.dumps(info), len(chunk), priority, batch_id))
            snapshots.save(conn, batch_id, snapshot)
        else:
            batch_id = insert_batch(conn, snapshot, 1, info, priority, len(chunk), 1)
            conn.execute("UPDATE tb_task_batch SET create_time=? WHERE id=?", (created, batch_id))
        conn.execute("""INSERT INTO tb_local_roster(batch_id,group_no,ordinal,plan,members) VALUES(?,?,?,?,?)
            ON CONFLICT(batch_id) DO UPDATE SET plan=excluded.plan,members=excluded.members""",
                     (batch_id, group, i+1, metadata, json.dumps(chunk)))
        ids.append(batch_id)
    # 仅整组未启动的草稿允许缩批，原有历史不可删除。
    for old in original[len(ids):]:
        conn.execute("DELETE FROM tb_task_batch WHERE id=? AND execute_status=0 AND action_id IS NULL",
                     (old["batch_id"],))
    return ids


class StartConflict(BusinessException):
    def __init__(self, conflicts):
        self.conflicts = tuple(conflicts)
        super().__init__("以下账号已排队或运行，是否跳过并提交剩余账号？\n" +
                         "\n".join(line for _, _, _, line in conflicts))


def latest(conn, batch_id):
    return dict(conn.execute("""SELECT sheet_row,result FROM tb_local_attempt
        WHERE batch_id=? AND result IS NOT NULL ORDER BY action_id""", (batch_id,)))


def prepare_start(conn, configs, confirmed, retry_rows):
    """在提交事务内复核。只缩小本轮名单，原选区和创建快照不变。"""
    occupied_by_template = {}
    conflicts, accepted, tracked = [], [], []
    for config in configs:
        b = config["batch_info"]
        bid, template = b["id"], b["task_tmpl_id"]
        rec = conn.execute("SELECT * FROM tb_local_roster WHERE batch_id=?", (bid,)).fetchone()
        if retry_rows is not None and not rec:
            raise BusinessException("该批次没有可供重试的原行记录")
        if not b["user_mode"] or config.get("remote_run"):
            accepted.append(config)
            continue
        if template not in occupied_by_template:
            occupied_by_template[template] = occupied(conn, template, pending=False)
        busy = occupied_by_template[template]
        if not rec:
            if b["user_mode"] == 1 and b["user_info"].get("selected_rows") is not None:
                raise BusinessException("缺少该批次的原行清单，请重新检查任务")
            if b["user_mode"] == 1:
                users, errors = imports.review_excel(b["user_info"])
                if errors:
                    raise BusinessException(errors[0])
            else:
                users = b["user_info"]
            for u in users:
                key = member(0, u["username"])[1]
                if key in busy:
                    raise BusinessException("该模板已有相同账号提交，请核对原批次")
                busy[key] = (True, b["batch_no"])
            accepted.append(config)
            continue

        people = json.loads(rec["members"])
        if [m[0] for m in people] != b["user_info"].get("selected_rows"):
            raise BusinessException("批次行号与保存的名单不一致，请重新核对")
        recovery = b.get("recovery")
        retry = retry_rows is not None or bool(recovery and recovery[0]["retry"])
        if recovery:
            rows = {a["sheet_row"] for a in recovery[1]}
            people = [m for m in people if m[0] in rows]
            if not people or len(people) != len(rows):
                raise BusinessException("原批次行号不一致，请单独核对")
        if retry and not recovery:
            results = latest(conn, bid)
            # A manual stop can be restarted individually, never as part of a bulk failure retry.
            allowed = (0, 2) if len(retry_rows) == 1 else (0,)
            if not retry_rows or any(type(i) is not int or results.get(i) not in allowed for i in retry_rows):
                raise BusinessException("请选择本批当前仍失败的账号")
            people = [m for m in people if m[0] in retry_rows]
        active, skipped = [], json.loads(rec["skipped"]) if recovery else []
        for i, key, mask in people:
            if key in busy:
                reason = f"{b['batch_no']} 第 {i} 行 · {mask} · 与 {busy[key][1]} 重复"
                conflicts.append((bid, i, key, reason))
                skipped.append(reason)
            else:
                busy[key] = (True, b["batch_no"])
                active.append(i)
        tracked.append((b, rec["skipped"], active, skipped, retry))
        config["previous_skips"] = rec["skipped"]
        if not active:
            continue
        if len(active) > resource_pool.capacity:
            raise BusinessException("批次人数超过当前设备容量，请重新拆分")
        b["user_info"] = dict(b["user_info"], selected_rows=active)
        valid, missing, blanks, errors = imports.scan_excel(b["user_info"])
        actual = [member(i, user["username"]) for i, user in valid.items()]
        if errors or missing or blanks or len(valid) != len(active) or actual != [p for p in people if p[0] in valid]:
            raise imports.UserDataChanged("Excel 账号、行号或密码有效性发生变化，请核对原表")
        config["user_range_signature"] = imports.account_digest(v["username"] for v in valid.values())
        config["roster_rows"] = {v["username"]: i for i, v in valid.items()}
        config["retry"] = retry
        if not retry:
            plan = json.loads(rec["plan"])
            config.update(group_no=rec["group_no"], ordinal=rec["ordinal"],
                          policy=plan.get("policy", "finish"), gap=plan.get("gap", 0))
        accepted.append(config)
    if not accepted:
        raise BusinessException("本次账号全部重复，原批次已保留，未提交空队列")
    if conflicts and tuple(conflicts) != confirmed:
        raise StartConflict(conflicts)
    return accepted, tracked


def register(conn, action, tracked):
    for batch, prior, rows, skipped, retry in tracked:
        bid = batch["id"]
        if not retry:
            conn.execute("UPDATE tb_local_roster SET skipped=? WHERE batch_id=?", (json.dumps(skipped), bid))
            conn.execute("UPDATE tb_task_batch SET total_user=?,execute_status=?,action_id=? WHERE id=?",
                         (len(rows), 1 if rows else 2, action, bid))
        conn.executemany("INSERT INTO tb_local_attempt(batch_id,action_id,sheet_row) VALUES(?,?,?)",
                         [(bid, action, i) for i in rows])


def rollback_start(conn, action, tracked):
    for batch, prior, *_ in tracked:
        bid = batch["id"]
        conn.execute("DELETE FROM tb_local_attempt WHERE batch_id=? AND action_id=?", (bid, action))
        conn.execute("UPDATE tb_local_roster SET skipped=? WHERE batch_id=?", (prior, bid))
        conn.execute("UPDATE tb_task_batch SET total_user=?,execute_status=?,action_id=? WHERE id=?",
                     (batch["total_user"], batch["previous_status"], batch["previous_action"], bid))


def cancel_unstarted(database, config):
    """排队后原表变化，本轮还未启动任何账号，撤销本轮计数并恢复可编辑状态。"""
    batch = config["batch_info"]
    with database.task_batch_dao.get_db_connection(write=True) as conn:
        current = conn.execute("SELECT action_id FROM tb_task_batch WHERE id=?", (batch["id"],)).fetchone()
        if current and current[0] == batch["action_id"]:
            rollback_start(conn, current[0], [(batch, config["previous_skips"])])
            if "prior_dispatch" in config:
                from src.frame.services.local_schedule import rollback
                rollback(conn, config)


def finish_row(database, batch, row, success, task_id=None, *, stopped=False):
    bid = batch["id"]
    with database.task_batch_dao.get_db_connection(write=True) as conn:
        changed = conn.execute("""UPDATE tb_local_attempt SET result=?,task_id=?,finished_at=CURRENT_TIMESTAMP
            WHERE batch_id=? AND action_id=? AND sheet_row=? AND result IS NULL""",
            (2 if stopped else int(bool(success)), task_id, bid, batch["action_id"], row))
        if changed.rowcount:
            results = list(latest(conn, bid).values())
            conn.execute("UPDATE tb_task_batch SET success_user=?,fail_user=? WHERE id=?",
                         (results.count(1), results.count(0), bid))
