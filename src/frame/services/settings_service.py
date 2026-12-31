"""全局设置编辑事务及界面偏好。参数数据仍存于原数据字典。"""
from src.frame.common.exceptions import BusinessException
from src.frame.config.config_registry import REGISTRY, DRIVER_KEYS, is_system_key
from src.frame.config.config_definition import GLOBAL
from src.frame.config.config_resolver import driver_fields
from src.frame.config.config_validator import convert
from src.frame.services.global_config_service import GlobalConfigService


class SettingsService(GlobalConfigService):
    def load(self):
        with self.dao.get_db_connection() as conn:
            conn.execute("BEGIN")
            rows = {r["key"]:dict(r) for r in conn.execute("SELECT * FROM tb_data_dict")
                    if not is_system_key(r["key"])}
            prefs = dict(conn.execute("SELECT key,value FROM tb_user_preference"))
            groups = {key: prefs.get("config_group:"+key,"高级参数") for key in rows}
            favorites = {key[len("config_favorite:"):] for key,value in prefs.items()
                         if key.startswith("config_favorite:") and value=="1"}
            return rows,groups,favorites

    def favorite(self, key, enabled):
        if not key or is_system_key(key):
            raise BusinessException("不能收藏系统状态")
        with self.dao.get_db_connection(write=True) as conn:
            self._pref(conn,"config_favorite:"+key,"1" if enabled else "0")

    @staticmethod
    def _pref(conn,key,value):
        conn.execute("""INSERT INTO tb_user_preference(key,value) VALUES(?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""",(key,value))

    def progress_interval(self):
        from .local_feedback import load_interval
        with self.dao.get_db_connection() as conn:
            return load_interval(conn)

    def feedback_timeout_minutes(self):
        from .local_feedback import load_timeout_minutes
        with self.dao.get_db_connection() as conn:
            return load_timeout_minutes(conn)

    def window_preferences(self):
        with self.dao.get_db_connection() as conn:
            rows = dict(conn.execute("SELECT key,value FROM tb_user_preference WHERE key IN (?,?)",
                                     ("window/startup", "window/minimize_to_tray")))
        return {
            "startup": rows.get("window/startup", "0") == "1",
            "minimize_to_tray": rows.get("window/minimize_to_tray", "1") == "1",
        }

    def save_editor(self, expected_rows, expected_groups, known, custom, progress=None,
                    feedback_timeout=None, window=None):
        prepared = {}
        for key,value in known.items():
            field=self.registry.get(key)
            if not field or GLOBAL not in field.scopes:
                raise BusinessException(f"参数 {key} 不支持全局设置")
            prepared[key]=self._prepare({"key":key,"value":value,"name":field.label})
        for key,value in custom.items():
            definition=REGISTRY.get(key)
            if (is_system_key(key) or self.dao._key(key)!=key
                    or (definition and (GLOBAL in definition.scopes or value is not None))):
                raise BusinessException(f"参数 {key} 需要通过对应的已知参数表单管理")
            if value is not None and (not value["name"].strip() or not isinstance(value["value"],str)):
                raise BusinessException("自定义参数需要名称和文本值")
            if key=="driver_config" and value is not None:
                for driver_key,raw in driver_fields({"driver_config":value["value"]}).items():
                    convert(REGISTRY.get(driver_key),raw)
        with self.dao.get_db_connection(write=True) as conn:
            if progress:
                from . import local_feedback
                expected, seconds = progress
                if type(seconds) is not int or seconds < 1:
                    raise BusinessException("进度日志间隔须为正整数")
                if local_feedback.load_interval(conn) != expected:
                    raise BusinessException("进度日志间隔已变化，请重新加载")
                self._pref(conn, local_feedback.PREFERENCE, str(seconds))
            if feedback_timeout:
                from . import local_feedback
                expected, minutes = feedback_timeout
                if type(minutes) is not int or minutes < 1:
                    raise BusinessException("反馈超时分钟数须为正整数")
                if local_feedback.load_timeout_minutes(conn) != expected:
                    raise BusinessException("反馈超时设置已变化，请重新加载")
                self._pref(conn, local_feedback.TIMEOUT_PREFERENCE, str(minutes))
            if window:
                old = conn.execute("SELECT value FROM tb_user_preference WHERE key='window/startup'").fetchone()
                change_startup = bool(old and old[0] == "1") != window[0]
                self._pref(conn, "window/startup", "1" if window[0] else "0")
                self._pref(conn, "window/minimize_to_tray", "1" if window[1] else "0")
            if prepared.keys() & set(DRIVER_KEYS):
                nested=conn.execute("SELECT * FROM tb_data_dict WHERE key='driver_config'").fetchone()
                if (dict(nested) if nested else None)!=expected_rows.get("driver_config"):
                    raise BusinessException("旧版浏览器配置已变化，请重新加载")
            for key in prepared.keys() | custom.keys():
                row = conn.execute("SELECT * FROM tb_data_dict WHERE key=?",(key,)).fetchone()
                actual = dict(row) if row else None
                original = expected_rows.get(key)
                if actual != original:
                    raise BusinessException(f"参数 {key} 已在其他窗口修改，请重新加载")
                if key in custom:
                    group = conn.execute("SELECT value FROM tb_user_preference WHERE key=?",("config_group:"+key,)).fetchone()
                    if (group[0] if group else "高级参数") != expected_groups.get(key,"高级参数"):
                        raise BusinessException(f"参数 {key} 分类已变化，请重新加载")
            for key,value in prepared.items():
                conn.execute("""INSERT INTO tb_data_dict(key,name,value) VALUES (?,?,?)
                    ON CONFLICT(key) DO UPDATE SET name=excluded.name,value=excluded.value,update_time=CURRENT_TIMESTAMP""",
                    (key,value["name"],value["value"]))
            for key,value in custom.items():
                if value is None:
                    conn.execute("DELETE FROM tb_data_dict WHERE key=?",(key,))
                    conn.execute("DELETE FROM tb_user_preference WHERE key IN (?,?)",
                                 ("config_group:"+key,"config_favorite:"+key))
                    continue
                conn.execute("""INSERT INTO tb_data_dict(key,name,value,remark) VALUES (?,?,?,?)
                    ON CONFLICT(key) DO UPDATE SET name=excluded.name,value=excluded.value,remark=excluded.remark,
                    update_time=CURRENT_TIMESTAMP""",(key,value["name"],value["value"],value["remark"]))
                self._pref(conn,"config_group:"+key,value["group"])
            if window and change_startup:
                from .window_startup import set_startup_enabled
                if not set_startup_enabled(window[0]):
                    raise BusinessException("无法更新 Windows 登录启动项，请检查当前用户权限。设置未保存。")
        # 仅事务提交后广播新值。运行中的节点下次调用时直接读取，无需查询快照。
        if progress:
            local_feedback.interval = seconds
        if feedback_timeout:
            from . import local_feedback
            local_feedback.timeout_minutes = feedback_timeout[1]
