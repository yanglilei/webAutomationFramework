import asyncio
import time
import json
from contextlib import AsyncExitStack
from typing import Tuple, List, Any, Optional, Dict

import shortuuid
from PyQt5.QtCore import QThread, pyqtSignal

from src.frame.services.license_gate import gate as license_gate
from src.frame.common.batch_release import BatchRelease
from src.frame.common.coroutine_scheduler import CoroutineScheduler
from src.frame.common.exceptions import ParamError
from src.frame.common.playwright_driver_manager import WebDriverManager
from src.frame.common.qt_log_redirector import qt_logger
from src.frame.common.user_manager import UserManager, UserInfoLocation
from src.frame.dao.db_manager import db
from src.frame.services import resource_pool
from src.frame.dto.driver_config import DriverConfigFormatter, DriverConfig
from src.frame.task import Task
from src.frame.task_scheduler import TaskScheduler
from src.frame.services.user_import_service import UserDataChanged, account_digest, check_before_start
from src.utils import basic


from src.frame.services import local_feedback


class TaskBatchExecutor(QThread):
    # 所有任务完成的信号
    one_task_batch_finished = pyqtSignal(int, str)
    all_task_batch_finished = pyqtSignal(int, list, set)

    def __init__(self, task_batches_config: List[dict], logger):
        super().__init__()
        # 获取所有的批次号
        self.logger = logger  # 日志
        self.batch_nos = [task_batch_config.get("batch_info").get("batch_no") for task_batch_config in
                          task_batches_config]
        self.task_batches_config: List[dict] = task_batches_config  # 任务批次配置
        self.action_id = task_batches_config[0].get("batch_info").get("action_id")  # 动作ID，每次执行唯一
        self.task_scheduler = TaskScheduler(logger)  # 任务调度器
        self.db = getattr(task_batches_config[0].get("remote_run"), "database", db)  # 数据库管理器
        from src.frame.services.local_schedule import attach
        self.dispatches = attach(task_batches_config, self.db)
        self._writers = {}
        self.replay_queues = {}
        self._unfinished_batches = set(self.batch_nos)
        self.releases = {number: BatchRelease() for number in self.batch_nos}
        self.web_driver_manager_holder: Dict[str, WebDriverManager] = {}

    def run(self):
        asyncio.run(self._run_batches())

    async def _run_batches(self):
        # 同一提交顺序运行；正常关闭完成后再允许下一批使用相同的浏览器配置。
        execution_slot = asyncio.Lock()
        await asyncio.gather(*(self._supervise_batch(config, execution_slot)
                               for config in self.task_batches_config))

    def _notify_batch_finished(self, number):
        if number in self._unfinished_batches:
            self._unfinished_batches.remove(number)
            self.one_task_batch_finished.emit(self.action_id, number)
            if not self._unfinished_batches:
                self.all_task_batch_finished.emit(self.action_id, self.batch_nos, set(self.web_driver_manager_holder))

    async def _supervise_batch(self, config, execution_slot):
        number = config["batch_info"]["batch_no"]
        release = self.releases[number]
        managed = config.get("remote_run") or config.get("local_run")
        with license_gate.track(release, managed, config.get("license_generation")):
            await self._execute_and_cleanup(config, execution_slot, release, number)

    async def _execute_and_cleanup(self, config, execution_slot, release, number):
        async with AsyncExitStack() as slot_owner:
            status = 2
            try:
                await release.execute(self._run_with_feedback(config, execution_slot, slot_owner))
            except asyncio.CancelledError:
                status = 3
                self.logger.info(f"批次 {number} 已取消" if license_gate.allowed() else
                                 f"批次 {number} 授权中断，请核对执行结果后手动启动")
            except UserDataChanged as exc:
                status = 0
                self.logger.error(f"批次 {number} 未开始执行：{exc}")
            except Exception:
                self.logger.exception(f"批次 {number} 执行异常")

            step = self.dispatches.get(number)
            if step:
                step.finish(status)
            try:
                if config.get("roster_rows") and status == 0:
                    from src.frame.services.batch_roster import cancel_unstarted
                    cancel_unstarted(self.db, config)
                else:
                    self.db.task_batch_dao.update_status(number, status)
            except Exception:
                self.logger.exception(f"批次 {number} 状态更新失败")

            manager = self.web_driver_manager_holder.get(number)
            if manager is not None:
                keep_browser = not config["task_tmpl"].get("is_quit_browser_when_finished", True)
                remote = config.get("remote_run")
                if keep_browser and manager.user_driver_map and remote and remote.allowed() and status != 3:
                    contexts = [v["context"] for v in manager.user_driver_map.values()]
                    if any(c.pages for c in contexts):
                        remote.hold(status == 2 and bool(getattr(remote, "user_success", False)))
                        while remote.allowed() and any(c.pages for c in contexts):
                            await asyncio.sleep(.5)
                    self._notify_batch_finished(number)
                elif not remote and status == 2 and keep_browser and manager.user_driver_map:
                    await slot_owner.aclose()
                    self._notify_batch_finished(number)
                    await release.wait_for_request()
                while True:
                    try:
                        await asyncio.wait_for(manager.close(), timeout=self.CLOSE_TIMEOUT)
                        break
                    except Exception as exc:
                        reason = "浏览器关闭超时" if isinstance(exc, TimeoutError) else str(exc)
                        self.logger.exception(f"批次 {number} 清理失败：{reason}")
                        await slot_owner.aclose()
                        self._notify_batch_finished(number)
                        release.report_failure(RuntimeError(reason))
                        await release.wait_for_request()
                del self.web_driver_manager_holder[number]
        self._notify_batch_finished(number)
        resource_pool.finish(number)
        release.finish()
        remote = config.get("remote_run")
        if remote:
            remote.finish(status == 2 and bool(getattr(remote, "user_success", False)))
        local = config.get("local_run")
        if local:
            local.finish(status == 2)

    CLOSE_TIMEOUT = 10

    async def _run_with_feedback(self, config, execution_slot, slot_owner):
        # 同时提交的批次仍可能在排队或保留窗口，写入器按批次隔离。
        if config.get("remote_run") or not config["batch_info"].get("action_id"):
            return await self._run_batch(config, execution_slot, slot_owner)
        writer = local_feedback.FeedbackWriter(self.db, self.logger)
        stopped = asyncio.Event()
        pending = asyncio.create_task(writer.run(stopped))
        self._writers[config["batch_info"]["batch_no"]] = writer
        try:
            return await self._run_batch(config, execution_slot, slot_owner)
        finally:
            stopped.set()
            await pending
            self._writers.pop(config["batch_info"]["batch_no"], None)

    async def _run_batch(self, config, execution_slot, slot_owner):
        step = config.get("dispatch")
        if not config.get("group_no"):
            await slot_owner.enter_async_context(execution_slot)
        await license_gate.checkpoint()
        info = config["batch_info"]
        number = info["batch_no"]
        manager = WebDriverManager(self.logger)
        self.web_driver_manager_holder[number] = manager
        remote = config.get("remote_run")
        if remote:
            manager.remote_identity = getattr(remote, "browser_identity", None)
            manager.temporary_profile = remote.assignment.get("login_method") != "账号密码"
        users = []
        if remote:
            if not remote.allowed():
                raise asyncio.CancelledError()
            users = remote.manager.get_users()
            calls = [(self.execute_single_user_task, (remote.manager, users[0], config, self.logger))]
            self.db.task_batch_dao.update_by_batch_no(number, {"total_user": 1, "execute_status": 1})
        else:
            # 预留时不持有浏览器。凑齐后重读原表，防止排队期间名单变化。
            accounts = list(config.get("roster_rows", {}))
            if not accounts and info["user_mode"] == 2:
                accounts = [u["username"] for u in info["user_info"]]
            if not info["user_mode"]:
                accounts = [None]
            while True:
                if step and accounts:
                    await step.acquire(accounts)
                if info["user_mode"] in (1, 2):
                    expected = config.get("user_range_signature")
                    if info["user_mode"] == 1 and expected:
                        check_before_start(info["user_info"], expected)
                    users, user_manager = self._format_user_info(info["user_mode"], info["user_info"])
                    if info["user_mode"] == 1 and expected and account_digest(u[0] for u in users) != expected:
                        raise UserDataChanged("Excel 用户范围已变化，请重新确认批次")
                    if step and not accounts:
                        accounts = [u[0] for u in users]
                        if not accounts:
                            raise UserDataChanged("没有有效账号")
                        continue
                    calls = [(self.execute_single_user_task, (user_manager, user, config, self.logger))
                             for user in users if user]
                else:
                    calls = [(self.execute_no_user_task, (config, self.logger))]
                await license_gate.checkpoint()
                if not step or step.begin():
                    break
            if not info["user_mode"]:
                self.db.task_batch_dao.update_status(number, 1)
            elif not config.get("roster_rows"):
                self.db.task_batch_dao.update_by_batch_no(number, {"total_user": len(calls), "execute_status": 1})

        def record_result(account, success):
            if config.get("roster_rows"):
                from src.frame.services.batch_roster import finish_row
                row = config["roster_rows"][account]
                finish_row(self.db, info, row, success, config.get("task_ids", {}).get(row),
                           stopped=account in config.get("stopped_accounts", set()))
            elif success:
                self.db.task_batch_dao.add_one_success_user(number)
            else:
                self.db.task_batch_dao.add_one_fail_user(number)

        launch_lock = asyncio.Lock()

        async def run_user(func, args, ticket=None):
            if remote:
                await remote.gate()
            qt_logger.set_batch(number, info.get("action_id", ""), getattr(remote, "diagnostic_scope", ""))
            account = args[1][0] if len(args) == 4 else None
            auto_close = config["task_tmpl"].get("is_quit_browser_when_finished", True)
            try:
                if step and not ticket:
                    # A live reduction can suspend a batch between two logins.
                    # Resume in the original order and never burst after the wait.
                    async with launch_lock:
                        while not ticket:
                            delay = (step.last_login or 0) - time.monotonic()
                            if delay > 0:
                                await asyncio.sleep(delay)
                            ticket = resource_pool.reserve(number, account, False)
                            if not ticket:
                                step.message = ("等待设备名额释放" if auto_close else
                                                "等待名额，保留的浏览器仍占名额，可调高设备容量")
                                await asyncio.sleep(.2)
                else:
                    ticket = ticket or resource_pool.reserve(number, account, bool(remote))
                while not ticket:
                    if remote:
                        if not remote.allowed():
                            raise asyncio.CancelledError()
                        await remote.gate()
                    elif not auto_close:
                        raise RuntimeError("账号或浏览器容量被占用，请释放后重试")
                    await asyncio.sleep(.2)
                    ticket = resource_pool.reserve(number, account, bool(remote))
                if step:
                    step.last_login = time.monotonic() + self.get_login_interval(config)
                await license_gate.checkpoint(remote or config.get("local_run"))
                username, success = await func(*args)
                license_gate.check_stop()
            except Exception:
                if step:
                    step.entered(account, failed=True)
                if ticket and (auto_close or account not in manager.user_driver_map):
                    resource_pool.release(ticket)
                record_result(account, False)
                raise
            if step:
                step.entered(account, failed=not success)
            record_result(account, success)
            if remote:
                remote.user_success = success
            stopped = account in config.get("stopped_accounts", set())
            if stopped:
                config["stopped_accounts"].discard(account)
            if step and (account in step.failed or stopped) and username not in manager.user_driver_map:
                resource_pool.release(ticket)
            elif auto_close or (step and account in step.failed) or stopped:
                try:
                    await self.web_driver_manager_holder[number].remove_user_driver(number, username)
                    resource_pool.release(ticket)
                except Exception:
                    if remote:
                        remote.stop()
                    raise

        scheduler = CoroutineScheduler(number)
        original = scheduler.add_tasks_with_interval(
            [(run_user, (func, args), {}) for func, args in calls],
            interval=self.get_login_interval(config),
            callback=self._log_task_error,
        )

        if not step or remote or not config.get("roster_rows"):
            await original
            return

        from src.frame.services.account_replay import ReplayQueue
        accounts = {row: name for name, row in config["roster_rows"].items()}

        def prepare(row, account):
            # Read credentials from the selected row, never cache a password for replay.
            selected = dict(info["user_info"], selected_rows=[row])
            people, users = self._format_user_info(1, selected)
            if len(people) != 1 or people[0][0] != account:
                raise UserDataChanged("账号与原表不符")
            return self.execute_single_user_task, (users, people[0], config, self.logger)

        queue = self.replay_queues[number] = ReplayQueue()
        try:
            await queue.supervise(original, database=self.db, batch=info, accounts=accounts,
                                  dispatch=step, prepare=prepare, execute=run_user, logger=self.logger)
        finally:
            self.replay_queues.pop(number, None)

    def _log_task_error(self, task_id, status, result, exc, args, kwargs):
        if status == "failed":
            self.logger.error(f"任务 {task_id} 执行异常：{exc}")

    def get_login_interval(self, task_batch_config):
        # 获取登录间隔
        global_login_interval = int(
            task_batch_config.get("batch_info", {}).get("global_config", {}).get("default_login_interval", 8))
        task_login_interval = int(task_batch_config.get("task_tmpl", {}).get("login_interval", 0))
        return task_login_interval if task_login_interval is not None and task_login_interval > 0 else global_login_interval

    async def execute_single_user_task(self, user_manager,
                                       user_config: Tuple[str, str],
                                       task_batch_config: dict,
                                       logger):
        """执行单个用户任务（Driver外部创建+重登后从头执行）"""
        task_success = False
        task = None
        if not isinstance(user_config, Tuple) or len(user_config) < 2:
            self.logger.error(f"用户配置：user_config格式错误，必须为元组至少含2个元素，例：(用户名, 密码, )")
            return "", False
        username = user_config[0]
        batch_no = task_batch_config.get("batch_info", {}).get("batch_no")
        global_config = task_batch_config.get("batch_info", {}).get("global_config")
        try:
            # 设置日志显示的用户名
            qt_logger.set_current_user(basic.mask_username(username))
            # 创建浏览器驱动
            driver = await self._create_driver(username, batch_no, DriverConfigFormatter.format(global_config))
            # 创建任务
            task = Task(driver, user_config, task_batch_config, logger, user_manager)
            if task_batch_config.get("roster_rows"):
                row = task_batch_config["roster_rows"][username]
                task_batch_config.setdefault("task_ids", {})[row] = task.task_uuid
            # 提交任务
            info = task_batch_config["batch_info"]
            writer = self._writers.get(info["batch_no"])
            if writer:
                label = "无账号任务" if info.get("user_mode") == 0 else basic.mask_username(username)
                writer.start(task, info, label, task_batch_config.get("roster_rows", {}).get(username))
            if task_batch_config.get("dispatch"):
                task.on_local_entry = lambda: task_batch_config["dispatch"].entered(username)
            qt_logger.task_context.set(task.task_uuid)
            self.task_scheduler.submit_task(task)
            # 启动任务
            remote = task_batch_config.get("remote_run")
            if remote:
                await remote.gate()
                callback = getattr(remote, "on_launch", None)
                if callback:
                    callback(remote)
            task_success = await self.task_scheduler.start_task(task.task_uuid)
        except Exception as e:
            logger.exception(f"任务执行异常：")
        finally:
            record = getattr(task, "feedback_record", None)
            if record:
                stopped = asyncio.current_task().cancelling() or getattr(task, "_stop_requested", False)
                if stopped and task_batch_config.get("roster_rows"):
                    task_batch_config.setdefault("stopped_accounts", set()).add(username)
                record.finish("已停止" if stopped else "执行成功" if task_success else "执行失败")
            # 移除任务
            self.task_scheduler.remove_task(task)
            # TODO 此处需结合UI测试能否在线程中发送信号
            # 发送进度更新信号
            # self.progress_update_signal.emit(int((self.completed_task_count / self.total_task_count) * 100))
            # # 发送任务完成信号
            # self.user_task_finished_signal.emit(username, task_success)
        return username, task_success

    async def execute_no_user_task(self, task_batch_config: dict, logger):
        """执行单个用户任务（Driver外部创建+重登后从头执行）"""
        username = f"NO_USER_{shortuuid.ShortUUID().random(length=7)}"
        qt_logger.set_current_user(basic.mask_username(username))
        # 初始化变量
        task_success = False
        task = None
        try:
            batch_info = task_batch_config.get("batch_info", {})
            driver = await self._create_driver(username, batch_info.get("batch_no"),
                                               DriverConfigFormatter.format(batch_info.get("global_config")))
            task = Task(driver, (username, ''), task_batch_config, logger)
            info = task_batch_config["batch_info"]
            writer = self._writers.get(info["batch_no"])
            if writer:
                label = "无账号任务" if info.get("user_mode") == 0 else basic.mask_username(username)
                writer.start(task, info, label, task_batch_config.get("roster_rows", {}).get(username))
            if task_batch_config.get("dispatch"):
                task.on_local_entry = lambda: task_batch_config["dispatch"].entered(None)
            qt_logger.task_context.set(task.task_uuid)
            self.task_scheduler.submit_task(task)
            task_success = await self.task_scheduler.start_task(task.task_uuid)
        except Exception as e:
            logger.exception(f"任务执行异常：")
        finally:
            record = getattr(task, "feedback_record", None)
            if record:
                stopped = asyncio.current_task().cancelling() or getattr(task, "_stop_requested", False)
                if stopped and task_batch_config.get("roster_rows"):
                    task_batch_config.setdefault("stopped_accounts", set()).add(username)
                record.finish("已停止" if stopped else "执行成功" if task_success else "执行失败")
            # 移除任务
            self.task_scheduler.remove_task(task)
            # 更新任务进度
            # self.completed_task_count += 1
            # TODO 此处需结合UI测试能否在线程中发送信号
            # 发送进度更新信号，无用户模式只能逐个用户完成任务，所以任务进度为100%
            # self.progress_update_signal.emit(100)
            # # 发送任务完成信号
            # self.user_task_finished_signal.emit(username, task_success)
        return username, task_success

    async def _create_driver(self, username, batch_no, driver_config: DriverConfig):
        # 设置日志显示的用户名
        qt_logger.set_current_user(basic.mask_username(username))
        if driver_config.browser_type not in ("0", "1"):
            raise ParamError(f"不支持的浏览器类型：{driver_config.browser_type}")
        return await self.web_driver_manager_holder[batch_no].create_user_driver(username, batch_no, driver_config)

    def _format_user_info(self, user_mode, user_info):
        # 返回数据：([(用户名, 密码)], Optional[UserManager])
        # 用户信息。保存在excel中，或者保存在文本中
        if isinstance(user_info, str):
            user_info = json.loads(user_info)
        unfinished_users = []
        user_manager = None
        if user_mode == 1:
            user_manager = UserManager(UserInfoLocation(**user_info))
            unfinished_users = user_manager.get_users()
        elif user_mode == 2:
            # 文本模式下user_info的格式：[{"username": "xxx", "password": "xxx"}]
            for info in user_info:
                unfinished_users.append((info.get("username", ""), info.get("password", "")))
        elif user_mode == 0:
            pass
        # 过滤掉重复值
        unfinished_users = list(dict.fromkeys(unfinished_users))
        return unfinished_users, user_manager

    def terminate_task(self, batch_no: str = "", task_uuid: str = "", reason="手动强制停止"):
        """
        终止任务
        :param batch_no: 批次号
        :param task_uuid: 任务ID
        :param reason: 终止原因
        :return:
        """
        self.task_scheduler.terminate_task(batch_no, task_uuid, reason)

    def terminate_all(self):
        """
        终止所有任务
        :return:
        """
        self.task_scheduler.terminate_task()

    def pause_task(self, batch_no: str = "", task_uuid: str = "", reason=""):
        """
        暂停任务
        :param batch_no: 批次号
        :param task_uuid: 任务ID
        :param reason: 暂停原因
        :return:
        """
        self.task_scheduler.pause_task(batch_no, task_uuid, reason)

    def resume_task(self, batch_no: str = "", task_uuid: str = "", reason=""):
        """
        恢复任务
        :param batch_no: 批次号
        :param task_uuid: 任务ID
        :param reason: 恢复原因
        :return:
        """
        self.task_scheduler.resume_task(batch_no, task_uuid, reason)
