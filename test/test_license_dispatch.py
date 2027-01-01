import asyncio

import pytest

from src.frame.common.batch_release import BatchRelease
from src.frame.services.license_gate import LicenseGate


def test_single_cutoff_and_renewal():
    now = [0]
    guard = LicenseGate(lambda: now[0])
    guard.update(100)
    now[0] = 100
    assert guard.state() == "closing"
    now[0] = 399
    guard.update(500)
    now[0] = 400
    assert guard.allowed()
    now[0] = 800
    assert guard.state() == "stopped"
    guard.update(900)
    guard.update(900, revoked=True)
    assert guard.state() == "stopped"


@pytest.mark.parametrize("unbind", [False, True])
def test_cancel_all_including_pending(unbind):
    async def scenario():
        now = [10]
        guard = LicenseGate(lambda: now[0])
        guard.update(10)
        events = []
        started = asyncio.Event()

        async def run(waiting):
            if waiting:
                await guard.checkpoint()
                events.append("started too late")
            started.set()
            try:
                await asyncio.sleep(600)
            finally:
                events.append("closed")

        async def execute(waiting):
            release = BatchRelease()
            with guard.track(release):
                await release.execute(run(waiting))

        workers = [asyncio.create_task(execute(i >= 5)) for i in range(80)]
        await started.wait()
        await asyncio.sleep(0)
        assert not events
        if unbind:
            guard.update(10, revoked=True)
        else:
            now[0] = 310
            guard.update(500)  # 截止后到达的续费不能复活上一轮
        replies = await asyncio.gather(*workers, return_exceptions=True)
        assert all(isinstance(r, asyncio.CancelledError) for r in replies)
        assert events == ["closed"] * 5
        assert not guard.running
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_old_worker_never_starts_after_reactivation():
    guard = LicenseGate()
    generation = guard.require()
    guard.update(0, revoked=True)
    guard.update(guard.clock() + 3600)
    started = []

    async def run():
        started.append(True)

    release = BatchRelease()
    with guard.track(release, generation=generation), pytest.raises(asyncio.CancelledError):
        asyncio.run(release.execute(run()))
    assert not started


def test_late_blocking_call_cannot_start_next_step():
    import threading
    guard = LicenseGate()
    guard.update(guard.clock() + 3600)
    release = BatchRelease()
    entered, resume = threading.Event(), threading.Event()
    actions = []

    async def blocked():
        entered.set()
        assert resume.wait(5)  # 同步调用仍在栈上，不能假定取消已完成
        guard.check_stop()
        actions.append("next")

    async def execute():
        with guard.track(release):
            with pytest.raises(asyncio.CancelledError):
                await release.execute(blocked())

    def stop():
        assert entered.wait(5)
        guard.update(0, revoked=True)
        resume.set()

    worker = threading.Thread(target=stop)
    worker.start()
    asyncio.run(execute())
    worker.join(5)
    assert not actions and not guard.running


def test_deadline_timer_does_not_depend_on_ui():
    async def scenario():
        guard = LicenseGate()
        release = BatchRelease()
        guard.update(guard.clock() - 299.8)
        with guard.track(release):
            guard.schedule_cutoff()
            with pytest.raises(asyncio.CancelledError):
                await release.execute(asyncio.sleep(20))
        assert guard.state() == "stopped"
    asyncio.run(asyncio.wait_for(scenario(), 3))


def test_separate_process_for_non_cooperative_fixture(tmp_path):
    # 后备方案可行性验证，只终止本测试创建的阻塞子进程。
    import subprocess
    import sys
    import time
    marker = tmp_path / "unreachable"
    program = ("import pathlib,sys,time; print('ready',flush=True); time.sleep(30); "
               "pathlib.Path(sys.argv[1]).touch()")
    with subprocess.Popen([sys.executable, "-I", "-c", program, str(marker)],
                          stdout=subprocess.PIPE, text=True) as child:
        try:
            assert child.stdout.readline().strip() == "ready"
            started = time.monotonic()
            child.terminate()
            assert child.wait(5) != 0
            assert time.monotonic() - started < 5 and not marker.exists()
        finally:
            if child.poll() is None:
                child.terminate()


def test_renewal_preserves_manual_pause():
    async def scenario():
        guard = LicenseGate()
        guard.update(guard.clock())
        ready = asyncio.Event()
        paused = asyncio.Event()

        class Run:
            async def gate(self):
                ready.set()
                await paused.wait()

        job = asyncio.create_task(guard.checkpoint(Run()))
        await asyncio.sleep(0)
        guard.update(guard.clock() + 20)
        await ready.wait()
        assert not job.done()
        paused.set()
        await job
    asyncio.run(asyncio.wait_for(scenario(), 3))
