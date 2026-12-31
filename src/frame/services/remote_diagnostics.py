"""Serve only explicitly requested, allowlisted metadata from one bound attempt."""
import hashlib
import json


def scope(profile, assignment):
    # Identical numeric IDs on different installations must never mix.
    identity = [profile["address"].strip().rstrip("/"), profile["installation_id"], profile["device_id"],
                assignment["task_id"], assignment["attempt_id"]]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def describe(row):
    module = row["module"].lower()
    phase = next((label for word, label in (("login", "登录"), ("monitor", "监控"), ("driver", "浏览器"),
                  ("browser", "浏览器"), ("feedback", "反馈")) if word in module), "执行")
    text = row["detail"].lower()
    if "timeout" in text or "超时" in text:
        kind = "等待超时"
    elif "targetclosed" in text or "has been closed" in text or "浏览器关闭" in text:
        kind = "浏览器关闭"
    elif "connectionerror" in text or "net::err_" in text or "连接异常" in text:
        kind = "连接异常"
    elif row["level"] == "INFO":
        kind = "运行记录"
    elif row["level"] == "WARNING":
        kind = "运行提醒"
    else:
        kind = "执行异常"
    return dict(at=int(row["created"]), level=row["level"], phase=phase, kind=kind)


def collect(history, profile, request):
    key = scope(profile, request)
    rows = history.read(remote_scope=key)
    return [describe(row) for row in rows if row.get("batch") == f"CRM-{request['attempt_id']}"
            and row["level"] in ("INFO", "WARNING", "ERROR", "CRITICAL")][-40:]


def respond(profile, request):
    from src.frame.services.crm_agent import Protocol
    from src.frame.common.qt_log_redirector import qt_logger
    if not qt_logger.history or not isinstance(request, dict):
        return
    protocol = Protocol(profile["address"], profile["token"])
    try:
        payload = {k: request[k] for k in ("task_id", "attempt_id", "ticket")}
        payload["rows"] = collect(qt_logger.history, profile, request)
        protocol.post("/desktop/diagnostics", payload)
    finally:
        protocol.close()
