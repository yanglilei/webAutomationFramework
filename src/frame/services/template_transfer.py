"""A1 fixture round trips and validated A4 exports. No online installer."""
import base64
import json
import re
from importlib import metadata
from pathlib import Path
from urllib.parse import urlsplit

from src.frame.common.exceptions import BusinessException
from src.frame.config.config_registry import REGISTRY
from src.frame.config.config_validator import convert
from src.frame.dao.task_node_mapping_dao import node_ref, validate_links
from src.frame.services import snapshot_service, template_package as wire
from src.frame.services.remote_execution import fingerprint


def _file(root, relative):
    components = Path(root).resolve() / "components"
    path = (Path(root) / relative).resolve()
    if not path.is_relative_to(components) or path.suffix.lower() != ".py":
        raise ValueError("测试插件必须在受控组件目录中")
    return path


def _requirements(path):
    req = path.with_name("requirements.txt")
    if not req.exists():
        return []
    if req.resolve() != req or req.stat().st_size > 256 * 1024:
        raise ValueError("不支持重定向的依赖文件")
    lines = req.read_text(encoding="utf-8-sig").splitlines()
    return sorted({s.strip() for s in lines if s.strip() and not s.lstrip().startswith("#")})


def _portable(parameters, codes):
    output = {}
    for key, value in parameters.items():
        if key in wire.LOCAL:
            output[key] = None
        elif key == "relogin_node_id":
            ref = node_ref(value)
            if ref is not None and ref not in codes:
                raise ValueError("重登目标不在流程中")
            output[key] = codes.get(ref)
        elif key in wire.PORTABLE | wire.POLICY_SWITCHES:
            field = REGISTRY.get(key)
            output[key] = convert(field, value) if field else value
        else:
            raise ValueError("存在未核准的自定义配置，请先分类")
    return output


class SubmissionIssues(ValueError):
    """Only safe labels and remediation text, never config values, paths or source."""
    def __init__(self, issues):
        self.issues = list(dict.fromkeys(issues))
        super().__init__("\n".join(self.issues))


def _checked_params(params, codes, location, issues, kind=None, spec=None):
    result = {}
    for key, value in params.items():
        if kind is None and key in wire.DEVICE_KEYS:
            continue
        if kind is None and key in wire.POLICY_SWITCHES:
            result[key] = convert(REGISTRY.get(key), value)
            continue
        safe = (re.fullmatch(r"[\w.-]{1,64}", key) and not re.search(
            r"pass|secret|token|cookie|account|user|key|pwd|authorization|密码|账号|密钥", key, re.I))
        label = location + " · " + (key if safe else "未登记字段")
        if key not in wire.PORTABLE | wire.LOCAL and spec and any(f["key"] == key for f in spec["fields"]):
            result[key] = value
            continue
        if key not in wire.LOCAL | wire.PORTABLE:
            issues.append(label + " 未登记为可移植参数，请先核对插件参数定义")
            continue
        try:
            converted = _portable({key: value}, codes)
        except (ValueError, BusinessException, TypeError, OverflowError):
            issues.append(label + (" 请重新选择流程内的重登节点" if key == "relogin_node_id"
                                   else " 格式或范围有误，请在参数设置中修正"))
            continue
        try:
            wire._parameters(converted, codes, kind)
        except ValueError as exc:
            issues.append(f"{label} · {exc}")
        else:
            result.update(converted)
    return result


def export_fixture(dao, root, template_id, client_version, approved):
    """approved maps known source SHA-256 values to controlled target paths."""
    if approved is None:
        raise ValueError("测试插件需要许可清单")
    return _export(dao, root, template_id, client_version, approved)


def export_review(dao, root, template_id, client_version):
    return _export(dao, root, template_id, client_version, None)


def _export(dao, root, template_id, client_version, approved):
    with dao.get_db_connection() as conn:
        conn.execute("BEGIN")
        snapshot = snapshot_service.capture(conn, template_id)
        row = snapshot["task_tmpl"]
        links = validate_links(conn, template_id)
        codes = {n["node_id"]: n["code"] for n in links}
        layout = conn.execute("SELECT positions FROM tb_workflow_layout WHERE task_tmpl_id=?",
                              (template_id,)).fetchone()
        positions = json.loads(layout[0]) if layout else {}
        template = {k: row[k] for k in ("name", "domain", "business_type", "start_mode")}
        issues = []
        if len(row["name"]) > 150:
            issues.append("模板名称不能超过 150 字，请缩短名称后重试")
        try:
            wire.platform(template["domain"])
        except ValueError as exc:
            issues.append(f"模板基本信息 · 域名 · {exc}")
        for label, value in (("项目名称", row["project_name"]), ("模板名称", row["name"]),
                             ("任务类型", row["business_type"])):
            try:
                wire._text(value)
            except ValueError:
                issues.append(f"{label} 不能为空或含特殊分隔符，请修改基本信息")
        template.update(snapshot["base_template_fields"], start=codes[row["start_node_id"]],
                        params=_checked_params(snapshot["base_template"], codes, "模板默认参数", issues))
        nodes, plugins, definitions = {}, {}, {}
        source_bytes = 0
        for n in links:
            label = f"节点 #{n['node_id']}"
            try:
                wire._text(n["name"])
                label += " " + n["name"]
                wire._text(n["code"])
                wire._text(n["type"])
            except ValueError:
                issues.append(label + " 请检查节点名称、编码和类型中的特殊分隔符")
            if n["status"] != 1:
                issues.append(label + " 已停用，请启用或移除该节点")
            spec = json.loads(n.get("component_definition") or "null")
            node_fields = wire.read_node_fields(n.get("node_fields"))
            spec_for_node = wire.node_definition(spec, node_fields, n["type"])
            if spec and spec.get("local_rules"):
                issues.append(label + " 使用仅本机可用的组件版本，不能导出或提交审核")
                continue
            native = wire.package_node_defaults(spec_for_node, n["native_node_params"])
            defaults = _checked_params(native, codes, label+" · 节点默认", issues, n["type"], spec_for_node)
            binding = _checked_params(n["bind_node_params"], codes, label+" · 流程覆盖", issues, n["type"], spec_for_node)
            effective = {**defaults, **binding}
            if effective.get("is_support_relogin") and effective.get("relogin_node_id") not in codes.values():
                issues.append(label + " 请指定流程内的重登目标")
            try:
                path = _file(root, n["component_path"])
                if path.stat().st_size > wire.MAX_BYTES:
                    issues.append(label + " 插件文件过大，请精简源码")
                    continue
                source = path.read_bytes()
                pins = _requirements(path)
            except (OSError, ValueError, RuntimeError):
                issues.append(label + " 请检查组件目录内的 Python 文件和 UTF-8 依赖清单是否可读")
                continue
            if not all(wire.PIN.fullmatch(pin) for pin in pins):
                issues.append(label + " 请在 requirements.txt 使用 包名==版本 锁定依赖")
            digest = wire.sha(source)
            if digest in plugins and definitions.get(digest) != spec:
                issues.append(label+" 同一源码关联了不同版本，请统一版本")
            if spec:
                definitions[digest] = spec
            if approved is not None and digest not in approved:
                raise ValueError("未核准的测试插件")
            plugin = dict(source=base64.b64encode(source).decode("ascii"), requires=pins)
            if digest not in plugins:
                source_bytes += len(source)
                if source_bytes > wire.MAX_BYTES:
                    raise SubmissionIssues(issues + ["模板插件总量过大，请精简后再试"])
                if approved is None:
                    try:
                        wire.review_sources({"plugins": {digest: plugin}})
                    except UnicodeDecodeError:
                        issues.append(label + " 请将插件源码保存为 UTF-8")
                    except ValueError as exc:
                        issues.append(f"{label} · {exc}")
            if plugins.setdefault(digest, plugin) != plugin:
                issues.append(label + " 同一插件的依赖声明不一致，请统一版本")
            nodes[n["code"]] = dict(
                name=n["name"], type=n["type"], plugin=digest,
                previous=codes.get(node_ref(n["pre_node_id"])), next=codes.get(node_ref(n["next_node_id"])),
                defaults=defaults, binding=binding,
                position=positions.get(str(n["node_id"])))
            if node_fields:
                nodes[n["code"]]["node_fields"] = node_fields
        if issues:
            raise SubmissionIssues(issues)
        body = dict(schema=1, client=client_version, project=row["project_name"],
                    template=template, nodes=nodes, plugins=plugins)
        try:
            wire.set_schema(body, definitions, policy=snapshot.get("execution_policy", False))
            raw = wire.pack(body)
            if approved is not None:
                return raw
            wire.review_sources(body)
        except ValueError as exc:
            raise SubmissionIssues(["模板打包 · " + str(exc)]) from None
        hashes = {}
        runtime = fingerprint(snapshot, root, component_hashes=hashes)
        if any(hashes[n["node_id"]] != nodes[n["code"]]["plugin"] for n in links):
            raise SubmissionIssues(["插件正在变化，请稍后重新提交"])
        return raw, runtime


def _resolve(params, ids, local, scope):
    result = dict(params)
    for key in result.keys() & wire.LOCAL:
        value = local.get((scope, key))
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"目标设备缺少本地配置 {scope}.{key}")
        value = value.strip()
        if key in {"browser_exe_position", "driver_path"}:
            file = Path(value)
            if not file.is_absolute() or not file.is_file():
                raise ValueError(f"本地配置 {scope}.{key} 须指向现有文件")
        else:
            try:
                url = urlsplit(value)
                valid = (url.scheme in ("http", "https") and url.hostname and url.username is None
                         and url.port != 0 and "\\" not in value and not any(c.isspace() for c in value))
            except ValueError:
                valid = False
            if not valid:
                raise ValueError(f"本地配置 {scope}.{key} 需要不含账号的 HTTP 或 HTTPS 地址")
        result[key] = value
    if result.get("relogin_node_id") is not None:
        result["relogin_node_id"] = ids[result["relogin_node_id"]]
    return json.dumps(result, ensure_ascii=False)


def _preflight(body, root, version, approved):
    if body["client"] and version != body["client"]:
        raise ValueError("目标客户端版本不匹配")
    paths = {}
    for digest, plugin in body["plugins"].items():
        if digest not in approved:
            raise ValueError("未核准的测试插件")
        path = _file(root, approved[digest])
        if path.exists() or path in paths.values() or path.with_name("requirements.txt").exists():
            raise ValueError("目标组件或依赖文件已存在，禁止覆盖")
        paths[digest] = path
        for pin in plugin["requires"]:
            name, expected = pin.split("==")
            try:
                installed = metadata.version(name)
            except metadata.PackageNotFoundError:
                installed = None
            if installed != expected:
                raise ValueError(f"目标设备缺少依赖或版本不符 {pin}")
    return paths


def _insert(conn, body, root, paths, local, prefix=""):
    t = body["template"]
    if conn.execute("SELECT 1 FROM tb_task_tmpl WHERE name=?", (t["name"],)).fetchone():
        raise ValueError("目标模板已存在，禁止覆盖")
    project = conn.execute("INSERT INTO tb_project(name) VALUES (?)", (body["project"],)).lastrowid
    ids = {}
    for code, n in body["nodes"].items():
        path = paths[n["plugin"]].relative_to(root).as_posix()
        ids[code] = conn.execute("INSERT INTO tb_node(code,name,type,component_path) VALUES (?,?,?,?)",
                                 (prefix+code, n["name"], n["type"], path)).lastrowid
    template_id = conn.execute("""INSERT INTO tb_task_tmpl
        (project_id,name,business_type,domain,start_mode,login_interval,is_quit_browser_when_finished,start_node_id)
        VALUES (?,?,?,?,?,?,?,?)""", (project, t["name"], t["business_type"], t["domain"], t["start_mode"],
                                     t["login_interval"], t["is_quit_browser_when_finished"], ids[t["start"]])).lastrowid
    if body["schema"] == 4:
        # Retain v4 even when both browser switches inherit. Never put a marker in user parameters.
        conn.execute("INSERT OR REPLACE INTO tb_user_preference(key,value) VALUES (?,?)",
                     (f"execution-policy:{template_id}", "4"))
    conn.execute("INSERT INTO tb_task_tmpl_config(task_tmpl_id,task_tmpl_global_config_json) VALUES (?,?)",
                 (template_id, _resolve(t["params"], ids, local, "template")))
    positions = {}
    for code, n in body["nodes"].items():
        spec = body.get("definitions", {}).get(n["plugin"])
        conn.execute("UPDATE tb_node SET node_params=?,node_fields=?,received_definition=? WHERE id=?",
                     (_resolve(n["defaults"], ids, local, code + ".defaults"),
                      json.dumps(n.get("node_fields", [])), json.dumps(spec) if spec else None, ids[code]))
        conn.execute("""INSERT INTO tb_task_tmpl_node_mapping
            (task_tmpl_id,node_id,pre_node_id,next_node_id,node_params) VALUES (?,?,?,?,?)""",
                     (template_id, ids[code], ids.get(n["previous"]), ids.get(n["next"]),
                      _resolve(n["binding"], ids, local, code + ".binding")))
        if n["position"] is not None:
            positions[ids[code]] = n["position"]
    if positions:
        conn.execute("INSERT INTO tb_workflow_layout(task_tmpl_id,positions) VALUES (?,?)",
                     (template_id, json.dumps(positions)))
    return template_id


def install_fixture(dao, root, data, client_version, approved, local):
    """No dynamic import, pip, replacement or network. Only install pinned offline fixtures."""
    root = Path(root).resolve()
    body = wire.unpack(data)
    paths = _preflight(body, root, client_version, approved)
    files = {}
    for digest, path in paths.items():
        plugin = body["plugins"][digest]
        files[path] = base64.b64decode(plugin["source"], validate=True)
        req = path.with_name("requirements.txt")
        pins = "\n".join(plugin["requires"]).encode("ascii")
        if files.setdefault(req, pins) != pins:
            raise ValueError("目标插件目录的依赖不一致")
    created = []
    try:
        with dao.get_db_connection(write=True) as conn:
            template_id = _insert(conn, body, root, paths, local)
            snapshot = snapshot_service.capture(conn, template_id)
            for path, content in files.items():
                if content:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as stream:
                        created.append(path)
                        stream.write(content)
            hashes = {}
            runtime = fingerprint(snapshot, root, component_hashes=hashes)
            if any(hashes[n["node_id"]] != body["nodes"][n["code"]]["plugin"]
                   for n in snapshot["task_nodes"]):
                raise ValueError("安装后组件校验失败")
        return template_id, runtime
    except BaseException:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        raise
