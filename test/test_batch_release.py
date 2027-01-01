import asyncio
import sqlite3
import threading
import unittest
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, Mock, patch

from PyQt5.QtCore import QCoreApplication, QEventLoop, QTimer

# 项目导入时会初始化数据库。测试中的建表和计数均与用户的数据隔离。
connect = sqlite3.connect
with patch.object(sqlite3, "connect", side_effect=lambda path, **kw: connect(":memory:", **kw)):
    from src.frame import task_batch_executor as batches
    from src.frame.common.batch_release import BatchRelease
    from src.frame.common.exceptions import BusinessException
    from src.frame.common.playwright_driver_manager import WebDriverManager
    from src.frame.task_manager import TaskManager
    from src.ui.running_center import ui_execute_task as task_page


class BatchReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self):
        self.started = defaultdict(threading.Event)
        self.cancelled = defaultdict(threading.Event)
        self.closing = defaultdict(threading.Event)
        self.accounts = defaultdict(list)
        self.drivers = {}
        self.fast = set()
        self.close_behaviour = {}
        self.db = Mock()
        self.manager = TaskManager(Mock())
        self.manager.load_config = lambda configs: configs
        self.pool = ThreadPoolExecutor(2)
        case = self

        class Driver:
            def __init__(self, logger):
                self.loop = asyncio.get_running_loop()
                self.user_driver_map = {}
                self.closes = 0

            async def create_user_driver(self, username, number, config):
                self.number = number
                case.drivers[number] = self
                self.user_driver_map[username] = number
                return self

            async def remove_user_driver(self, number, username):
                case.assertIs(self.loop, asyncio.get_running_loop())
                del self.user_driver_map[username]

            async def close(self):
                case.assertIs(self.loop, asyncio.get_running_loop())
                self.closes += 1
                case.closing[self.number].set()
                behaviour = case.close_behaviour.get(self.number)
                if isinstance(behaviour, Exception):
                    raise behaviour
                if isinstance(behaviour, threading.Event):
                    while not behaviour.is_set():
                        await asyncio.sleep(0.001)
                self.user_driver_map.clear()

        class Monitor:
            nodes = {}

            def __init__(self, driver, user, config, logger, user_manager=None):
                self.number = driver.number
                self.task_uuid = user[0]

            async def run(self):
                case.accounts[self.number].append(self.task_uuid)
                case.started[self.number].set()
                if self.number not in case.fast:
                    try:
                        await asyncio.sleep(60)
                    except asyncio.CancelledError:
                        case.cancelled[self.number].set()
                        raise
                return True

        self.enterContext(patch.object(batches, "Task", Monitor))
        self.enterContext(patch.object(batches, "WebDriverManager", Driver))
        self.enterContext(patch.object(batches, "db", self.db))

    def tearDown(self):
        self.close_behaviour.clear()
        try:
            self.manager.free_resource([])
        finally:
            for executor in self.manager._executors_snapshot():
                self.assertTrue(executor.wait(2000))
            self.app.processEvents()
            self.pool.shutdown()

    def submit(self, action, *numbers, users=(), keep=False):
        configs = []
        for number in numbers:
            info = dict(batch_no=number, action_id=action, global_config={},
                        user_mode=2 if users else 0,
                        user_info=[dict(username=u, password="") for u in users])
            configs.append(dict(batch_info=info, task_tmpl=dict(
                login_interval=60, is_quit_browser_when_finished=not keep)))
        self.manager.start_task(configs)

    def test_license_deadline_cancels_inflight_and_reserved_without_restarting(self):
        from src.frame.services.license_gate import LicenseGate
        clock = [0]
        guard = LicenseGate(lambda: clock[0])
        self.enterContext(patch.object(batches, "license_gate", guard))
        self.enterContext(patch("src.frame.task_manager.license_gate", guard))
        guard.update(60)
        self.submit(1, "running", "reserved", users=("first", "waiting"))
        self.submit(2, "no-users")
        self.assertTrue(self.started["running"].wait(2))
        self.assertTrue(self.started["no-users"].wait(2))
        clock[0] = 60
        with self.assertRaises(BusinessException):
            self.submit(3, "too-late")
        self.assertFalse(self.cancelled["running"].is_set())
        clock[0] = 360
        guard.update(1000)  # 刚好到截止才收到续费，旧任务不能复活
        for executor in self.manager._executors_snapshot():
            self.assertTrue(executor.wait(3000))
        self.assertEqual(self.accounts["running"], ["first"])
        self.assertNotIn("reserved", self.drivers)
        self.assertNotIn("too-late", self.drivers)
        for number in ("running", "no-users"):
            self.assertTrue(self.cancelled[number].is_set())
            self.assertEqual(self.drivers[number].closes, 1)
        for number in ("running", "no-users", "reserved"):
            self.db.task_batch_dao.update_status.assert_any_call(number, 3)
        self.db.task_batch_dao.add_one_fail_user.assert_not_called()
        self.assertFalse(guard.running)
        self.submit(4, "manual")
        self.assertTrue(self.started["manual"].wait(2))

    def test_license_revocation_closes_retained_window(self):
        from src.frame.services.license_gate import LicenseGate
        guard = LicenseGate()
        self.enterContext(patch.object(batches, "license_gate", guard))
        self.enterContext(patch("src.frame.task_manager.license_gate", guard))
        self.fast.add("kept")
        self.submit(1, "kept", "active", keep=True)
        self.assertTrue(self.started["active"].wait(2))
        guard.update(guard.clock())
        self.assertEqual(guard.state(), "closing")
        guard.update(0, revoked=True)
        for executor in self.manager._executors_snapshot():
            self.assertTrue(executor.wait(3000))
        self.assertTrue(self.cancelled["active"].is_set())
        self.assertEqual(self.drivers["kept"].closes, 1)
        self.db.task_batch_dao.update_status.assert_any_call("kept", 2)
        self.db.task_batch_dao.update_status.assert_any_call("active", 3)

    def test_cancel_monitor_and_login_interval_wait_for_cleanup(self):
        allow_close = self.close_behaviour["target"] = threading.Event()
        self.submit(1, "target", users=("first", "second", "third"))
        self.assertTrue(self.started["target"].wait(2))
        first = self.pool.submit(self.manager.free_resource, ["target"])
        try:
            self.assertTrue(self.cancelled["target"].wait(1))
            self.assertTrue(self.closing["target"].wait(1))
            release = self.manager._batch_releases["target"]
            self.assertIs(release.request(), release.request())
            second = self.pool.submit(self.manager.free_resource, ["target"])
            self.assertFalse(first.done())
        finally:
            allow_close.set()
        self.assertEqual(first.result(2), second.result(2))
        self.assertEqual(self.accounts["target"], ["first"])
        self.assertEqual(self.drivers["target"].closes, 1)
        self.db.task_batch_dao.update_status.assert_called_with("target", 3)
        self.db.task_batch_dao.add_one_fail_user.assert_not_called()

    def test_second_executor_queued_batch_and_no_user(self):
        self.submit(1, "other")
        self.submit(2, "active", "queued", "next")
        self.assertTrue(self.started["other"].wait(2))
        self.assertTrue(self.started["active"].wait(2))
        self.manager.free_resource(["queued"])
        self.assertNotIn("queued", self.drivers)
        self.db.task_batch_dao.update_status.assert_any_call("queued", 3)
        self.manager.free_resource(["active"])
        self.assertTrue(self.started["next"].wait(1))
        self.assertFalse(self.cancelled["other"].is_set())
        self.assertFalse(self.cancelled["next"].is_set())
        self.assertFalse(self.drivers["active"].user_driver_map)
        self.assertFalse(self.manager.task_batch_executors[2].task_scheduler.tasks.get(
            self.accounts["active"][0]))

    def test_retained_browser_after_normal_completion(self):
        self.fast.add("kept")
        self.submit(1, "kept", "following", keep=True)
        self.assertTrue(self.started["following"].wait(2))
        self.assertEqual(self.drivers["kept"].closes, 0)
        self.manager.free_resource(["kept"])
        self.assertEqual(self.drivers["kept"].closes, 1)
        self.db.task_batch_dao.update_status.assert_any_call("kept", 2)
        self.assertFalse(self.cancelled["following"].is_set())

    def test_following_batch_waits_for_normal_close(self):
        self.fast.add("first")
        allow_close = self.close_behaviour["first"] = threading.Event()
        self.submit(1, "first", "following")
        try:
            self.assertTrue(self.closing["first"].wait(2))
            self.assertFalse(self.started["following"].is_set())
        finally:
            allow_close.set()
        self.assertTrue(self.started["following"].wait(2))

    def test_release_button_stays_responsive_until_worker_finishes(self):
        allow_close = self.close_behaviour["ui"] = threading.Event()
        self.fast.add("ui")
        self.submit(1, "ui", "still-running", keep=True)
        self.assertTrue(self.started["still-running"].wait(2))
        self.assertEqual(set(self.manager.retained_windows()), {"ui"})
        with self.assertRaises(BusinessException):
            self.manager.free_resource(["still-running"], retained=self.manager.retained_windows())
        with self.assertRaises(BusinessException):
            self.manager.free_resource(["ui"], retained={"ui": BatchRelease()})
        self.assertFalse(self.cancelled["still-running"].is_set())
        page = Mock()
        page.task_manager = self.manager
        page.async_task_executor = task_page.AsyncTaskScheduler()
        page.tbl_task_batch.get_selected_rows.return_value = [{"batch_no": "ui"}]
        loop = QEventLoop()
        ticks = []

        def allow_cleanup():
            if self.closing["ui"].is_set():
                ticks.append(True)
                allow_close.set()

        def finished(*args):
            task_page.FullAutomaticTaskPage.on_free_resource_finished(page, *args)
            loop.quit()

        page.on_free_resource_finished = finished
        timer = QTimer()
        timer.timeout.connect(allow_cleanup)
        watchdog = QTimer()
        watchdog.setSingleShot(True)
        watchdog.timeout.connect(loop.quit)
        try:
            with patch.object(task_page, "QMessageBox") as dialog:
                dialog.warning.return_value = dialog.Yes
                task_page.FullAutomaticTaskPage.on_free_resource(page)
                page.btn_free.setEnabled.assert_called_with(False)
                dialog.information.assert_not_called()
                timer.start(5)
                watchdog.start(2000)
                loop.exec_()
                self.assertTrue(ticks)
                dialog.information.assert_called_once()
                page.btn_free.setEnabled.assert_called_with(True)
        finally:
            timer.stop()
            watchdog.stop()
            allow_close.set()

    def test_failed_and_timed_out_cleanup_can_retry(self):
        with patch.object(batches.TaskBatchExecutor, "CLOSE_TIMEOUT", 0.05):
            for action, failure in enumerate([ValueError("模拟关闭失败"), threading.Event()], 1):
                number = str(action)
                self.close_behaviour[number] = failure
                self.submit(action, number)
                self.assertTrue(self.started[number].wait(2))
                reason = "模拟关闭失败" if action == 1 else "浏览器关闭超时"
                with self.assertRaisesRegex(BusinessException, f"{number}.*{reason}"):
                    self.manager.free_resource([number])
                del self.close_behaviour[number]
                self.manager.free_resource([number])
                self.assertEqual(self.drivers[number].closes, 2)


class DriverReleaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_release_requested_before_execution(self):
        release = BatchRelease()
        result = release.request()
        work = AsyncMock()
        with self.assertRaises(asyncio.CancelledError):
            await release.execute(work())
        work.assert_not_awaited()
        release.finish()
        self.assertIs(result, release.request())
        self.assertTrue(result.done())

    async def test_cancel_during_context_creation(self):
        manager = WebDriverManager(Mock())
        creating = asyncio.Event()
        created = asyncio.Event()
        context = AsyncMock()

        async def open_context(*args):
            creating.set()
            await created.wait()
            return {"context": context, "is_running": True}

        manager.create_new_context = open_context
        job = asyncio.create_task(manager.create_user_driver("user", "batch", Mock()))
        await creating.wait()
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        close = asyncio.create_task(manager.close())
        await asyncio.sleep(0)
        self.assertFalse(close.done())
        created.set()
        await asyncio.wait_for(close, 1)
        context.close.assert_awaited_once()
        self.assertEqual(manager.user_driver_map, {})

    async def test_context_close_error_preserves_handle_for_retry(self):
        manager = WebDriverManager(Mock())
        context = AsyncMock()
        context.close.side_effect = [RuntimeError("关闭失败"), None]
        key = ("account", "batch")
        manager.user_driver_map[key] = {"context": context, "is_running": True}
        with self.assertRaisesRegex(RuntimeError, "关闭失败"):
            await manager.close()
        self.assertIn(key, manager.user_driver_map)
        await manager.close()
        self.assertNotIn(key, manager.user_driver_map)
