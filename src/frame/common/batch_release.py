import asyncio
import threading
from concurrent.futures import Future


class BatchRelease:
    """协调一个批次的释放请求、任务取消和清理结果。

    TaskBatchExecutor 在启动前为每个批次创建一个实例，并在批次事件循环中
    await release.execute(批次协程)。TaskManager 按批次号找到同一实例，
    从后台工作线程调用 release.request()，通过返回的 Future 等待清理结果。

    执行器负责关闭浏览器。配置为保留浏览器时，它先 await wait_for_request()；
    清理成功后调用 finish()。清理失败时调用 report_failure(exc)，保留资源句柄，
    再 await wait_for_request() 等待重试。实际调用见 TaskBatchExecutor._supervise_batch。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._requested = False
        self._result = Future()  # 跨线程共享本次释放结果
        self._work = None  # 批次事件循环中执行账号调度的 asyncio.Task
        self._wake = None  # 执行器等待手动释放或重试时使用的 asyncio.Future

    @property
    def is_released(self):
        """资源清理完成且已由执行器确认时返回 True。"""
        with self._lock:
            return self._result.done()

    @property
    def waiting_for_close(self):
        """仅保留窗口或清理失败时允许界面请求关闭。"""
        with self._lock:
            return self._wake is not None and not self._requested and not self._result.done()

    def request(self):
        """从任意线程发起释放，立即返回 concurrent.futures.Future。

        批次尚未启动时记住请求；运行中则将取消投递到任务所属的事件循环。
        同一次释放的重复请求共享结果。调用方可在后台线程用 result(timeout)
        等待，或使用 concurrent.futures.wait 批量等待，避免阻塞界面和批次线程。
        """
        with self._lock:
            if not self._requested and not self._result.done():
                self._requested = True
                if self._work is not None:
                    self._work.get_loop().call_soon_threadsafe(self._work.cancel)
                if self._wake is not None:
                    self._wake.get_loop().call_soon_threadsafe(self._wake.set_result, None)
            return self._result

    async def execute(self, coroutine):
        """在批次循环中执行一次传入的协程对象；提前收到请求时直接关闭它。

        CancelledError 向执行器传播，由执行器记录取消状态并清理浏览器。
        """
        with self._lock:
            if self._requested:
                coroutine.close()
                raise asyncio.CancelledError
            self._work = asyncio.create_task(coroutine)
        try:
            return await self._work
        finally:
            with self._lock:
                self._work = None

    async def wait_for_request(self):
        """供批次执行器等待首次手动释放或下一次重试。已有请求时立即返回。"""
        with self._lock:
            if self._requested:
                return
            self._wake = asyncio.get_running_loop().create_future()
        try:
            await self._wake
        finally:
            with self._lock:
                self._wake = None

    def report_failure(self, exc):
        """将清理异常交给本次请求的等待方，并为重试准备新的结果。

        自动清理失败且尚无手动请求时，保留初始状态，等待首次手动释放。
        """
        with self._lock:
            if self._requested:
                self._result.set_exception(exc)
                self._result = Future()
                self._requested = False

    def finish(self):
        """由执行器在资源全部释放后调用一次，向等待方返回成功结果 None。"""
        with self._lock:
            self._result.set_result(None)
