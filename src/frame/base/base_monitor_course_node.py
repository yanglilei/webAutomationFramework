# ./components/monitor_course/base_monitor_course_node.py
import asyncio
import time
from .node_result import Decision
from abc import abstractmethod
from typing import Any, Dict, Tuple, Optional

from src.frame.base.base_task_node import BasePYNode
from src.frame.common.constants import NodeState
from src.frame.common.exceptions import LoginElsewhereException, SessionExpiredException
from src.frame.common.user_manager import IUserManager


class BaseMonitorCourseTaskNode(BasePYNode):
    """
    课程监控基类：封装通用监控逻辑，开放业务扩展接口
    子类只需实现抽象方法，即可快速开发课程监控节点
    """
    def __init__(self, driver, user_manager: IUserManager, global_config: Dict[str, Any],
                 task_config: Dict[str, Any],
                 node_config: Dict[str, Any],
                 user_config: Tuple, logger):
        # 终止标志，通过设置该标志位，可中断轮询循环
        self.terminate_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._hot_reload_prepared = False
        # 轮询间隔（秒）
        self.poll_interval: Optional[int] = None
        # 最大轮询次数（-1为无限轮询）
        self.max_poll_times: Optional[int] = None

        # 已轮询次数
        self.poll_count = 0
        # 监控停止原因，默认为"正常退出"
        self.stop_reason: str = "未启动"
        # 当前课程名称
        self.course_name: str = ""
        super().__init__(driver, user_manager, global_config, task_config, node_config, user_config, logger)

    def set_up(self):
        self.poll_interval = int(self._get_config_value(
            key="poll_interval",
            default=self._get_default_poll_interval()
        ))  # 轮询间隔（秒）
        self.max_poll_times = int(self._get_config_value(
            key="max_poll_times",
            default=self._get_default_max_poll_times()
        ))  # 最大轮询次数（-1为无限轮询）

    async def pause(self, reason="") -> None:
        if self.state == NodeState.RUNNING:
            self.logger.info(f"课程[{self.course_name}]已暂停监视！")
            self.state = NodeState.PAUSED
            self._wake_event.set()

    def resume(self, reason="") -> None:
        if self.state == NodeState.PAUSED:
            self.state = NodeState.RUNNING
            self._wake_event.set()
            self.logger.info(f"课程[{self.course_name}]已恢复监视！")

    def progress_text(self, value, total=None, *, unit="seconds", name=None):
        """常见播放器读数的可选格式化工具，仅生成文本，是否反馈由组件决定。

        value 为本轮当前位置，total 为可选总量。seconds 支持秒数和分秒字符串，
        remaining 表示剩余时长，minutes 表示累计分钟，percent 表示 0 到 100。
        有效零值需要展示。读取失败时返回空串，调用方应跳过本轮反馈。
        """
        import re

        def fmt(raw):
            if raw is None:
                return ""
            text = str(raw).strip().removesuffix("分钟").rstrip("%秒").strip()
            if unit == "remaining":
                text = text.removeprefix("剩余时间").lstrip("：: -−")
            if not re.fullmatch(r"(?:[0-9]+:){0,2}[0-9]+(?:[.][0-9]+)?", text) or len(text) > 32:
                return ""
            if ":" in text:
                return text if unit in ("seconds", "remaining") else ""
            if unit == "percent" and float(text) > 100:
                return ""
            if isinstance(raw, float):
                text = f"{raw:.1f}".removesuffix(".0")
            return text + {"minutes": "分钟", "percent": "%"}.get(unit, "秒")

        if total is None and isinstance(value, str) and value.count("/") == 1:
            value, total = value.split("/")
        current, target = fmt(value), fmt(total)
        if not current or (current == target == "0秒"):
            return ""
        # 局部变量中的本轮视频名可显式传入，避免沿用上一轮缓存的标题。
        if name is None:
            name = getattr(self, "content_name", "")
        name = name or getattr(self, "course_name", "")
        name = " ".join(str(name or "").split())[:120]
        prefix = f"【{name}】" if name else ""
        label = "剩余时间" if unit == "remaining" else "当前进度"
        return f"{prefix}{label} {current}" + (f" / {target}" if target else "")

    def end_poll(self, decision):
        self._decision = decision
        self.terminate(decision.reason, decision.action in ("failed","finished"))

    def terminate(self, reason: str, is_terminate_task=False):
        """
        监控停止（优雅中断，通用逻辑）
        当学习完成、热加载或者其他异常情况需要终止监控的，调用此方法！
        :param reason: 停止原因
        :param is_terminate_task: 收到terminate信号的时候是否终止整个任务，即设置execute方法的返回值。True-终止任务；False-不终止
        """
        if not self.terminate_event.is_set() or is_terminate_task:
            self.logger.info(f"收到监控停止信号，准备优雅退出轮询，退出原因：{reason}")
            self.terminate_event.set()
            self.stop_reason = reason
            self.execute_result = not is_terminate_task
            self._wake_event.set()

    def wake_for_hot_reload(self):
        """Wake the polling delay without treating a version update as course completion."""
        self._wake_event.set()

    async def execute(self, context: Dict) -> bool:
        """
        完整监控流程（封装通用逻辑，子类无需修改）
        :return: 监控是否成功
        """
        record = getattr(getattr(self, "_task", None), "feedback_record", None)
        if record is not None and hasattr(record, "enter_monitor"):
            record.enter_monitor()
        self.logger.info(f"===== 启动【课程监控】流程 =====")
        try:
            self.state = NodeState.PAUSED if self._task and self._task.pause_requested else NodeState.RUNNING
            self.poll_count = 0
            self.execute_result = True
            self._decision = None
            self._hot_reload_prepared = False
            # 1.重置节点结果
            self.reset_node_result()
            # 2.处理上一步的输出数据
            await self.handle_prev_output(self.get_prev_output())
            # 3.课程环境前置校验（可选重写）
            if not await self._validate_course_env():
                self.node_result["outcome"] = "failed"
                self.node_result["error_msg"] = "课程环境校验失败，无法启动监控"
                self.logger.error(self.node_result["error_msg"])
                self.execute_result = False
                return self.execute_result
            # 4.循环执行“当前课程完成+下一课切换”
            await self.monitor_current_course_until_finished()
            if self._hot_reload_prepared:
                return True
            # 5.监控正常退出，封装结果
            if self._decision:
                if self._decision.action in ("failed","finished"):
                    return self.resolve_decision(self._decision)
                if self._decision.status:
                    self.feedback.result(self._decision.status)
            self._pack_result()
            self.logger.info(f"===== 【课程监控】正常退出：{self.stop_reason} =====")
        except (SessionExpiredException, LoginElsewhereException):
            raise
        except Exception as e:
            self.node_result["is_success"] = False
            self.node_result["error_msg"] = f"【课程监控】异常退出：{str(e)}"
            self.logger.exception(f"【课程监控】异常退出：")
            self.execute_result = False
            self.node_result["outcome"] = "failed"
            if self.user_mode == 1 and self.user_manager:
                self.user_manager.update_learning_status(self.username, "课程监控异常退出")

        return self.execute_result

    async def clean_up(self):
        # 重置中断标识
        self.terminate_event.clear()
        self._wake_event.clear()
        # 设置运行状态
        self.state = NodeState.READY
        # 设置当前课程名称
        self.course_name = ""
        # 已轮询次数
        self.poll_count = 0
        # 监控停止原因
        self.stop_reason: str = "未启动"

    async def monitor_current_course_until_finished(self):
        """
        监控当前课程所有任务点，直到完成
        """
        # self.logger.info(f"开始监控课程[{self.course_name}]任务点完成状态")
        # 监控课程前置准备，如初始化变量等
        prepared = await self.prepare_before_poll_monitor_course()
        # 新组件可在准备阶段明确返回失败或正常结束。旧组件仍允许省略返回值。
        if isinstance(prepared, Decision) and prepared.action != "continue":
            self.end_poll(prepared)
            return
        if isinstance(prepared, tuple) and len(prepared) == 2 and prepared[0] is False:
            self.end_poll(self.fail(prepared[1]))
            return
        wait_before_poll = False
        from src.frame.services.license_gate import gate as license_gate
        while not self.terminate_event.is_set():
            license_gate.check_stop()
            # 出现暂停，则等待
            if self.state == NodeState.PAUSED or (self._task and self._task.pause_requested):
                await self._wait_for_wake(1)
                continue
            # A successful handoff is decided after an entire poll and before another one.
            if self._task and self._task.prepare_hot_reload(self):
                self._hot_reload_prepared = True
                return
            if wait_before_poll:
                await self._wait_for_wake(self.poll_interval)
                wait_before_poll = False
                continue
            # 执行单次任务点监控（如弹窗处理、进度恢复等，通用逻辑）
            result = await self.single_poll_monitor()
            if self._decision:
                break
            if isinstance(result, Decision) and result.action != "poll":
                self._decision = result
                self.terminate(result.reason, result.action in ("failed", "finished"))
                break
            # 轮询次数限制（针对课程切换次数，可选）
            self.poll_count += 1
            if self.max_poll_times != -1 and self.poll_count >= self.max_poll_times:
                self.stop_reason = f"达到最大课程切换次数（{self.max_poll_times}次）"
                break
            wait_before_poll = True

        # 传递输出数据
        self.send_node_output()

    async def _wait_for_wake(self, timeout):
        try:
            await asyncio.wait_for(self._wake_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        finally:
            self._wake_event.clear()

    async def handle_prev_output(self, prev_output: Dict[str, Any]):
        """
        处理上一步的输出数据，子类可根据自身逻辑拓展该方法
        建议通过super().handle_prev_output(xx)来调用
        :param prev_output: 上一步的输出数据
        :return:
        """
        self.course_name = prev_output.get("course_name", "")

    def send_node_output(self):
        """
        传递输出数据
        紧跟在监控结束后的操作，用于设置需要传递给下一个节点的数据！
        子类务必调用set_output_data方法设置输出的参数，更新在self.node_result的output_data属性中
        :return:
        """
        pass

    async def prepare_before_poll_monitor_course(self):
        """
        监控课程前置准备
        发生在进行循环监控课程之前
        紧贴在while之前的操作！
        子类可做初始化变量等操作！
        """
        pass

    def _pack_result(self):
        """
        封装监控结果（通用逻辑，子类可重写扩展）
        子类可通过set_output_data扩展输出数据
        """
        super().pack_result(status=self.execute_result, **{
            "poll_count": self.poll_count,
            "stop_reason": self.stop_reason,
            "last_poll_time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "poll_interval": self.poll_interval,
            "max_poll_times": self.max_poll_times,
            "exit_flag": 1 if self.terminate_event.is_set() else 0,
            "is_need_switch_course": True  # 传给下一个节点，用于判断是否需要切换课程
        })

    def _get_config_value(self, key: str, default: Any) -> Any:
        """
        获取配置值（优先级：节点配置 > 全局配置 > 默认值）
        :param key: 配置键
        :param default: 默认值
        :return: 配置值
        """
        node_config_value = self.node_config.get("node_params", {}).get(key)
        if node_config_value is not None:
            return node_config_value
        global_config_value = self.global_config.get(key)
        return global_config_value if global_config_value is not None else default

    # -------------------------- 抽象方法（子类必须实现） --------------------------
    # @abstractmethod
    # async def _get_target_course_id(self) -> Optional[str]:
    #     """
    #     获取目标课程ID（子类必须实现，支持自定义获取逻辑）
    #     :return: 目标课程ID / None（获取失败）
    #     """
    #     pass

    @abstractmethod
    async def single_poll_monitor(self):
        """
        单次轮询监控核心逻辑（子类必须实现，如状态检查、弹窗处理等）
        """
        pass

    # @abstractmethod
    # async def _is_all_done(self) -> bool:
    #     """
    #     判断课程是否都结束了
    #     :return:
    #     """
    #     pass

    # -------------------------- 可选重写方法（子类按需扩展） --------------------------
    def _get_default_poll_interval(self) -> int:
        """
        获取默认轮询间隔（子类可重写，默认3秒）
        :return: 轮询间隔（秒）
        """
        return 3

    def _get_default_max_poll_times(self) -> int:
        """
        获取默认最大轮询次数（子类可重写，默认-1无限轮询）
        :return: 最大轮询次数
        """
        return -1

    async def _validate_course_env(self) -> bool:
        """
        课程环境前置校验（子类可重写，默认返回True）
        :return: 环境是否有效
        """
        return True
