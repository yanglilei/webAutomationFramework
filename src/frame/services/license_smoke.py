"""仅由隔离发布自检调用。模拟本机和签发服务，不接触真实授权。"""
import asyncio
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.frame.common.batch_release import BatchRelease
from src.frame.common.exceptions import BusinessException
from src.frame.common.license_client import LicenseClient, DeviceStore, canonical, encode
from src.frame.services.license_gate import gate


def check_client(temp, manager, batch_id):
    gate.update(0, "未激活", revoked=True)
    try:
        manager.start_ids([batch_id])
    except BusinessException:
        pass
    else:
        raise RuntimeError("客户版未激活时允许启动")
    signer = Ed25519PrivateKey.generate()

    class Response:
        status_code = 200

        def __init__(self, request):
            self.request = request

        def json(self):
            now = int(time.time())
            payload = dict(product="xgs", device="0"*64, public_key=self.request["public_key"],
                           nonce=self.request["nonce"], binding_id=1, server_time=now, version=1,
                           status="active", license="smoke", expires_at=now+3600, offline_until=now+3600)
            return dict(receipt=payload, signature=encode(signer.sign(canonical(payload))))

    def mock_post(url, **kwargs):
        return Response(kwargs["json"])

    args = ("https://smoke.invalid", encode(signer.public_key().public_bytes_raw()),
            "0"*64, DeviceStore(temp), mock_post)
    # 使用独立实例走真实 Qt 信号、后台线程和 Windows 凭据存储。
    from PyQt5.QtWidgets import QApplication
    from src.frame.common.activate_manager import ActivationManager

    def settle(controller):
        until = time.monotonic() + 10
        while controller.busy and time.monotonic() < until:
            QApplication.processEvents()
            time.sleep(.01)
        if controller.busy:
            raise RuntimeError("模拟授权校验超时")

    controller = ActivationManager.__wrapped__(is_need_verify=True)
    try:
        controller.client = LicenseClient.open_device(*args[:3], temp, post=mock_post)
        QApplication.processEvents()
        settle(controller)
        if controller.is_activate():
            raise RuntimeError("未激活时授权状态错误")
        controller.activate("0"*32)
        settle(controller)
        if not controller.is_activate():
            raise RuntimeError("模拟首次激活失败")
        client = LicenseClient(*args)
        controller.client = client
        controller.refresh()
        settle(controller)
        if not controller.is_activate() or not client.cached():
            raise RuntimeError("重启回执检查失败")
    finally:
        controller.timer.stop()
        controller.deleteLater()


async def check_cutoff():
    """可选的真实时钟测试，使用生产执行器的取消机制和模拟账号。"""
    started, closed = [], []
    releases = [BatchRelease() for _ in range(8)]

    async def user(i):
        await gate.checkpoint()
        started.append(i)
        try:
            await asyncio.sleep(360)
        finally:
            closed.append(i)

    async def execute(i):
        with gate.track(releases[i]):
            await releases[i].execute(user(i))

    tasks = [asyncio.create_task(execute(i)) for i in range(2)]
    while len(started) < 2:
        await asyncio.sleep(.01)
    start = time.monotonic()
    gate.update(start)
    gate.schedule_cutoff()
    tasks.extend(asyncio.create_task(execute(i)) for i in range(2, 8))
    while gate.state() == "closing":
        await asyncio.sleep(.1)
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 10)
    elapsed = time.monotonic() - start
    if len(started) != 2 or len(closed) != 2 or gate.running or not 300 <= elapsed < 305:
        raise RuntimeError("收尾时间或释放结果异常")
    return dict(seconds=round(elapsed, 2), started=len(started), closed=len(closed), queued=6)
