"""授权限制只在客户版启用。所有批次共享截止时间，绝不逐账号延长。"""
import asyncio
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar


class LicenseGate:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.RLock()
        self.current = ContextVar("license_run", default=None)
        self.deadline = None
        self.reason = ""
        self.running = {}
        self.generation = 0
        self.stopped = False
        self.alarm = None

    def schedule_cutoff(self):
        """独立于 Qt 事件循环。每次联网刷新复核当前截止，避免旧计时器误停新任务。"""
        with self.lock:
            if self.alarm:
                self.alarm.cancel()
                self.alarm = None
            self._expire(self.clock())
            if self.stopped or self.deadline is None:
                return
            self.alarm = threading.Timer(max(.01, self.deadline + 300 - self.clock()), self.state)
            self.alarm.daemon = True
            self.alarm.start()

    def _expire(self, now):
        if not self.stopped and self.deadline is not None and now >= self.deadline + 300:
            self._stop()

    def _stop(self):
        self.stopped = True
        self.generation += 1
        resources, self.running = self.running, {}
        for release, managed in resources.items():
            try:
                release.request()
                if managed:
                    managed.stop()
            except RuntimeError:
                # 执行线程可能已经完成清理并关闭事件循环。
                continue

    def update(self, deadline, reason="授权到期", *, revoked=False):
        """deadline 为单调时钟的绝对时间。网络失败绝不能调用此方法延期。"""
        with self.lock:
            now = self.clock()
            self._expire(now)
            self.reason = reason
            if revoked:
                self.deadline = now - 300
                self._stop()
                return
            if self.deadline is not None and self.deadline <= now and deadline <= now:
                deadline = min(deadline, self.deadline)
            self.deadline = deadline
            if deadline > now:
                self.stopped = False
            self._expire(now)

    def state(self):
        with self.lock:
            now = self.clock()
            self._expire(now)
            if self.deadline is None or now < self.deadline:
                return "active"
            return "stopped" if self.stopped else "closing"

    def allowed(self):
        return self.state() == "active"

    def require(self):
        with self.lock:
            if not self.allowed():
                from src.frame.common.exceptions import BusinessException
                raise BusinessException(self.reason + "，请先验证授权")
            return self.generation

    @contextmanager
    def track(self, release, managed=None, generation=None):
        with self.lock:
            self._expire(self.clock())
            token = self.current.set(self.generation)
            if self.stopped or (generation is not None and generation != self.generation):
                release.request()
                if managed:
                    managed.stop()
            else:
                self.running[release] = managed
        try:
            yield
        finally:
            with self.lock:
                self.running.pop(release, None)
                self.current.reset(token)

    def check_stop(self):
        with self.lock:
            if self.state() == "stopped" or self.current.get() not in (None, self.generation):
                raise asyncio.CancelledError

    async def checkpoint(self, managed=None):
        while True:
            with self.lock:
                self.check_stop()
                active = self.allowed()
            if not active:
                await asyncio.sleep(.2)
                continue
            if managed is not None:
                # 恢复授权时仍须满足人工暂停、租约和取消条件。
                await managed.gate()
                self.check_stop()
                if not self.allowed():
                    continue
            return


def _create_gate():
    from src.frame.common import constants
    guard = LicenseGate()
    if constants.IS_NEED_ACTIVATION:
        guard.update(0, "未激活", revoked=True)
    return guard


gate = _create_gate()
