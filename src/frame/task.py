import asyncio
import inspect
import os
from pathlib import Path
from typing import Dict, Any, Optional, List, Tuple

import shortuuid

from src.frame.services.license_gate import gate as license_gate
from src.frame.base.base_task_node import BaseNode, JSNode, BasePYNode
from src.frame.common.constants import ControlCommand
from src.frame.common.exceptions import LoginElsewhereException, SessionExpiredException
from src.frame.component_manager import component_manager, normalize_component_path
from src.utils.sys_path_utils import SysPathUtils


class Task:
    def __init__(self, driver, user_config: Tuple[str, str], task_config, logger,
                 user_manager=None):
        self.driver = driver  # 浏览器驱动
        # self.driver_manager: WebDriverManager = WebDriverManager(logger)
        self.task_config = task_config  # 任务配置
        self.global_config = task_config.get("batch_info").get("global_config")  # 全局配置
        self.logger = logger  # 日志
        self.batch_no = self.task_config.get("batch_no")  # 任务所属的批次号
        self.task_tmpl = self.task_config.get("task_tmpl")  # 任务模板
        self.task_tmpl_id = self.task_tmpl.get("id")  # 任务模板ID，用于区分不同任务，每个任务的运行都是基于某个任务模板
        short_id = shortuuid.ShortUUID().random(length=8)  # 生成一个7字符的短UUID
        self.task_uuid = f'{self.batch_no}_{self.task_tmpl_id}_{short_id}'  # 任务ID=uuid4_[任务模板ID]
        self.nodes: Dict[int, BaseNode] = {}  # 节点注册表：key=node_id, value=BaseTaskNode实例
        self.context: Dict[str, Any] = {}  # 任务上下文，用于节点间数据传递
        self.start_node_id: Optional[int] = None  # 流程起始节点ID
        self.component_manager = component_manager  # 组件管理器
        self.executed_nodes: List[str] = []  # 记录已执行的节点ID（执行链路）
        self.current_node_id = None  # 当前执行节点ID
        self.user_manager = user_manager  # 用户管理器，用于操作用户数据
        self.user_config: Tuple[str, str] = user_config  # 用户配置, 格式：(用户名, 密码)
        if len(user_config) < 1:
            raise ValueError("用户配置错误，用户名不能为空")
        self.username = user_config[0]  # 用户名必传，即使是无用户任务，也要传用户名
        self.support_hot_reload_nodes = []  # 支持热加载节点
        self._pending_versions = {}
        self._prepared_reload = None
        self._loop = None
        self._active_node = None
        self._control_tasks = set()
        self._stop_requested = False
        self.pause_requested = False
        self.previous_node = None
        self.previous_output = None
        self._crm_checked = {}
        self.init_nodes()  # 初始化节点

    def init_nodes(self):
        """
        从配置字典加载节点（可扩展为从JSON/YAML文件加载）
        配置格式示例：
        {
            "start_node_id": "t0001",
            "task_nodes": [
                {
                    "component_path": "components/login/hxjyw_login.py",
                    "description": "海西教育网登录逻辑",
                    "next_node_id": "t0002",
                    "node_id": "t0001",
                    "node_name": "海西教育网登录",
                    "node_params": {
                        "login_url": "https://hxjywyxpt.t-px.cn/",
                        "project_code": "hxxy2025"
                    },
                    "node_type": "login"
                },
                {
                    "component_path": "components/enter_course/hxjyw_enter_course.py",
                    "description": "导航到目标课程页面",
                    "next_node_id": "t0003",
                    "node_id": "t0002",
                    "node_name": "海西教育网进入课程",
                    "node_params": {
                        "course_type": "公需课|1",
                        "project_code": "hxxy2025"
                    },
                    "node_type": "enter_course"
                },
                {
                    "component_path": "./components/monitor_course/general_monitor_course_handler.py",
                    "description": "执行课程学习监控逻辑",
                    "hot_reload": 1,
                    "next_node_id": "t0002",
                    "node_id": "t0003",
                    "node_name": "通用课程监控",
                    "node_params": {
                        "adapter": "./components/switch_course/enterprise_switch_course_handler.py"
                    },
                    "node_type": "monitor"
                }
            ]
        }
        """
        self.start_node_id = self.task_tmpl.get("start_node_id")
        if not self.start_node_id:
            raise ValueError("配置中必须指定start_node_id")

        # 根据配置创建节点实例并注册
        node_configs = self.task_config.get("task_nodes", [])

        for node_cfg in node_configs:
            # 创建节点实例
            node_instance = self.create_node_instance(node_cfg)
            # 注册节点实例
            self.register_node(node_instance)
            # 注册热加载节点
            if (not node_cfg.get("archive_digest") and node_cfg.get("node_params", {}).get("is_support_hot_reload")
                    and isinstance(node_instance, BasePYNode)):
                self.support_hot_reload_nodes.append(node_instance.node_id)

        if self.start_node_id not in self.nodes:
            raise ValueError(f"配置中指定的start_node_id：{self.start_node_id} 不在该任务下")

    def register_node(self, node: BaseNode):
        """
        注册节点到调度器
        :param node: 节点
        :return:
        """
        node_id = node.node_id
        # if node_id in self.nodes:
        #     raise ValueError(f"节点ID {node_id} 已存在，无法重复注册")
        self.nodes[node_id] = node
        if getattr(node, "_crm_release", None):
            self._crm_checked[node_id] = node._crm_release["id"]
        node.bind_task(self)

    def create_node_instance(self, node_cfg: Dict[str, Any], component_cls=None, version=None) -> BaseNode:
        """
        创建节点实例
        :param node_cfg: 节点配置信息 tb_node表
        """
        # 创建浏览器驱动，一个用户对应一个浏览器驱动，不能在协程中创建！！！
        # driver = await self.driver_manager.create_user_driver(self.username, self.batch_no, DriverConfigFormatter.format(self.global_config))
        # 填充完整组件路径
        component_path = self._complete_component_path(node_cfg["component_path"])
        # 更新组件路径
        node_cfg["component_path"] = component_path
        component_ext = os.path.splitext(component_path)[1].lower()
        # 支持2中类型的组件：Python组件、JavaScript组件。
        # python组件中也可支持调用JS组件，但JS组件无法调用Python组件。
        if component_ext == ".py":
            # 加载Python组件（支持热更新）
            remote = self.task_config.get("remote_run")
            if not remote and node_cfg.get("archive_digest"):
                import json
                from src.frame.services.component_library import verify_archive
                verify_archive(component_path, json.loads(node_cfg["archive_pins"]))
                version = self.component_manager.reviewed_version(
                    component_path, BasePYNode, node_cfg["archive_digest"])
            if remote and version is None:
                version = self.component_manager.reviewed_version(
                    component_path, BasePYNode, remote.component_hashes[node_cfg["node_id"]])
            if version is None and component_cls is None:
                version = self.component_manager.load_version(
                    component_path, BasePYNode, str(Path(SysPathUtils.get_root_dir(), "components_deps"))
                )
            if version is not None:
                component_cls = version.node_class
            remote = self.task_config.get("remote_run")
            if remote and (version is None or version.digest != remote.component_hashes.get(node_cfg["node_id"])):
                raise RuntimeError("CRM 审核的组件版本与实际加载版本不符")
            # 创建python节点实例
            node_instance = component_cls(
                driver=self.driver,
                user_manager=self.user_manager,
                global_config=self.global_config,
                task_config=self.task_config,
                node_config=node_cfg,
                user_config=self.user_config,
                logger=self.logger,
            )
            node_instance._component_version = version

        elif component_ext == ".js":
            # 创建js节点实例
            node_instance = JSNode(
                driver=self.driver,
                user_manager=self.user_manager,
                js_component_path=component_path,
                global_config=self.global_config,
                task_config=self.task_config,
                node_config=node_cfg,
                user_config=self.user_config,
                logger=self.logger)
        else:
            raise Exception(f"不支持的组件类型：{component_ext}，加载失败的组件：{component_path}")

        return node_instance

    async def run(self, reset_context: bool = True) -> bool:
        """Subscribe only while this task owns a live event loop."""
        from src.frame.hot_reload_manager import NodeHotReloadManager

        manager = NodeHotReloadManager()
        self._loop = asyncio.get_running_loop()
        loop = self._loop
        subscriptions = []
        paths = {self.nodes[node_id].node_config["component_path"]
                 for node_id in self.support_hot_reload_nodes}

        def notify(path, version):
            if not loop.is_closed():
                loop.call_soon_threadsafe(self.hot_reload, path, version)

        try:
            for path in (() if self.task_config.get("remote_run") else paths):
                identifier = (self.task_uuid, path)
                manager.watch_node_file(identifier, path, notify)
                subscriptions.append(identifier)
            return await self._run(reset_context)
        finally:
            self._loop = None
            self._active_node = None
            self._pending_versions.clear()
            prepared, self._prepared_reload = self._prepared_reload, None
            try:
                for command in tuple(self._control_tasks):
                    command.cancel()
                if self._control_tasks:
                    await asyncio.gather(*self._control_tasks, return_exceptions=True)
                if prepared is not None:
                    await prepared[1].clean_up()
            finally:
                for identifier in subscriptions:
                    manager.unwatch_node_file(identifier)

    async def _run(self, reset_context: bool) -> bool:
        """
        执行整个任务流程
        :return : True-成功；False-失败
        """
        if reset_context:
            self.context = {}
            self.executed_nodes = []  # 重置执行链路
            self.previous_node = None
            self.previous_output = None
        self._stop_requested = False
        self.pause_requested = False
        task_name = f"{self.task_config.get('batch_info').get('project_name')} - {self.task_tmpl.get('name')}"
        self.logger.info(f"===== 启动【{task_name}】任务 =====")
        # 任务成功标志
        is_success = True
        try:
            # 任务整体最大重登次数
            max_task_relogin_times = self.task_config.get("task_tmpl_config", {}).get("relogin_config", {}).get(
                "max_task_relogin_times", 3)
            # 设置当前执行节点ID为起始节点
            self.current_node_id = self.start_node_id
            # 任务整体重登次数（从头执行的次数）
            task_relogin_count = 0
            # 核心调度逻辑：按next_node_id循环执行
            while self.current_node_id and not self._stop_requested:
                managed = self.task_config.get("remote_run") or self.task_config.get("local_run")
                if managed:
                    self.managed_at_boundary = managed.pause_requested.is_set()
                    try:
                        await managed.gate()
                    finally:
                        self.managed_at_boundary = False
                allowed = getattr(getattr(self, "user_manager", None), "execution_allowed", None)
                if allowed is not None and not allowed():
                    is_success = False
                    break
                # 1.获取当前节点（load_config方法中实例化了所有节点）
                current_node = self.nodes.get(self.current_node_id)
                if not current_node:
                    self.logger.error(f"节点 {self.current_node_id} 不存在，流程终止")
                    is_success = False
                    break

                replacement = self._build_pending_node(current_node)
                if replacement is not None:
                    self.register_node(replacement)
                    current_node = replacement
                self._active_node = current_node

                remote = self.task_config.get("remote_run")
                if remote:
                    remote.current_code = current_node.node_config.get("code")
                    remote.item = getattr(remote,"item",0) + 1
                    remote.node_progress = f"{current_node.node_name} · {current_node._component_version.digest[:10]}"
                    release = getattr(current_node, "_crm_release", None)
                    if release:
                        remote.components.results.put(dict(id=release["id"], nonce=release["nonce"],
                            state="switched", attempt=remote.assignment["attempt_id"],
                            node=current_node.node_id, previous=release["previous"]))
                        current_node._crm_release = None
                node_name = current_node.node_name
                node_params = current_node.node_config.get("node_params", {})

                self.logger.info(f"开始执行节点: {self.current_node_id} ({node_name})")
                # 2.执行当前节点
                try:
                    try:
                        await license_gate.checkpoint(managed)
                        if self._stop_requested:
                            break
                        node_success = await current_node.execute(self.context)
                        license_gate.check_stop()
                        from src.frame.base.node_result import Decision
                        if isinstance(node_success, Decision):
                            node_success = current_node.resolve_decision(node_success)
                    except (SessionExpiredException, LoginElsewhereException) as exc:
                        current_node.pack_result(False, str(exc))
                        current_node.node_result["outcome"] = exc.outcome
                        node_success = False
                    node_result = current_node.get_node_result()
                    outcome = node_result.get("outcome")
                    reason = node_result.get("reason") or node_result.get("error_msg", "")
                finally:
                    await current_node.clean_up()
                needs_login = outcome == "relogin_required" or (
                    not remote and outcome in (None,"failed") and self._is_need_relogin(node_params, reason)
                )
                prepared, self._prepared_reload = self._prepared_reload, None
                self._active_node = None
                if prepared is not None:
                    old_node, new_node = prepared
                    if (old_node is current_node and not self._stop_requested and not needs_login
                            and node_success and outcome in (None, "continue")):
                        self.register_node(new_node)
                        self.logger.info("节点 %s 已切换插件版本 %s", new_node.node_id,
                                         new_node._component_version.digest[:12])
                        continue
                    # A terminal result wins over a prepared replacement. It has not executed.
                    await new_node.clean_up()
                    # If the workflow continues elsewhere (e.g. relogin), reconsider the
                    # valid version at its next execution instead of losing the notification.
                    newest = self._pending_versions.get(new_node.node_id)
                    if newest is None or newest.generation < new_node._component_version.generation:
                        self._pending_versions[new_node.node_id] = new_node._component_version

                if remote and outcome == "login_elsewhere":
                    remote.observe(remote.current_code, issue="login_elsewhere")
                if not needs_login and outcome in ("login_elsewhere", "failed"):
                    self.logger.error(f"节点【{node_name}】停止当前用户任务：{reason}")
                    is_success = False
                    break
                if self._stop_requested:
                    break
                if needs_login:
                    target = node_params.get("relogin_node_id")
                    if not node_params.get("is_support_relogin"):
                        self.logger.error(f"节点【{node_name}】未启用异常重登：{reason}")
                    elif task_relogin_count >= max_task_relogin_times:
                        self.logger.error(f"重登次数已用尽（{max_task_relogin_times}次）：{reason}")
                    elif target not in self.nodes:
                        self.logger.error(f"节点【{node_name}】的重登目标无效：{target}")
                    elif outcome == "relogin_required" and self.nodes[target].node_type != "login":
                        self.logger.error(f"节点【{node_name}】的重登目标 {target} 应为登录节点")
                    else:
                        task_relogin_count += 1
                        self.logger.warning(f"节点【{node_name}】触发第 {task_relogin_count}/{max_task_relogin_times} 次重登：{reason}")
                        self.context.clear()
                        self.executed_nodes.clear()
                        self.previous_node = None
                        self.previous_output = None
                        # 插件可能在实例中缓存课程页、frame 或项目导航状态。
                        for config in self.task_config["task_nodes"]:
                            old_node = self.nodes[config["node_id"]]
                            replacement = self._build_pending_node(old_node)
                            if replacement is None:
                                replacement = self.create_node_instance(
                                    config, type(old_node), getattr(old_node, "_component_version", None))
                            self.register_node(replacement)
                        self.current_node_id = target
                        continue
                    is_success = False
                    break
                if not outcome and not node_success:
                    self.logger.error("组件未提供明确的结束动作，按失败处理")
                    is_success = False
                    break
                if outcome == "finished":
                    self.logger.info(f"节点【{node_name}】发出结束信号：{reason}")
                    break
                if outcome not in (None, "continue"):
                    self.logger.error(f"节点【{node_name}】返回未知 outcome：{outcome}")
                    is_success = False
                    break
                self.executed_nodes.append(self.current_node_id)
                self.previous_node = current_node
                self.previous_output = dict(node_result.get("output_data") or {})
                self.current_node_id = current_node.next_node_id
            else:
                self.logger.info(f"无下一个节点，任务执行完毕！")
        except Exception as e:
            self.logger.exception(f"任务执行异常：")
            is_success = False
        finally:
            # if self.task_tmpl.get("is_quit_browser_when_finished", True):
            #     # self.logger.info(f"关闭Context")
            #     await self.driver_manager.remove_user_driver(self.batch_no, self.username)
            # else:
            #     self.logger.info(f"任务执行完毕，不关闭当前用户的浏览器，请用户手动关闭！")
            self.logger.info(f"===== 任务【{task_name}】执行完成，状态：{'成功' if is_success else '失败'} =====")
        if self.task_config.get("local_run") or getattr(self.user_manager, "execution_allowed", None) is not None:
            return is_success and not self._stop_requested
        return is_success

    def hot_reload(self, component_path: str, version=None):
        """Accept a validated version on the task's own event loop."""
        loop = self._loop
        if loop is None:
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is not loop:
            loop.call_soon_threadsafe(self.hot_reload, component_path, version)
            return
        path = normalize_component_path(component_path)
        if version is None:
            try:
                version = self.component_manager.refresh_version(path, BasePYNode)
            except Exception:
                self.logger.exception("组件热加载失败：%s", path)
                return
        for node_id in self.support_hot_reload_nodes:
            node = self.nodes[node_id]
            if node.node_config["component_path"] != path:
                continue
            known = self._pending_versions.get(node_id, node._component_version)
            if self._prepared_reload is not None and self._prepared_reload[0] is node:
                prepared = self._prepared_reload[1]._component_version
                if prepared.generation > known.generation:
                    known = prepared
            if version.generation <= known.generation:
                continue
            self._pending_versions[node_id] = version
            if node is self._active_node:
                wake = getattr(node, "wake_for_hot_reload", None)
                if wake is not None:
                    wake()

    def _build_pending_node(self, old_node):
        remote = self.task_config.get("remote_run")
        if remote:
            cache = getattr(remote, "components", None)
            if not cache or self._stop_requested or self.pause_requested:
                return None
            pk = old_node.node_id
            if not hasattr(remote, "original_hashes"):
                remote.original_hashes = dict(remote.component_hashes)
            item = cache.select(remote.assignment, remote.original_hashes[pk])
            if not item or self._crm_checked.get(pk) == item["id"]:
                return None
            previous = remote.component_hashes[pk]
            try:
                version = self.component_manager.reviewed_version(item["path"], BasePYNode, item["digest"])
                if version.node_class.__bases__ != type(old_node).__bases__:
                    raise ValueError("组件基类不兼容")
                remote.component_hashes[pk] = version.digest
                node = self.create_node_instance(dict(old_node.node_config), version=version)
                node._crm_release = dict(item, previous=previous)
                return node
            except Exception:
                remote.component_hashes[pk] = previous
                self._crm_checked[pk] = item["id"]
                cache.results.put(dict(id=item["id"], nonce=item["nonce"], state="failed", node=pk, previous=previous,
                                       attempt=remote.assignment["attempt_id"]))
                return None
        version = self._pending_versions.pop(old_node.node_id, None)
        if version is None or version.generation <= old_node._component_version.generation:
            return None
        try:
            return self.create_node_instance(old_node.node_config, version=version)
        except Exception:
            self.logger.exception("节点 %s 新版本构造失败，继续使用旧版本", old_node.node_id)
            return None

    def prepare_hot_reload(self, node):
        """Called by the monitor only at a safe boundary, before it exits."""
        if node is not self._active_node or self._stop_requested or self.pause_requested:
            return False
        replacement = self._build_pending_node(node)
        if replacement is None:
            return False
        self._prepared_reload = (node, replacement)
        return True

    def request_control(self, command, reason):
        """Route UI commands through the same event loop as the running node."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._apply_control, command, reason)
        except RuntimeError:
            return

    def _apply_control(self, command, reason):
        node = self._active_node
        if node is None or not node.supports_command(command):
            return
        try:
            if command == ControlCommand.TERMINATE:
                self._stop_requested = True
                result = node.terminate(reason, True)
            elif command == ControlCommand.PAUSE:
                self.pause_requested = True
                result = node.pause(reason)
            else:
                self.pause_requested = False
                result = node.resume(reason)
            if inspect.isawaitable(result):
                pending = asyncio.ensure_future(result)
                self._control_tasks.add(pending)
                pending.add_done_callback(self._control_done)
        except Exception:
            self.logger.exception("节点控制指令执行失败：%s", command.value)

    def _control_done(self, pending):
        self._control_tasks.discard(pending)
        if not pending.cancelled() and pending.exception() is not None:
            self.logger.error("异步节点控制指令执行失败：%s", pending.exception())

    def get_node(self, node_id: int) -> Optional[BaseNode]:
        """52
        获取任务内指定节点
        :param node_id: 节点ID
        """
        return self.nodes.get(node_id)

    def _is_need_relogin(self, node_params, error_msg: str) -> bool:
        """
        判断是否需要触发重登
        :param node_params: 节点参数
        :param error_msg: 错误消息，用于匹配是否需要重登
        :return:
        """
        if not node_params.get("is_support_relogin") or not error_msg or not error_msg.strip():
            return False
        trigger_errors = self.task_config.get("task_tmpl_config", {}).get("relogin_config", {}).get(
            "relogin_trigger_errors",
            [])
        for error_keyword in trigger_errors:
            if error_keyword.lower() in error_msg.lower():
                return True
        return False

    def _complete_component_path(self, component_path: str):
        if not Path(component_path).is_absolute():
            component_path = str(Path(SysPathUtils.get_root_dir(), component_path))
        return normalize_component_path(component_path)
