import asyncio
import logging
from typing import Coroutine, List, Optional, Dict, Any, Callable, Tuple

from shortuuid import ShortUUID

# 同步回调在批次线程中执行。status 为 completed、failed 或 cancelled；
# args 和 kwargs 是调用业务协程时的原始参数。
TaskCallback = Callable[[str, str, Any, Optional[BaseException], Tuple, Dict], None]


class CoroutineScheduler:
    """在一个批次的事件循环内启动协程、通知回调并保存结果。

    每个批次创建一个实例。把协程函数及其参数交给调度方法并 await；
    返回后可用 get_task_result(task_id) 查询结果。完整调用示例见本文件末尾。
    框架通过 BatchRelease.request() 取消外层批次任务，取消会沿 await
    传入这里的 TaskGroup，由它取消并等待已经启动的子任务。
    """

    def __init__(self, batch_no: str):
        self.batch_no = batch_no
        self._callbacks: Dict[str, List[TaskCallback]] = {}  # 任务ID -> 回调列表
        self._global_callbacks: List[TaskCallback] = []  # 全局回调
        self._results: Dict[str, Any] = {}  # 任务ID -> 结果/异常

    # ------------------------------ 回调管理 ------------------------------
    def add_global_callback(self, callback: TaskCallback):
        if callback not in self._global_callbacks:
            self._global_callbacks.append(callback)

    def add_task_callback(self, task_id: str, callback: TaskCallback):
        if task_id not in self._callbacks:
            self._callbacks[task_id] = []
        if callback not in self._callbacks[task_id]:
            self._callbacks[task_id].append(callback)

    def _trigger_callbacks(self, task_id: str, status: str, result: Any, exc: Optional[BaseException], *args, **kwargs):
        """触发回调（异常隔离）"""
        # 触发全局回调
        for cb in self._global_callbacks:
            try:
                cb(task_id, status, result, exc, args, kwargs)
            except Exception as e:
                logging.debug(f"全局回调执行失败（任务 {task_id}）: {e}")
        # 触发任务专属回调
        if task_id in self._callbacks:
            for cb in self._callbacks[task_id]:
                try:
                    cb(task_id, status, result, exc, args, kwargs)
                except Exception as e:
                    logging.debug(f"任务 {task_id} 回调执行失败: {e}")
            del self._callbacks[task_id]

    # ------------------------------ 核心：TaskGroup 管理任务 ------------------------------
    async def add_delayed_task(
            self,
            coro_func: Callable[..., Coroutine],
            *args,
            delay: float = 0.0,
            task_id: Optional[str] = None,
            callback: Optional[TaskCallback] = None,
            **kwargs
    ) -> str:
        """
        等待 delay 秒后执行 coro_func(*args, **kwargs)，结束后返回任务 ID。
        delay 的单位为秒。可指定 task_id 和本任务的同步完成回调 callback。
        """
        task_id = task_id or f"{self.batch_no}_{ShortUUID().random(length=8)}"
        if callback:
            self.add_task_callback(task_id, callback)

        async with asyncio.TaskGroup() as tg:
            # 任务执行包装器
            async def _wrapper():
                try:
                    if delay > 0:
                        await asyncio.sleep(delay)
                    # 执行目标协程
                    result = await coro_func(*args, **kwargs)
                    self._results[task_id] = {"status": "completed", "result": result}
                    self._trigger_callbacks(task_id, "completed", result, None, *args, **kwargs)
                except asyncio.CancelledError as e:
                    self._results[task_id] = {"status": "cancelled", "exception": e}
                    self._trigger_callbacks(task_id, "cancelled", None, e, *args, **kwargs)
                    raise
                except Exception as e:
                    self._results[task_id] = {"status": "failed", "exception": e}
                    self._trigger_callbacks(task_id, "failed", None, e, *args, **kwargs)

            tg.create_task(_wrapper())

        return task_id

    async def add_tasks_with_interval(
            self,
            coro_funcs: List[Tuple[Callable[..., Coroutine], tuple, dict]],
            interval: float = 1.0,
            initial_delay: float = 0.0,
            callback: Optional[TaskCallback] = None
    ) -> List[str]:
        """
        依次启动 (协程函数, 位置参数元组, 关键字参数字典)，等待整组结束后返回 ID 列表。
        initial_delay 为首个任务启动前的等待秒数，interval 为相邻任务的启动间隔。
        已启动的任务可并发运行。callback 会收到各任务的执行结果。
        """
        task_ids = []
        # 核心：创建TaskGroup管理该批次所有子任务
        async with asyncio.TaskGroup() as tg:
            # 初始延迟
            if initial_delay > 0:
                await asyncio.sleep(initial_delay)

            # 按间隔启动子任务（TaskGroup自动管控）
            for idx, (func, args, kwargs) in enumerate(coro_funcs):
                task_id = f"{self.batch_no}_task_{idx}"
                task_ids.append(task_id)
                if callback:
                    self.add_task_callback(task_id, callback)

                # 子任务包装器
                async def _task_wrapper(task_id: str, func, args, kwargs):
                    try:
                        result = await func(*args, **kwargs)
                        self._results[task_id] = {"status": "completed", "result": result}
                        self._trigger_callbacks(task_id, "completed", result, None, *args, **kwargs)
                    except asyncio.CancelledError as e:
                        self._results[task_id] = {"status": "cancelled", "exception": e}
                        self._trigger_callbacks(task_id, "cancelled", None, e, *args, **kwargs)
                        raise
                    except Exception as e:
                        self._results[task_id] = {"status": "failed", "exception": e}
                        self._trigger_callbacks(task_id, "failed", None, e, *args, **kwargs)

                # 关键：用TaskGroup创建任务（自动加入管控）
                tg.create_task(_task_wrapper(task_id, func, args, kwargs))
                # 间隔（最后一个任务无需间隔）
                if idx < len(coro_funcs) - 1:
                    await asyncio.sleep(interval)

        # TaskGroup退出上下文时，已自动等待所有子任务完成
        return task_ids

    def get_task_result(self, task_id: str) -> Dict[str, Any]:
        """查询已记录的任务结果；尚无记录时状态为 not_found。"""
        return self._results.get(task_id, {"status": "not_found"})

    def get_batch_results(self, batch_no: str) -> Dict[str, Any]:
        """获取批次所有任务结果"""
        return {tid: res for tid, res in self._results.items() if tid.startswith(f"{batch_no}_")}


if __name__ == "__main__":
    # 在项目根目录运行 python src/frame/common/coroutine_scheduler.py
    async def main():
        async def process_item(name):
            return name.upper()

        scheduler = CoroutineScheduler("demo")
        task_ids = await scheduler.add_tasks_with_interval(
            [(process_item, ("alpha",), {}), (process_item, ("beta",), {})],
            interval=0.1,
        )
        for task_id in task_ids:
            print(task_id, scheduler.get_task_result(task_id))

        single_id = await scheduler.add_delayed_task(process_item, "gamma", delay=0.1)
        print(single_id, scheduler.get_task_result(single_id))

    asyncio.run(main())
