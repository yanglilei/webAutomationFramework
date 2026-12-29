"""A1 offline template contract. Pure data only: never import uploaded components."""
import ast
import base64
import io
import zipfile
import hashlib
from ipaddress import IPv4Address
import json
import math
import re
from urllib.parse import unquote, urlsplit


POLICY_SWITCHES = {"headless_mode", "incognito_mode"}
DEVICE_KEYS = {"browser_exe_position", "driver_path", "browser_type", "hook_port", "is_selenium_wire"}
MAX_BYTES = 8 * 1024 * 1024
VERSION = re.compile(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}")
PIN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}==[a-zA-Z0-9][a-zA-Z0-9.+_-]{0,79}")
# A1 only supports reviewed numeric/boolean business parameters and local slots.
PORTABLE = {"poll_interval", "max_poll_times", "interval", "auto_commit", "is_test_mode",
            "is_support_relogin", "relogin_node_id", "is_support_hot_reload",
            "is_quit_browser_when_finished", "relogin_config", "course_limit", "mode"}
LOCAL = {"browser_exe_position", "driver_path", "workspace_url", "login_url"}
LOCAL_ARCHIVE_RULES = frozenset({"source-credentials", "source-paths", "parameter-fields", "object-keys", "disable-hot-reload"})


class LocalArchiveReviewError(ValueError):
    def __init__(self, rule, message):
        super().__init__(message)
        self.rule = rule


def local_archive_check(rules, rule, condition, message):
    if not condition and rule not in rules:
        raise LocalArchiveReviewError(rule, message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _fields(obj, fields):
    _require(isinstance(obj, dict) and set(obj) == set(fields.split()), "模板包字段不匹配")


def _text(value):
    _require(isinstance(value, str) and 0 < len(value.strip()) <= 160
             and not re.search(r"[\x00-\x1f\\/:@?#]", value), "名称或标识不适合跨设备使用")


def platform(value):
    """A display identifier or a public site address. Preserve the exact catalog identity."""
    _require(isinstance(value, str) and 0 < len(value) <= 96 and value == value.strip(),
             "请填写不超过 96 字的平台标识或网址，去掉首尾空格")
    if "://" not in value:
        _text(value)
        return value
    # Only simple web routes are portable. Never include userinfo, queries or encoded payloads.
    match = re.fullmatch(
        r"https?://(?P<host>[a-z0-9.-]+)(?::(?P<port>[0-9]{1,5}))?"
        r"(?P<path>/[a-z0-9._~/-]*)?(?:#(?P<route>/[a-z0-9._~/-]*))?", value, re.I | re.ASCII)
    _require(match and 1 <= int(match["port"] or 80) <= 65535,
             "请使用 HTTP(S) 网址和普通路径或 #/ 路由，移除账号、查询参数和特殊字符")
    host = match["host"].lower()
    labels = host.split(".")
    _require(len(labels) >= 2 and labels[-1].isalpha() and labels[-1] not in ("local", "localhost")
             and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in labels),
             "请使用有效的网站域名，不要使用本机地址")
    for path in (match["path"], match["route"]):
        if path:
            _require("//" not in path and not {"..", "."}.intersection(path.split("/"))
                     and not re.search(r"/(?:token|secret|password|api[_-]?key|authorization)/", path, re.I),
                     "请移除路径中的重定向、凭据或相对目录")
    return value


# Explicit node-specific business fields. Unknown keys still fail closed.
NODE_OPTIONS = {"mode": ("enter_course", (1, 2))}


def _parameters(params, codes, node_type=None):
    _require(isinstance(params, dict) and params.keys() <= PORTABLE | LOCAL, "存在未核准的配置字段")
    for key, value in params.items():
        if key in NODE_OPTIONS:
            kind, choices = NODE_OPTIONS[key]
            _require(node_type == kind, f"{key} 仅可用于进入课程节点")
            _require(type(value) is int and value in choices, f"{key} 请选择整数 1（仅零学时）或 2（未达标）")
        elif key in LOCAL:
            _require(value is None, "设备专属值不能入包")
        elif key == "relogin_node_id":
            _require(value is None or isinstance(value, str) and value in codes, "重登目标无效")
        elif key == "relogin_config":
            _fields(value, "max_task_relogin_times")
            count = value["max_task_relogin_times"]
            _require(type(count) is int and 0 <= count <= 2147483647, "重登次数无效")
        elif key in {"auto_commit", "is_test_mode", "is_support_relogin", "is_support_hot_reload",
                     "is_quit_browser_when_finished"}:
            _require(type(value) is bool, "开关值无效")
            _require(key != "is_support_hot_reload" or not value, "固定插件版本不能启用热加载")
        else:
            _require(type(value) is int or key == "interval" and type(value) is float
                     and math.isfinite(value), "数值参数无效")
            minimum = {"poll_interval": 1, "max_poll_times": -1}.get(key, 0)
            _require(minimum <= value <= 2147483647, f"配置 {key} 超出范围")
            if key == "interval":
                _require(round(value, 3) == value, "配置 interval 最多保留三位小数")


def validate(body):
    v3 = isinstance(body, dict) and body.get("schema") in (3, 4)
    v2 = isinstance(body, dict) and body.get("schema") == 2
    _fields(body, "schema client project template nodes plugins" + (" definitions" if v2 or v3 else ""))
    _require(type(body["schema"]) is int and body["schema"] in (1, 2, 3, 4), "不支持的模板包版本")
    definitions = body.get("definitions", {})
    _require(isinstance(definitions, dict) and isinstance(body["plugins"], dict) and
             definitions.keys() <= body["plugins"].keys(), "组件定义清单无效")
    for definition in definitions.values():
        validate_definition(definition)
    _require(isinstance(body["client"], str) and (not body["client"] or VERSION.fullmatch(body["client"])), "客户端版本无效")
    _text(body["project"])
    template = body["template"]
    _fields(template, "name domain business_type start_mode login_interval is_quit_browser_when_finished start params")
    platform(template["domain"])
    for key in ("name", "business_type"):
        _text(template[key])
    for key in ("start_mode", "is_quit_browser_when_finished", "login_interval"):
        value = template[key]
        _require(type(value) is int and (0 <= value <= 2147483647 if key == "login_interval" else value in (0, 1)),
                 "模板选项无效")
    nodes, plugins = body["nodes"], body["plugins"]
    _require(isinstance(nodes, dict) and 1 <= len(nodes) <= 1000 and isinstance(plugins, dict),
             "节点或插件清单无效")
    _require(isinstance(template["start"], str) and template["start"] in nodes, "起始节点无效")
    params = template["params"]
    if body["schema"] == 4:
        _require(isinstance(params, dict) and not DEVICE_KEYS.intersection(params), "模板不能包含设备设置")
        _require(all(type(params[key]) is bool for key in POLICY_SWITCHES.intersection(params)), "执行策略需要布尔值")
        params = {k:v for k,v in params.items() if k not in POLICY_SWITCHES}
    _parameters(params, nodes)
    used = set()
    for code, node in nodes.items():
        _text(code)
        _fields(node, "name type plugin previous next defaults binding position" + (" node_fields" if v3 else ""))
        _text(node["name"])
        _text(node["type"])
        for key in ("previous", "next"):
            target = node[key]
            _require(target is None or isinstance(target, str) and target in nodes, "流程连线无效")
        xy = node["position"]
        _require(xy is None or isinstance(xy, list) and len(xy) == 2
                 and all(type(v) in (int, float) and abs(v) <= 1_000_000 for v in xy), "布局无效")
        _require(isinstance(node["plugin"], str), "插件引用无效")
        spec = definitions.get(node["plugin"])
        if v3:
            _require(isinstance(node["node_fields"], list), "节点业务参数需要数组")
            spec = node_definition(spec, node["node_fields"], node["type"])
        if spec:
            shared = {f["key"] for f in spec["fields"]}
            check_component(spec, node["type"], node["defaults"],
                            {k:v for k,v in template["params"].items() if k in shared})
        check_component(spec, node["type"], node["defaults"], node["binding"])
        for layer in ("defaults", "binding"):
            if body["schema"] == 4:
                _require(isinstance(node[layer], dict) and not DEVICE_KEYS.intersection(node[layer]), "节点不能包含设备设置")
            business_parameters(node[layer], nodes, node["type"], spec)
        effective = {**node["defaults"], **node["binding"]}
        _require(not effective.get("is_support_relogin") or effective.get("relogin_node_id") in nodes,
                 "缺少重登目标")
        _require(isinstance(node["plugin"], str), "插件引用无效")
        used.add(node["plugin"])
    _require(used == plugins.keys(), "插件清单与流程不一致")
    for digest, plugin in plugins.items():
        _fields(plugin, "source requires")
        pins = plugin["requires"]
        _require(isinstance(pins, list) and all(isinstance(p, str) and PIN.fullmatch(p) for p in pins)
                 and pins == sorted(set(pins)), "依赖必须锁定版本并去重")
        _require(isinstance(plugin["source"], str), "插件格式无效")
        data = base64.b64decode(plugin["source"], validate=True)
        _require(data and sha(data) == digest, "插件摘要不匹配")



# A page URL may contain /home/ or /users/. Only disambiguate POSIX
# paths here. Credential and Windows path checks always scan the full text.
_WEB_OR_LOCAL = re.compile(
    r"\bhttps?://[a-z0-9.-]+(?::[0-9]+)?(?:[/#][a-z0-9._~%/#-]*)?"
    r"|(?P<local>/(?:home|Users|root)/)", re.I | re.ASCII)
_WINDOWS = re.compile(r"\b[a-z]:[\\/]|\\\\[^\\\s]+\\", re.I)
_CREDENTIAL = re.compile(
    r"(?:-----BEGIN [A-Z ]*PRIVATE KEY|(?:password|passwd|api[_-]?key|token|secret|cookie|authorization)"
    r"""['"]?\s*[:=]\s*[rubf]*['"][^'"\s]+)""", re.I)


def review_source(raw, *, local_rules=()):
    """Return only static diagnostics, never the source or matched value."""
    _require(len(raw) <= 2 * 1024 * 1024, "组件文件不能超过 2 MiB")
    _require(b"\0" not in raw, "组件含空字节，请选择 UTF-8 编码的 Python 源文件")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("组件编码无效，请另存为 UTF-8 后重试") from None
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    credential = None if "source-credentials" in local_rules else _CREDENTIAL.search(text)
    windows = None if "source-paths" in local_rules else _WINDOWS.search(text)
    local = None if "source-paths" in local_rules else next((m for m in _WEB_OR_LOCAL.finditer(text) if m.lastgroup), None)
    match = min((m for m in (credential, windows, local) if m), key=lambda m: m.start(), default=None)
    if match:
        line = text.count("\n", 0, match.start()) + 1
        reason = "凭据" if match is credential else "本机路径"
        rule = "source-credentials" if match is credential else "source-paths"
        raise LocalArchiveReviewError(rule, f"组件第 {line} 行疑似包含{reason}，请清理后重新提交")


def review_registration(raw, *, local_rules=()):
    review_source(raw, local_rules=local_rules)
    text = raw.decode("utf-8-sig")
    _require(text.strip(), "组件文件为空")
    try:
        ast.parse(text)
    except SyntaxError as exc:
        raise ValueError(f"组件第 {exc.lineno or 1} 行存在 Python 语法错误，请核对源码") from None
    except (ValueError, RecursionError):
        raise ValueError("组件源码无法解析，请检查文件格式或表达式嵌套") from None


def review_sources(body):
    """Conservative preflight for human review. Never import or execute source."""
    for plugin in body["plugins"].values():
        review_source(base64.b64decode(plugin["source"], validate=True))
    _require(sum(len(canonical(p["requires"])) for p in body["plugins"].values()) <= 256 * 1024,
             "依赖清单过大")


def pack(body):
    validate(body)
    data = canonical({"body": body, "digest": sha(canonical(body))})
    _require(len(data) <= MAX_BYTES, "模板包过大")
    return data


def _unique(pairs):
    fields = dict(pairs)
    _require(len(fields) == len(pairs), "模板包包含重复字段")
    return fields


def unpack(data):
    _require(isinstance(data, bytes) and len(data) <= MAX_BYTES, "模板包大小或格式无效")
    try:
        envelope = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
        _fields(envelope, "body digest")
        body = envelope["body"]
        _require(sha(canonical(body)) == envelope["digest"], "模板包摘要不匹配")
        validate(body)
        return body
    except RecursionError as exc:
        raise ValueError("模板包嵌套过深") from exc


# Definitions belong to an immutable component revision, never to a global registry.
BUILTINS = {"poll_interval": "integer", "max_poll_times": "integer", "interval": "decimal",
            "auto_commit": "switch", "is_test_mode": "switch", "mode": "integer", "course_limit": "integer",
            "login_url": "text"}
RESERVED = PORTABLE | LOCAL | {"driver_config", "login_interval", "default_login_interval", "browser_type",
    "headless_mode", "incognito_mode", "is_selenium_wire", "hook_port", "node_id", "node_params",
    "component_path", "constructor", "prototype", "user_info_file", "latest_data_file", "activate_status",
    "user_info_file_dir", "latest_data_file_dir_name", "record_info", "start_node_id", "task_tmpl_id"}
PRIVATE_KEY = re.compile(r"password|passwd|secret|token|credential|cookie|authorization|(?:api|access|private)[_-]?key|"
                         r"account|username|(?:^|_)pwd|密码|口令|账号|密钥|凭据|验证码|手机号|(?:^|_)(?:path|url|dir)$", re.I)
PRIVATE_VALUE = re.compile(r"://|[a-z]:[\\/]|\\\\|(?:^|\s)/(?:[^ /]+/)|-----BEGIN |bearer\s+|"
                           r"(?:password|passwd|secret|token|cookie|(?:api|access)[_-]?key)\s*[:=]", re.I)
TYPES = {"text": (str,), "integer": (int,), "decimal": (int, float), "switch": (bool,),
         "choice": (str,), "array": (list,), "object": (dict,)}
KINDS = ("login", "enter_course", "monitor", "score", "choose_course", "exam", "upload", "download", "collect", "task")


def _safe(value, depth=0, *, allow_urls=False, local_rules=()):
    _require(depth <= 6, "参数嵌套过深")
    if isinstance(value, dict):
        for key, item in value.items():
            _require(isinstance(key, str) and len(key) <= 80 and "\0" not in key, "自定义对象键名无效")
            local_archive_check(local_rules, "object-keys", re.fullmatch(r"[\w.-]{1,80}", key),
                                "自定义对象键名含有不支持的字符")
            _require(not PRIVATE_KEY.search(key) and key.lower() not in RESERVED and not key.startswith("__"),
                     "自定义字段与保留字段冲突或涉及敏感信息")
            _safe(item, depth+1, allow_urls=allow_urls, local_rules=local_rules)
    elif isinstance(value, list):
        for item in value:
            _safe(item, depth+1, allow_urls=allow_urls, local_rules=local_rules)
    elif isinstance(value, str):
        if allow_urls and value.lower().startswith(("http://", "https://")):
            _website_url(value)
        else:
            _require(len(value) <= 2048 and not PRIVATE_VALUE.search(value) and "\0" not in value,
                     "请移除本机路径、凭据或过长文本")
    elif type(value) in (int, float):
        _require(abs(value) <= 2**53-1 and math.isfinite(value), "数值超出安全范围")


def _website_url(value):
    """Validate HTTP(S) syntax without inspecting what the query values mean."""
    message = "请填写有效的 HTTP(S) 网址"
    _require(not any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c in '\\<>"{}|^\x60' for c in value)
             and not re.search(r"%(?![0-9a-fA-F]{2})", value), message)
    try:
        parsed = urlsplit(value)
        _require(parsed.scheme in ("http", "https") and parsed.hostname and parsed.netloc.count("@") <= 1, message)
        authority = parsed.netloc.rsplit("@", 1)[-1]
        # Accessing port also rejects nonnumeric or out-of-range ports.
        _require(not authority.endswith(":") and (parsed.port is None or parsed.port >= 0), message)
        if authority.startswith("["):
            # urlsplit validates the bracketed IP literal itself. Check for trailing junk.
            _require(re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", authority), message)
        else:
            host = unquote(parsed.hostname, errors="strict").encode("idna").decode("ascii").removesuffix(".")
            _require(len(host) <= 253 and all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label, re.I | re.ASCII)
                for label in host.split(".")
            ), message)
            if re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", host):
                IPv4Address(host)
    except ValueError:
        raise ValueError(message) from None


def _check_value(f, value, *, local_rules=()):
    key, kind = f["key"], f["kind"]
    _require(type(value) in TYPES[kind], f"{key} 参数类型不正确")
    if kind == "text" and key == "login_url" and value.strip():
        _website_url(value)
    elif kind == "text" and "parameter-fields" in local_rules and re.search(r"(?:^|_)(?:dir|path)$", key, re.I):
        _require(len(value) <= 2048 and "\0" not in value, "本机路径参数格式不正确")
    else:
        _safe(value, allow_urls=True, local_rules=local_rules)
    if kind in ("integer", "decimal"):
        _require(abs(value) <= 2147483647, f"{key} 超出客户端数值范围")
        _require(kind != "decimal" or round(value, 3) == value, f"{key} 最多保留三位小数")
    if kind == "choice":
        _require(value in f["options"], f"{key} 不在可选范围")
    if f.get("required") and isinstance(value, str):
        _require(value.strip(), f"{key} 为必填项")
    for name, bound in (("minimum", -1), ("maximum", 1)):
        if f.get(name) is not None:
            _require(value * bound <= f[name] * bound, f"{key} 超出允许范围")


def validate_definition(spec, *, local=False):
    rules = spec.get("local_rules") if isinstance(spec, dict) else None
    if isinstance(spec, dict) and "local_rules" in spec:
        _require(local, "仅本机使用的组件版本不能交换或发布")
        _fields(spec, "code version kind description change fields local_rules" + (" feedback" if "feedback" in spec else ""))
        _require(isinstance(rules, list) and bool(rules) and all(isinstance(rule, str) for rule in rules)
                 and set(rules) <= LOCAL_ARCHIVE_RULES and len(rules) == len(set(rules)), "本机存档校验配置无效")
    else:
        _fields(spec, "code version kind description change fields" + (" feedback" if isinstance(spec, dict) and "feedback" in spec else ""))
        rules = ()
    _require(isinstance(spec["code"], str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", spec["code"]),
             "组件编号须以字母开头，限 64 位字母、数字、点、横线和下划线")
    _require(isinstance(spec["version"], str) and VERSION.fullmatch(spec["version"]), "组件版本示例 1.0.0")
    _require(spec["kind"] in KINDS, "请选择组件类型")
    for name in ("description", "change"):
        _require(isinstance(spec[name], str), "组件说明格式不正确")
        _safe(spec[name])
    if "feedback" in spec:
        from .feedback_contract import validate as validate_feedback
        validate_feedback(spec["feedback"])
    fields = spec["fields"]
    _require(isinstance(fields, list) and len(fields) <= 80 and len(canonical(spec)) <= 65536, "组件定义过大")
    seen = set()
    for f in fields:
        _require(isinstance(f, dict) and {"key","label","kind"} <= f.keys() and
                 f.keys() <= {"key","label","kind","default","required","minimum","maximum","unit","description",
                              "options","template","batch"}, "参数定义字段不正确")
        key, kind = f["key"], f["kind"]
        _require(isinstance(key, str) and re.fullmatch("[a-zA-Z][a-zA-Z0-9_]{0,63}", key)
                 and key not in seen, "参数编号重复或格式不正确")
        seen.add(key)
        if key not in BUILTINS:
            default = f.get("default")
            field_key = key
            if (kind == "text" and key.lower().endswith("_url") and key.lower() not in RESERVED
                    and isinstance(default, str) and default.lower().startswith(("http://", "https://"))):
                field_key = key[:-4]
            _require(field_key and field_key.lower() not in RESERVED and not field_key.startswith("__"),
                     "自定义字段与保留字段冲突或涉及敏感信息")
            local_archive_check(rules, "parameter-fields", not PRIVATE_KEY.search(field_key),
                                "自定义字段名命中本机或敏感字段限制")
        _require(isinstance(kind, str) and kind in TYPES and BUILTINS.get(key, kind) == kind, "参数类型无效或与内置类型冲突")
        _require(key != "mode" or spec["kind"] == "enter_course", "mode 仅可用于进入课程")
        if key == "login_url":
            _require(spec["kind"] == "login", "默认登录地址仅可用于登录组件")
        _text(f["label"])
        for name in ("unit", "description"):
            _require(isinstance(f.get(name, ""), str), "说明或单位格式不正确")
            _safe(f.get(name, ""))
        _require(type(f.get("template", True)) is bool and type(f.get("required", False)) is bool
                 and (f.get("batch") is None or type(f["batch"]) is bool), "参数覆盖选项无效")
        for name in ("minimum", "maximum"):
            if f.get(name) is not None:
                _require(kind in ("integer", "decimal") and type(f[name]) in TYPES[kind], "参数范围类型错误")
                _safe(f[name])
                _require(abs(f[name]) <= 2147483647 and round(f[name],3) == f[name], "参数边界超出客户端范围或精度")
        if f.get("minimum") is not None and f.get("maximum") is not None:
            _require(f["maximum"] >= f["minimum"], "参数范围上下限颠倒")
        opts = f.get("options", [])
        _require(isinstance(opts, list) and all(isinstance(v, str) and v.strip() for v in opts)
                 and len(opts) == len(set(opts)) and bool(opts) == (kind == "choice"), "请核对枚举选项")
        _safe(opts, allow_urls=True)
        if "default" in f:
            _check_value(f, f["default"], local_rules=rules)
            if key in BUILTINS and key not in LOCAL:
                _parameters({key:f["default"]}, (), spec["kind"])
    return spec


def component_defaults(spec):
    return {f["key"]: f["default"] for f in (spec or {}).get("fields", [])
            if "default" in f and (f["key"] != "login_url" or f["default"].strip())}


def set_schema(body, definitions, *, policy=False):
    if policy or POLICY_SWITCHES.intersection(body["template"]["params"]):
        for node in body["nodes"].values():
            node.setdefault("node_fields", [])
        body.update(schema=4, definitions=definitions)
    elif any(n.get("node_fields") for n in body["nodes"].values()):
        for n in body["nodes"].values():
            n.setdefault("node_fields", [])
        body.update(schema=3, definitions=definitions)
    elif definitions:
        body.update(schema=2, definitions=definitions)


def read_node_fields(value):
    if isinstance(value, str):
        value = json.loads(value, object_pairs_hook=_unique)
    _require(isinstance(value, list), "节点业务参数需要数组")
    return value


def check_options(values, kind):
    _require(isinstance(values, dict), "参数格式不正确")
    _parameters({k:values[k] for k in values.keys() & NODE_OPTIONS.keys()}, (), kind)


def node_definition(spec, node_fields, kind):
    """Validate local fields independently, leaving shared component identity unchanged."""
    fields = validate_node_fields(node_fields, kind, spec)
    if not fields:
        return spec
    base = spec or dict(code="node-local", version="1.0.0", kind=kind, description="", change="", fields=[])
    return {**base, "fields": [*base["fields"], *fields]}


def validate_node_fields(fields, kind, spec=None):
    if fields is None:
        return []
    fields = read_node_fields(fields)
    if not fields:
        return []
    _require(len(fields) <= 80 and isinstance(kind, str), "节点业务参数定义无效")
    existing = {f["key"] for f in (spec or {}).get("fields", [])}
    for f in fields:
        _require(isinstance(f, dict) and isinstance(f.get("key"), str) and f["key"] not in existing,
                 "节点业务参数编号重复或已由组件定义")
        _require(f["key"] not in ("login_url", "poll_interval", "max_poll_times"), "框架参数不能作为业务参数")
    synthetic = dict(code="node-local", version="1.0.0", kind=kind, description="", change="", fields=fields)
    return validate_definition(synthetic)["fields"]


def package_node_defaults(spec, values):
    """The component definition already carries the default site. Export only local overrides as slots."""
    result = dict(values)
    login_url = component_defaults(spec).get("login_url")
    if login_url is not None and result.get("login_url") == login_url:
        result.pop("login_url")
    return result


def check_component(spec, kind, defaults, binding=None, batch=None, *, required=True):
    if not spec:
        return
    _require(spec["kind"] == kind, "节点与组件类型不一致")
    fields = {f["key"]: f for f in spec["fields"]}
    rules = spec.get("local_rules", ())
    for layer, values in (("node", defaults), ("template", binding), ("batch", batch)):
        if values is None:
            continue
        _require(isinstance(values, dict), "参数格式不正确")
        _require(values.keys() <= PORTABLE | LOCAL | fields.keys(), "存在组件未定义的参数")
        local_archive_check(rules, "disable-hot-reload", not values.get("is_support_hot_reload"),
                            "存档版本不能启用文件热加载")
        for key in values.keys() & fields.keys():
            f = fields[key]
            allowed = f.get("template", True)
            if layer == "batch" and f.get("batch") is not None:
                allowed = f["batch"]
            _require(layer == "node" or allowed, f"{key} 不允许" + ("批次" if layer == "batch" else "模板") + "覆盖")
            if key == "login_url":
                _require(values[key] is None or isinstance(values[key], str), "登录地址需要文本")
                continue
            _check_value(f, values[key], local_rules=rules)
            if key in BUILTINS:
                _parameters({key: values[key]}, (), kind)
    if required:
        for key, f in fields.items():
            _require(key == "login_url" or not f.get("required") or key in defaults or "default" in f, f"请填写节点必填参数 {key}")


def business_parameters(values, codes, kind, spec):
    _require(isinstance(values, dict), "组件参数格式无效")
    custom = {f["key"] for f in (spec or {}).get("fields", [])} - BUILTINS.keys()
    _parameters({k:v for k,v in values.items() if k not in custom}, codes, kind)


def identity(digest, pins, spec):
    return sha(canonical([digest, pins, spec] if spec else [digest, pins]))


def validate_pins(pins):
    _require(len({re.sub(r"[-_.]+", "-", pin.split("==")[0]).lower() for pin in pins}) == len(pins),
             "同一项依赖只允许锁定一个版本")


def validate_component_registration(name, raw, pins, spec, *, local=False):
    _text(name)
    rules = ()
    if spec is not None:
        validate_definition(spec, local=local)
        rules = spec.get("local_rules", ())
    review_registration(raw, local_rules=rules)
    _require(0 < len(raw) and pins == sorted(set(pins)) and len(pins) <= 256 and all(PIN.fullmatch(p) for p in pins),
             "请检查组件文件和依赖版本")
    validate_pins(pins)


def component_zip(name, raw, pins, spec):
    validate_component_registration(name, raw, pins, spec)
    meta = dict(name=name, schema=1, definition=None, identity=identity(sha(raw), pins, spec))
    if spec:
        meta["definition"] = {k:v for k,v in spec.items() if k != "fields"}
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        _require(len(canonical(meta)) <= 65536, "组件说明过长")
        archive.writestr("component.json", canonical(meta))
        archive.writestr("component.py", raw)
        archive.writestr("parameters.json", canonical(spec["fields"] if spec else []))
        archive.writestr("requirements.txt", "\n".join(pins))
    return stream.getvalue()


def read_component(data):
    _require(len(data) <= 3*1024**2, "组件包超过 3 MiB")
    limits = {"component.json":65536, "parameters.json":65536, "component.py":2097152, "requirements.txt":65536}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            _require(len(entries) == 4 and set(archive.namelist()) == limits.keys(), "组件包清单不正确")
            for entry in entries:
                _require(entry.file_size <= limits[entry.filename] and entry.orig_filename == entry.filename
                         and entry.compress_type in (0, 8) and not entry.flag_bits & 1, "组件包条目大小或格式无效")
            meta = json.loads(archive.read("component.json").decode(), object_pairs_hook=_unique)
            fields = json.loads(archive.read("parameters.json").decode(), object_pairs_hook=_unique)
            pins = archive.read("requirements.txt").decode("ascii").splitlines()
            raw = archive.read("component.py")
        _fields(meta, "name schema definition identity")
        spec = meta["definition"]
        if spec is not None:
            _fields(spec, "code version kind description change" + (" feedback" if isinstance(spec, dict) and "feedback" in spec else ""))
            spec["fields"] = fields
        _require(type(meta["schema"]) is int and meta["schema"] == 1 and (spec or fields == []) and meta["identity"] == identity(sha(raw), pins, spec),
                 "组件包校验失败")
        component_zip(meta["name"], raw, pins, spec)
        return dict(name=meta["name"], requires=pins, source=raw.decode(), definition=spec)
    except Exception:
        raise ValueError("组件包无效，请核对文件、参数、依赖及内容摘要") from None


def definition_diff(old, new):
    before, after = ({f["key"]: f for f in (spec or {}).get("fields", [])} for spec in (old, new))
    changes = []
    for key in sorted(before.keys() | after.keys()):
        if key not in before:
            changes.append("新增 " + key)
        elif key not in after:
            changes.append("移除 " + key)
        else:
            labels = {"kind":"类型", "default":"默认值", "template":"模板覆盖", "batch":"批次覆盖",
                      "options":"选项", "required":"必填", "minimum":"下限", "maximum":"上限",
                      "unit":"单位", "description":"说明", "label":"名称"}
            for field, label in labels.items():
                a, b = before[key].get(field), after[key].get(field)
                if canonical(a) != canonical(b):
                    changes.append(f"{key} {label} {a} → {b}")
    return changes
