# 后台任务管理器（负责任务执行，通过信号与UI通信）
from concurrent.futures import wait
from threading import Lock
from typing import Dict, List

from PyQt5.QtCore import QObject, pyqtSignal

from src.frame.common.exceptions import BusinessException
from src.frame.dao.db_manager import db
from src.frame.task_batch_executor import TaskBatchExecutor


class TaskManager(QObject):
    # 定义信号（跨线程通信）
    log_signal = pyqtSignal(str)  # 日志信号
    user_task_finished_signal = pyqtSignal(str, bool)  # 单个用户任务完成信号
    all_task_finished_signal = pyqtSignal()  # 所有任务完成信号
    progress_update_signal = pyqtSignal(int)  # 进度更新信号

    def __init__(self, logger):
        super().__init__()
        self.is_running = False  # 任务运行状态，还有任务在运行时返回True，没有任务时返回False
        self.logger = logger  # 日志实例
        self.db = db  # 数据库管理器
        self._registry_lock = Lock()
        self._batch_releases = {}
        self._running_batches = set()
        self.task_batch_executors: Dict[int, TaskBatchExecutor] = {}  # 任务动作信息，key：批次号，value：任务执行器

    def load_config(self, task_batches: List[Dict]) -> List[Dict]:
        """
        加载任务模板配置和用户列表
        :param : [(任务批次配置, 全局配置), (任务批次配置, 全局配置)]
        任务批次配置：dict,
        key：
        batch_no：批次号
        batch_info：批次信息。tb_task_batch表的内容
        task_tmpl：任务模板。相关的tb_task_tmpl表的内容
        task_nodes：任务节点。相关的tb_node表的内容
        task_tmpl_config：任务模板配置。相关的tb_task_tmpl_config表的内容

        示例：[({"batch_no": "xxx", "batch_info": {}, "task_tmpl": {}, "task_nodes": {}, "task_tmpl_config": {}}),(...)]
        """
        task_batch_configs = []  # {批次号: 任务模板信息}
        # 按照优先级排序，值越小优先级越高，优先运行
        sorted_task_batches = sorted(task_batches, key=lambda x: x["priority"])

        for task_batch in sorted_task_batches:
            # 校验
            if task_batch.get("execute_status") != 0:
                self.logger.error(f"任务批次状态异常，跳过任务！任务批次ID：{task_batch.get('id')}")
                continue
            task_tmpl_id = task_batch.get("task_tmpl_id")
            task_tmpl = db.task_tmpl_dao.get_by_id(task_tmpl_id)
            if not task_tmpl:
                self.logger.error(
                    f"未找到任务模板，跳过任务！任务批次ID：{task_batch.get('id')}，任务模板ID：{task_tmpl_id}")
                continue
            if task_tmpl.get("status") == 0:
                self.logger.error(
                    f"任务模板未启用，跳过任务！任务模板ID：{task_batch.get('task_tmpl_id')}，任务模板ID：{task_tmpl_id}")
                continue

            # 批次号
            # batch_no = task_batch.get("batch_no")
            task_batch_configs.append((task_batch, task_tmpl))

        if not task_batch_configs:
            raise BusinessException("没有待运行任务批次！")

        try:
            # 任务批次配置信息
            # 元素内容{"batch_no": "", "batch_info": {}, "task_tmpl": {}, "task_nodes": {}, "task_tmpl_config": {}}
            task_batches_config = []
            # 按照任务值从小到大排序，值越小优先级越高，优先运行
            # task_tmpl_ids = sorted(self.task_tmpl_ids.keys(), key=lambda x: self.task_tmpl_ids[x])
            # task_tmpls = [self.db.task_tmpl_dao.get_by_id(task_tmpl_id) for task_tmpl_id in task_tmpl_ids]
            # 获取全局配置信息
            # datas = self.db.data_dict_dao.get_all()
            # global_config = {data.get("key"): data.get("value") for data in datas}

            # 加载模板配置信息
            for task_batch, task_tmpl in task_batch_configs:
                # 加入任务模板信息
                task_config = {"batch_no": task_batch.get("batch_no"), "batch_info": task_batch, "task_tmpl": task_tmpl}
                # task_config.update(task_tmpl)
                # 获取节点信息
                task_tmpl_id = task_tmpl.get("id")
                nodes = self.db.node_dao.get_by_task_tmpl_id(task_tmpl_id)
                if not nodes:
                    self.logger.error(f"未找到节点，任务模板ID：{task_tmpl_id}，未配置节点！")
                    continue
                task_config["task_nodes"] = nodes
                # 获取任务模板配置信息
                config = self.db.task_tmpl_config_dao.get_by_task_tmpl_id(task_tmpl_id)
                task_config["task_tmpl_config"] = config
                # task_batches_config.append((task_config, global_config))
                task_batches_config.append(task_config)

            if not task_batches_config:
                raise BusinessException("配置有误，请检查任务模板是否配置了节点！")
            return task_batches_config
        except Exception as e:
            self.logger.error(f"加载配置失败：{str(e)}")
            raise e

    def start_task(self, task_batches: List[Dict]):
        """
        启动批量任务（无阻塞线程池调度）
        每次提交并行执行
        若一次提交中含多个批次，则每个批次顺序执行
        :param task_batches: 任务批次信息 看tb_task_batch表
        """
        executor = TaskBatchExecutor(self.load_config(task_batches), self.logger)
        executor.one_task_batch_finished.connect(self.on_one_task_batch_finished)
        executor.finished.connect(self._on_executor_finished)
        with self._registry_lock:
            for number in executor.batch_nos:
                previous = self._batch_releases.get(number)
                if previous is not None and not previous.is_released:
                    raise BusinessException(f"批次 {number} 正在运行或仍有资源待释放")
            self.task_batch_executors[executor.action_id] = executor
            self._batch_releases.update(executor.releases)
            self._running_batches.update((executor.action_id, n) for n in executor.batch_nos)
            self.is_running = True
            executor.start()

    def free_resource(self, batch_nos: List[str]):
        """由界面的后台工作线程调用，一次投递所有请求后等待实际清理结果。"""
        with self._registry_lock:
            targets = list(dict.fromkeys(batch_nos or self._batch_releases))
            requests = {n: self._batch_releases[n].request() for n in targets if n in self._batch_releases}

        if not requests:
            return "所选批次当前没有待释放的资源。"
        done, _ = wait(requests.values(), timeout=TaskBatchExecutor.CLOSE_TIMEOUT + 5)
        errors = []
        for number, result in requests.items():
            if result not in done:
                errors.append(f"{number}：等待任务退出或浏览器关闭超时，可再次查看释放结果")
            elif result.exception() is not None:
                errors.append(f"{number}：{result.exception()}")
        if errors:
            raise BusinessException("\n".join(errors))
        return "所选批次资源已释放。"

    def add_to_scheduled_task(self, batch_nos: List[str]):
        """
        添加到计划任务
        :param batch_nos: 批次号列表
        :return:
        """
        try:
            self.db.scheduled_task_dao.add_from_task_batch(batch_nos)
        except Exception as e:
            raise BusinessException(str(e))
        return "添加计划任务成功！"

    def reset_status(self, batch_nos: List[str]):
        try:
            self.db.task_batch_dao.reset_status(batch_nos)
        except Exception as e:
            raise BusinessException(str(e))
        return "重置状态成功！"

    def _on_executor_finished(self):
        executor = self.sender()
        with self._registry_lock:
            self.task_batch_executors.pop(executor.action_id, None)
            for number, release in executor.releases.items():
                if self._batch_releases.get(number) is release:
                    del self._batch_releases[number]
                self._running_batches.discard((executor.action_id, number))
            self.is_running = bool(self._running_batches)

    def on_one_task_batch_finished(self, action_id: int, batch_no: str):
        with self._registry_lock:
            self._running_batches.discard((action_id, batch_no))
            self.is_running = bool(self._running_batches)

    def _executors_snapshot(self):
        with self._registry_lock:
            return list(self.task_batch_executors.values())

    def terminate_task(self, batch_no: str = "", task_uuid: str = "", reason="手动强制停止"):
        """
        终止任务
        :param batch_no: 批次号
        :param task_uuid: 任务ID
        :param reason: 终止原因
        :return:
        """
        for executor in self._executors_snapshot():
            executor.terminate_task(batch_no, task_uuid, reason)

    def terminate_all(self):
        """
        终止所有任务
        :return:
        """
        for executor in self._executors_snapshot():
            executor.terminate_all()

    # def update_progress(self):
    #     self.running_status_signal.emit(self.is_running)

    def pause_task(self, batch_no: str = "", task_uuid: str = "", reason: str = ""):
        """
        暂停任务
        :param batch_no: 批次号
        :param task_uuid: 任务ID
        :param reason: 暂停原因
        :return:
        """
        for executor in self._executors_snapshot():
            executor.pause_task(batch_no, task_uuid, reason)

    def resume_task(self, batch_no: str = "", task_uuid: str = "", reason: str = ""):
        """
        恢复任务
        :param batch_no: 批次号
        :param task_uuid: 任务ID
        :param reason: 恢复原因
        :return:
        """
        for executor in self._executors_snapshot():
            executor.pause_task(batch_no, task_uuid, reason)
