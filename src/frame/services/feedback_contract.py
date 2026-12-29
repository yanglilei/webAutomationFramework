"""Versioned, data-only feedback contract shared with the desktop client.

新组件直接调用 self.feedback，旧版声明仅供已发布版本和旧源码使用。
"""
import ast
import math
import re
from dataclasses import dataclass


class FeedbackScope:
    """反馈所属业务范围，按组件主要产出的业务事实选择一个。"""
    COURSE = "course"       # 课程学习、课程完成、课程合格状态
    VIDEO = "video"         # 单个视频的播放位置或视频完成状态
    EXAM = "exam"           # 考试、测验、成绩和合格结果
    TASK = "task"           # 作业提交、资料采集、下载等独立操作
    PROJECT = "project"     # 项目级汇总结果，不能确定到单课时使用


class FeedbackStatus:
    """CRM 支持的标准状态。过程状态放进 progress，结论状态放进 result。"""
    LEARNING = "learning"                       # 已取得有效学习进度，仍在进行
    QUALIFIED = "qualified"                     # 平台明确判定合格
    NOT_QUALIFIED = "not_qualified"             # 平台明确判定不合格
    COURSE_COMPLETED = "course_completed"       # 当前这一门课已经完成
    ALL_COURSES_COMPLETED = "all_courses_completed"  # 指定范围内没有剩余课程
    NO_COURSES = "no_courses"                   # 平台明确返回没有可学习课程
    SCORE_AVAILABLE = "score_available"         # 成绩已经可以读取
    SUBMITTED = "submitted"                     # 作业或资料已提交
    PENDING_SCORE = "pending_score"             # 已完成操作，但平台尚未出分
    NOT_OPEN = "not_open"                       # 课程或考试尚未开放
    COMPLETED = "completed"                     # 非课程类任务已完成
    INCOMPLETE = "incomplete"                   # 平台明确判定未完成


@dataclass(frozen=True)
class FeedbackField:
    """反馈详情字段。

    ``key`` 用于程序传输，``label`` 用于 CRM 展示。优先使用下面的工厂，
    只有单位不在常用范围内时才直接构造 FeedbackField。
    """
    key: str
    label: str
    type: str = "number"
    unit: str = ""
    required_for: tuple[str, ...] = ()

    def as_dict(self):
        value = {"label": self.label, "unit": self.unit, "type": self.type}
        if self.required_for:
            value["required_for"] = list(self.required_for)
        return {self.key: value}

    @classmethod
    def minutes(cls, key="minutes", label="分钟", required_for=()):
        """记录累计学习分钟数，适合课程总学习时长。"""
        return cls(key, label, unit="分钟", required_for=tuple(required_for))

    @classmethod
    def seconds(cls, key="seconds", label="秒", required_for=()):
        """记录视频播放位置或剩余秒数，适合短周期轮询。"""
        return cls(key, label, unit="秒", required_for=tuple(required_for))

    @classmethod
    def percent(cls, key="percent", label="进度", required_for=()):
        """记录 0 到 100 的百分比，必须来自平台明确的百分比字段。"""
        return cls(key, label, unit="%", required_for=tuple(required_for))

    @classmethod
    def score(cls, key="score", label="成绩", required_for=()):
        """记录平台成绩，适合考试或测验结果。"""
        return cls(key, label, unit="分", required_for=tuple(required_for))


@dataclass(frozen=True)
class FeedbackSpec:
    """旧版组件的结构化反馈声明。新组件直接调用 self.feedback，无需声明。

    ``scope`` 说明业务范围，``progress`` 放可重复上报的过程状态，
    ``result`` 放节点结束时的业务结论，``fields`` 列出可上报的详情字段。
    历史组件的 none 表示无业务反馈。新版组件没有业务读数时直接跳过调用。
    """
    scope: str
    progress: tuple[str, ...] = ()
    result: tuple[str, ...] = ()
    fields: tuple[FeedbackField, ...] = ()

    def __init__(self, scope, progress=(), result=(), fields=(), details=None):
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "progress", tuple(progress))
        object.__setattr__(self, "result", tuple(result))
        if details is not None:
            fields = tuple(FeedbackField(k, v["label"], v["type"], v.get("unit", ""),
                                         tuple(v.get("required_for", ())))
                          for k, v in details.items())
        object.__setattr__(self, "fields", tuple(fields))

    @classmethod
    def none(cls):
        """声明组件不产生业务反馈，但登录结果仍由框架单独记录。"""
        return {"mode": "none"}

    def as_dict(self):
        details = {}
        for field in self.fields:
            details.update(field.as_dict())
        return {"scope": self.scope, "progress": list(self.progress),
                "result": list(self.result), "details": details}

    def get(self, key, default=None):
        return self.as_dict().get(key, default)

    def items(self):
        return self.as_dict().items()

STATES = {"score_available", "learning", "qualified", "not_qualified", "course_completed", "all_courses_completed",
          "no_courses", "submitted", "pending_score", "not_open", "completed", "incomplete"}


def declaration(raw):
    try:
        tree = ast.parse(raw.decode("utf-8-sig"))
        values = [n.value for n in tree.body if isinstance(n, ast.Assign)
                  and any(isinstance(t, ast.Name) and t.id == "FEEDBACK" for t in n.targets)]
        if not values:
            return None
        if len(values) != 1 or sum(1 for _ in ast.walk(values[0])) > 600:
            raise ValueError()
        spec = _declaration_value(values[0])
        validate(spec)
        return spec
    except (TypeError, SyntaxError, RecursionError, ValueError, UnicodeError) as e:
        raise ValueError("组件 FEEDBACK 静态声明无效") from e


def _declaration_value(node):
    """解析反馈声明允许的字面量和工厂调用，不执行组件源码。"""
    if isinstance(node, ast.Dict):
        return {_declaration_value(k): _declaration_value(v) for k, v in zip(node.keys, node.values)}
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [_declaration_value(v) for v in node.elts]
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Attribute):
        owner = node.value.id if isinstance(node.value, ast.Name) else None
        owners = {"FeedbackScope": FeedbackScope, "FeedbackStatus": FeedbackStatus}
        if owner in owners and hasattr(owners[owner], node.attr):
            return getattr(owners[owner], node.attr)
        raise ValueError()
    if isinstance(node, ast.Call):
        name = ast.unparse(node.func)
        args = [_declaration_value(v) for v in node.args]
        kwargs = {k.arg: _declaration_value(k.value) for k in node.keywords if k.arg}
        if name == "FeedbackSpec.none":
            return {"mode": "none"}
        if name == "FeedbackSpec":
            fields = kwargs.pop("fields", kwargs.pop("details", []))
            details = fields if isinstance(fields, dict) else {}
            for field in fields if not isinstance(fields, dict) else ():
                if not isinstance(field, dict) or len(field) != 1:
                    raise ValueError()
                details.update(field)
            return {"scope": kwargs["scope"], "progress": kwargs.get("progress", []),
                    "result": kwargs.get("result", []), "details": details}
        if name.startswith("FeedbackField."):
            method = name.rsplit(".", 1)[1]
            if method not in {"minutes", "seconds", "percent", "score"}:
                raise ValueError()
            return getattr(FeedbackField, method)(*args, **kwargs).as_dict()
    raise ValueError()


TEXT_SPEC = {"mode": "text"}
TEXT_STATES = ("in_progress", "completed", "abnormal")


def checked_text(status, text):
    """只接收一条可展示的业务摘要。禁止把凭据、页面原文或堆栈当作反馈。"""
    if status not in TEXT_STATES or not isinstance(text, str):
        raise ValueError("反馈状态或文本类型无效")
    text = text.strip()
    if not 1 <= len(text) <= 500 or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in text):
        raise ValueError("反馈须为 1 至 500 个字符的单行文本")
    text.encode("utf-8")
    return text


def validate(spec):
    if spec == TEXT_SPEC or spec == {"mode": "none"}:
        return
    if not isinstance(spec, dict) or set(spec) - {"scope","progress","result","details"}:
        raise ValueError("反馈定义无效")
    if spec.get("scope") not in ("course", "video", "exam", "task", "project"):
        raise ValueError("反馈范围无效")
    for key in ("progress","result"):
        items = spec.get(key, [])
        if not isinstance(items,list) or not all(isinstance(k,str) and k in STATES for k in items):
            raise ValueError("反馈状态无效")
    fields = spec.get("details", {})
    if not (spec.get("progress") or spec.get("result")) or not isinstance(fields,dict) or len(fields)>16:
        raise ValueError("反馈字段无效")
    for key, f in fields.items():
        if (not re.fullmatch("[a-z][a-z0-9_]{0,39}",key)
                or re.search("account|password|token|cookie|phone|secret|login|identity",key)
                or not isinstance(f, dict) or set(f)-{"label","unit","type","optional","required_for"}
                or f.get("type") not in ("number","integer","boolean")
                or not isinstance(f.get("label"),str) or not 0<len(f["label"])<=32
                or not isinstance(f.get("unit",""),str) or len(f.get("unit",""))>10
                or not isinstance(f.get("required_for",[]),list)):
            raise ValueError("反馈详情定义无效")


def check(spec, status, details):
    if not spec or status not in spec.get("progress",[])+spec.get("result",[]):
        raise ValueError("组件未声明此状态")
    fields = spec.get("details",{})
    if not isinstance(details,dict) or details.keys()-fields.keys():
        raise ValueError("反馈包含未登记字段")
    for k,f in fields.items():
        if k not in details:
            if status in f.get("required_for",[]):
                raise ValueError("缺少反馈数据")
            continue
        v=details[k]
        if f["type"]=="boolean":
            if type(v) is not bool:
                raise ValueError("反馈开关无效")
        elif (type(v) not in (float,int) or not 0<=v<=1e12 or not math.isfinite(v)
              or f["type"]=="integer" and type(v) is not int):
            raise ValueError("反馈数值无效")
