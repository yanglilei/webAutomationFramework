"""Resolve CRM-only browser options without writing to the user's settings."""
import re
from pathlib import Path

from src.frame.common.exceptions import BusinessException
from src.frame.config.config_resolver import ConfigResolver, driver_fields
from src.frame.config.config_registry import REGISTRY, DRIVER_KEYS
from src.frame.config.config_validator import convert
from src.frame.dao.db_manager import db
from src.utils.sys_path_utils import SysPathUtils


def local_settings():
    with db.data_dict_dao.get_db_connection() as conn:
        return dict(conn.execute("SELECT key,value FROM tb_data_dict WHERE key IN "
                                 "('browser_type','browser_exe_position','headless_mode',"
                                 "'incognito_mode','driver_config','default_login_interval')"))


def heartbeat_policy():
    try:
        field = REGISTRY.get("default_login_interval")
        value = local_settings().get(field.key, field.default)
        return dict(template_schema=4, launch_confirmed=True, global_login_interval=convert(field, value))
    except (BusinessException, ValueError, TypeError):
        # Invalid local settings must not interrupt existing lease renewals.
        return dict(template_schema=3)


def apply_policy(snapshot, run, local):
    template = snapshot["base_template"]
    if set(template).intersection({"driver_config", "browser_type", "browser_exe_position",
                                   "hook_port", "driver_path", "is_selenium_wire"}):
        raise BusinessException("远程模板包含本机设置，请重新发布")
    allowed = ("browser_type", "browser_exe_position", "headless_mode", "incognito_mode")
    raw = driver_fields(local)
    defaults = {k: raw.get(k, REGISTRY.get(k).default) for k in allowed}
    switches = {k: template[k] for k in ("headless_mode", "incognito_mode") if k in template}
    if not snapshot.get("task_tmpl",{}).get("is_quit_browser_when_finished",True):
        switches["headless_mode"] = False
    resolved = ConfigResolver().resolve(defaults, switches)
    values = resolved.runtime()["global_config"]
    path = values.get("browser_exe_position")
    if path and not (Path(SysPathUtils.get_root_dir()) / path).is_file():
        raise BusinessException("请检查本机浏览器程序路径")
    # No-login tasks use a fresh temporary profile even with incognito disabled.
    if (run.assignment["login_method"] == "账号密码" and values["incognito_mode"] == "0"
            and not re.fullmatch("[0-9a-f]{64}", run.browser_identity or "")):
        raise BusinessException("缺少远程账号隔离标识，请重新领取任务")
    config = snapshot["global_config"]
    for field in (*DRIVER_KEYS, "driver_config"):
        config.pop(field, None)
    config.update(values)
    config["default_login_interval"] = str(run.assignment["login_interval"])
