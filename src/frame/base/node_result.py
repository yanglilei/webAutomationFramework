"""Explicit scheduler decisions and bounded, per-attempt observations."""
import time
import json
from dataclasses import dataclass
from datetime import datetime, timezone

from src.frame.services.feedback_contract import check, checked_text, TEXT_SPEC
from src.frame.services import local_feedback


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str = ""
    status: str = ""


class Observations:
    """业务反馈入口。组件只提供本次真实读到的一条单行文本，不需要 FEEDBACK 声明。

    progress、completed、abnormal 分别报告进行中、已完成、异常。三者均不改变流程。
    需要结束时另行返回 finish 或 fail。没有读数时不调用，不传账号、凭据或页面原文。
    text 最多 500 个字符。框架负责记录节点、采集时间及分流，只有远程任务会通知 CRM。
    measure、score、result 仍供旧版本调用。
    """
    def __init__(self, node):
        self.node = node
        self.log_time = None
        self.last_issue = None
        self.spec = self._feedback_spec(node)

    @staticmethod
    def _feedback_spec(node):
        """按本次实际加载的组件选择反馈协议，不改写节点定义或批次快照。"""
        config = getattr(node, "node_config", {})
        path = config.get("component_path")
        remote = getattr(node, "task_config", {}).get("remote_run")
        if path and not remote and not config.get("archive_digest"):
            from src.frame.services.component_library import is_development_file

            # 从版本库切回开发源码后，旧快照仍可能声明 learning 或 mode=none。
            # 本地源码直接提交文本。只覆盖反馈协议，保留组件的业务字段和默认值。
            if is_development_file(path):
                return TEXT_SPEC

        # 归档、CRM 托管组件和来源不明的旧节点继续按各自保存的协议校验。
        definition = config.get("component_definition")
        if isinstance(definition, str):
            definition = json.loads(definition)
        return (definition or {}).get("feedback")

    def post(self, **values):
        callback = getattr(self.node.user_manager, "observe", None)
        if callback:
            callback(self.node.node_config.get("code"), **values)

    def unavailable(self, reason="read_failed"):
        if self.last_issue != reason:
            self.post(issue="read_failed")
            self.last_issue = reason

    def measure(self, value, target=None, *, unit="seconds"):
        """把平台常见的秒数、分钟数或百分比读数转换成标准详情。"""
        import re
        def convert(raw):
            if raw is None:
                return None
            text = str(raw).strip().rstrip("%").removesuffix("分钟").strip()
            if not re.fullmatch(r"(?:[0-9]+:){0,2}[0-9]+(?:[.][0-9]+)?",text):
                return None
            parts = text.split(":")
            if len(parts)>1 and unit not in ("seconds","remaining"):
                return None
            return sum(float(v)*60**i for i,v in enumerate(reversed(parts)))
        current, total = convert(value), convert(target)
        if current is None or (unit=="percent" and current>100):
            self.unavailable()
            return
        details = {unit: current}
        if total and unit in ("seconds","minutes"):
            details["target_"+unit]=total
        self.progress("learning",**details)

    def score(self, value):
        """上报成绩。成绩不是学习进度，CRM 会在反馈表中单独显示。"""
        import math
        try:
            score = float(value)
            if not math.isfinite(score):
                raise ValueError
        except (TypeError, ValueError):
            self.unavailable()
            return
        self.result("score_available", score=score)

    def progress(self, text=None, **details):
        """本次进度整句替换上次反馈。例如 self.feedback.progress("【专题 A】进度 0%")。"""
        if self.spec and self.spec != TEXT_SPEC or (not self.spec and details):
            # 旧版本首参是状态码，也允许以 status=... 传入。
            self._send(details.pop("status", text), details, False)
            return
        self._text("in_progress", None if details else text)

    def completed(self, text):
        """有明确完成依据时调用。单次切换视频或专题不代表整个业务目标已达成。"""
        self._text("completed", text)

    def abnormal(self, text):
        """平台明确的业务异常。临时读不到进度无需调用；登录异常走独立通道。"""
        self._text("abnormal", text)

    def _text(self, status, text):
        try:
            text = checked_text(status, text)
        except (ValueError, TypeError):
            if self.last_issue != "invalid_data":
                self.node.logger.warning("忽略无效反馈，请传入 1 至 500 字的单行文本")
            self.last_issue = "invalid_data"
            return
        self.last_issue = None
        at = datetime.now(timezone.utc).isoformat()
        final = status != "in_progress"
        # 运行记录挂在任务上，重登或更换节点实例不丢失上一条读数。
        record = getattr(getattr(self.node, "_task", None), "feedback_record", None)
        if record is not None:
            if getattr(self.node, "node_type", "") == "monitor":
                record.enter_monitor(at)
            record.update(status, text, self.node.node_config.get("name", ""), at)
        self.post(status=status, text=text, at=at, final=final)
        moment = time.monotonic()
        if final or self.log_time is None or moment - self.log_time >= local_feedback.interval:
            self.node.logger.info("平台反馈 %s", text)
            if not final:
                self.log_time = moment

    def result(self, status, **details):
        if self.spec == TEXT_SPEC:
            # 新组件的动作只控制流程，避免显式反馈后又被旧动作覆盖。
            return
        self._send(status, details, True)

    def _send(self, status, details, final):
        if self.spec:
            try:
                check(self.spec, status, details)
            except (ValueError, TypeError):
                # 轮询可能连续失败。只提示一次，避免把反馈原文、账号等写进日志。
                if self.last_issue != "invalid_data":
                    self.node.logger.warning("忽略无效反馈，请核对组件版本及其声明的状态和详情字段")
                self.last_issue = "invalid_data"
                self.post(issue="invalid_data")
                return
        self.last_issue = None
        record = getattr(getattr(self.node, "_task", None), "feedback_record", None)
        if record is not None:
            if getattr(self.node, "node_type", "") == "monitor":
                record.enter_monitor()
            fields = (self.spec or {}).get("details", {})
            summary = " · ".join(f"{fields[k]['label']} {v}{fields[k].get('unit','')}" for k,v in details.items() if k in fields)
            record.update(status, summary, self.node.node_config.get("name", ""), datetime.now(timezone.utc).isoformat())
        self.post(status=status, details=details, final=final)
        moment = time.monotonic()
        if final or self.log_time is None or moment - self.log_time >= local_feedback.interval:
            self.node.logger.info("平台反馈 %s %s", status, details)
            self.log_time = moment


class NodeActions:
    """所有组件共享的明确动作。

    返回 ``Decision`` 后由任务框架统一处理流程跳转、重登、日志和终态，
    组件不需要修改 ``node_result`` 内部字段。
    """
    @property
    def feedback(self):
        if not hasattr(self, "_observations"):
            self._observations = Observations(self)
        return self._observations

    def ready(self):
        return Decision("continue")

    def entered(self, name):
        return Decision("entered", name)

    def fail(self, reason):
        return Decision("failed", reason or "节点执行失败")

    def finish(self, reason, status=""):
        return Decision("finished", reason, status)

    def no_courses(self):
        return self.finish("平台明确无课程", "no_courses")

    def all_courses_completed(self):
        return self.finish("所选课程全部完成", "all_courses_completed")

    def switch_course(self, reason="切换课程"):
        return Decision("switch", reason)

    def course_completed(self):
        return Decision("switch", "本课完成", "course_completed")

    def keep_monitoring(self):
        return Decision("poll")

    def resolve_decision(self, value):
        """消费动作并把标准结果写入节点运行结果。"""
        if value.status:
            self.feedback.result(value.status)
        failed = value.action == "failed"
        self.node_result.update(outcome=value.action, is_success=not failed,
                                error_msg=value.reason if failed else "", reason=value.reason)
        if value.reason:
            (self.logger.error if failed else self.logger.info)(value.reason)
        return value.action == "continue"

    def migrated_login(self, result):
        if isinstance(result, Decision):
            return result
        ok, message = result
        return self.ready() if ok else self.fail(message)

    def migrated_entry(self, result, entering=False):
        if isinstance(result, Decision):
            return result
        ok, message = result
        if not ok:
            return self.fail(message)
        return self.entered(message) if entering else self.ready()
