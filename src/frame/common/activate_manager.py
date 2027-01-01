"""客户版授权。网络和设备密钥操作在后台串行执行，界面线程统一处理状态。"""
import re
import threading
import time
from datetime import datetime, timezone, timedelta

import requests
from PyQt5.QtCore import QObject, QTimer, pyqtSignal

from src.frame.common import constants
from src.frame.common.constants import ActivateStatus
from src.frame.common.decorator.singleton import singleton
from src.frame.common.license_client import Denied, LicenseClient, machine_id
from src.frame.services.license_gate import gate
from src.utils.sys_path_utils import SysPathUtils


def local_date(stamp):
    return datetime.fromtimestamp(stamp, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


@singleton
class ActivationManager(QObject):
    activation_status_changed = pyqtSignal(bool, str)
    completed = pyqtSignal(object)

    def __init__(self, parent=None, app_name="", is_need_verify=None):
        super().__init__(parent)
        self.is_need_verify = constants.IS_NEED_ACTIVATION if is_need_verify is None else is_need_verify
        self.activate_status = ActivateStatus.NOT_ACTIVATED
        self.client = None
        self.payload = None
        self.busy = False
        self.notice = "等待联网验证"
        self.next_check = 0
        self.previous = None
        self.timer = QTimer(self)
        if self.is_need_verify:
            gate.update(0, "未激活", revoked=True)
            self.completed.connect(self._apply)
            self.timer.timeout.connect(lambda: self.update_remaining_time(False))
            self.timer.start(1000)
            QTimer.singleShot(0, self.refresh)

    def is_activate(self):
        return not self.is_need_verify or (self.activate_status == ActivateStatus.ACTIVATED and gate.allowed())

    def activate(self, code):
        code = code.strip().upper()
        if not re.fullmatch("[A-F0-9]{32}", code):
            self.notice = "请填写完整的 32 位一次性激活码"
            self.render()
            return
        self.refresh(code)

    def refresh(self, code=""):
        if not self.is_need_verify or self.busy:
            return
        self.busy = True
        self.render()
        threading.Thread(target=self._fetch, args=(code,), daemon=True).start()

    def _fetch(self, code):
        result = None
        try:
            if self.client is None:
                self.client = LicenseClient.open_device(
                    constants.LICENSE_URL, constants.LICENSE_PUBLIC_KEY, machine_id(),
                    SysPathUtils.get_data_file_dir(), activating=bool(code),
                    environment=constants.LICENSE_ENV)
            client = self.client
            try:
                payload = client.sync(code)
                message = "联网校验成功"
                online = True
            except (requests.ConnectionError, requests.Timeout):
                payload = client.cached()
                if not payload:
                    raise Denied("无法连接授权服务，请检查网络后重试")
                message = "暂时离线，等待重新联网"
                online = False
            left = client.seconds_left(payload)
            result = (payload, time.monotonic() + left, message, online)
        except Denied as exc:
            result = (None, 0, str(exc), False)
        except Exception:
            result = (None, 0, "授权凭据或回执异常，请重新联网验证或联系管理员", False)
        try:
            self.completed.emit(result)
        except RuntimeError:
            pass  # 主窗口已关闭

    def _apply(self, result):
        payload, deadline, message, online = result
        self.busy = False
        now = time.monotonic()
        self.next_check = now + (300 if online and payload["status"] == "active" else 30)
        self.notice = message
        if not payload:
            self.payload = None
            gate.update(0, "未通过验证", revoked=True)
            if self.client and not self.client.data.get("binding_id"):
                self.next_check = float("inf")
        elif payload["status"] == "revoked":
            self.payload = payload
            self.notice = "管理员已解绑本机，请联系管理员重新发码"
            self.next_check = float("inf")
            gate.update(0, "本机已解绑", revoked=True)
        else:
            if not online and self.payload and gate.deadline is not None:
                deadline = min(deadline, gate.deadline)
            self.payload = payload
            reason = "授权到期" if payload["expires_at"] <= payload["offline_until"] else "离线已满 24 小时"
            gate.update(deadline, reason)
        gate.schedule_cutoff()
        self.render()

    def update_remaining_time(self, force=True):
        if not self.is_need_verify:
            return
        if force:
            self.previous = None  # 新建页面需要立即同步当前状态
        now = time.monotonic()
        state = gate.state()
        if state == "active" and gate.deadline is not None and gate.deadline - now < 20:
            self.next_check = min(self.next_check, now + 5)
        if state == "closing":
            left = gate.deadline + 300 - now
            self.next_check = min(self.next_check, now + (2 if left < 15 else 10))
        if self.timer.isActive() and now >= self.next_check:
            self.refresh()
        self.render()

    def render(self):
        state = gate.state()
        active = state == "active" and self.payload is not None
        self.activate_status = ActivateStatus.ACTIVATED if active else ActivateStatus.NOT_ACTIVATED
        status = self.notice
        if active and self.payload:
            status = "有效至 " + local_date(self.payload["expires_at"])
        elif state == "closing":
            seconds = max(0, int(gate.deadline + 300 - time.monotonic()))
            status = f"{gate.reason}，{seconds // 60:02d}:{seconds % 60:02d} 后终止运行任务"
        elif self.payload and self.payload["status"] != "revoked":
            status = gate.reason + "，任务已停止，恢复授权后请手动启动"
        current = (active, status, self.notice, self.busy)
        if current != self.previous:
            self.previous = current
            self.activation_status_changed.emit(active, status)
