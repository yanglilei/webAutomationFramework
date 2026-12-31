"""3.0 本地调度，仅使用临时库和模拟名额。"""
import asyncio
import json
import time
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.frame.common.exceptions import BusinessException
from src.frame.dao.db_manager import db
from src.frame.services import local_schedule as schedule, resource_pool as pool
from src.frame.task_batch_executor import TaskBatchExecutor
from src.frame.task_manager import TaskManager
from test.test_batch_roster import setup, source, selection, preview, start, group, quick_app


@pytest.fixture(autouse=True)
def isolated_pool(monkeypatch):
    monkeypatch.setattr(pool, "capacity", 20)
    for key in ("_active", "_held", "_waiting"):
        monkeypatch.setattr(pool, key, {})
    monkeypatch.setattr(pool, "_committed", set())


def states():
    with db.get_db_connection() as conn:
        return {r["batch_id"]: dict(r) for r in conn.execute("SELECT * FROM tb_local_dispatch")}


async def until(condition):
    async def poll():
        while not condition():
            await asyncio.sleep(.01)
    await asyncio.wait_for(poll(), 4)


def submit(setup, source, count=6, size=2, policy="launch", gap=0):
    service, t, *_ = setup
    ids = service.save_excel(preview(t, selection(source, 2, count+1), size, policy=policy, gap=gap))
    configs = start(list(reversed(ids)))
    assert [c["batch_info"]["id"] for c in configs] == ids
    for cfg in configs:
        cfg["task_tmpl"]["login_interval"] = 0
        cfg["batch_info"]["global_config"]["default_login_interval"] = 0
    return ids, configs


def test_shared_capacity_and_atomic_conversion():
    pool.set_capacity(100)
    for i in range(60):
        assert pool.reserve("local", f"local-{i}", False)
    remote = [pool.reserve("crm", f"remote-{i}", True) for i in range(30)]
    people = [f"next-{i}" for i in range(20)]
    assert pool.request_batch("next", people) == 10
    assert not pool.commit_batch("next")
    assert pool.usage() == dict(local=60, remote=30, reserved=10, free=0)
    for ticket in remote[:10]:
        pool.release(ticket)
    assert not pool.reserve("crm", "extra", True)
    assert pool.commit_batch("next")
    assert pool.reserve("next", people[0], False)
    assert pool.usage() == dict(local=61, remote=20, reserved=19, free=0)
    assert pool.snapshot()[0] == 80
    pool.unreserve("next")
    assert pool.usage()["free"] == 19
    pool.finish("next")
    assert pool.usage()["free"] == 20


def test_device_receipts_replay_and_local_winner(setup, source, monkeypatch):
    from threading import Event
    from src.frame.services import crm_desktop as bridge
    monkeypatch.setattr(bridge.constants, "IS_NEED_ACTIVATION", False)
    ids, configs = submit(setup, source, count=4)
    manager = TaskManager(Mock())
    schedule.detect_interruption(db)
    sent = bridge.receipts(manager, "device", [])
    assert len(sent) == 2 and not bridge.receipts(manager, "other", [])
    assert bridge.receipts(manager, "device", []) == sent
    assert not bridge.receipts(manager, "device", sent)
    action = configs[0]["batch_info"]["action_id"]
    start(ids[:1], recover={ids[0]:action})
    commands = [dict(r, request_id="request") for r in sent]
    with patch.object(manager, "start_ids", side_effect=start) as launch:
        bridge.recover(manager, "other", commands, Event())
        bridge.recover(manager, "device", commands, Event())
        bridge.recover(manager, "device", commands, Event())
        launch.assert_called_once_with(ids[1:], recover={ids[1]:action}, recovery_request="request")
    results = bridge.receipts(manager, "device", sent)
    assert [r["state"] for r in results] == ["restored", "restored"]
    assert [r["request_id"] for r in results] == [None, "request"]
    assert not bridge.receipts(manager, "device", results)
    schedule.detect_interruption(db)
    again = bridge.receipts(manager, "device", [])
    assert len(again) == 2 and not {i["interruption"] for i in sent} & {i["interruption"] for i in again}
    with patch.object(manager, "start_ids") as launch:
        bridge.recover(manager, "device", commands, Event())
        launch.assert_not_called()


def test_failed_remote_recovery_is_not_success(setup, source, monkeypatch):
    from threading import Event
    from src.frame.services import crm_desktop as bridge
    monkeypatch.setattr(bridge.constants, "IS_NEED_ACTIVATION", False)
    ids, configs = submit(setup, source, count=2)
    manager = TaskManager(Mock())
    schedule.detect_interruption(db)
    item, = bridge.receipts(manager, "device", [])
    with patch("src.frame.task_batch_executor.TaskBatchExecutor", side_effect=RuntimeError):
        bridge.recover(manager, "device", [dict(item, request_id="request")], Event())
    report, = bridge.receipts(manager, "device", [item])
    assert report["state"] == "blocked" and states()[ids[0]]["state"] == "confirm"
    assert not bridge.receipts(manager, "device", [report])
    schedule.close_interruption(db, {ids[0]:configs[0]["batch_info"]["action_id"]})
    assert bridge.receipts(manager, "device", [report])[0]["state"] == "cancelled"

@pytest.mark.parametrize("keep", [False, True])
def test_whole_batch_waits_and_cancel_is_safe(setup, source, keep):
    ids, configs = submit(setup, source, count=20, size=20)
    config = configs[0]
    config["task_tmpl"]["is_quit_browser_when_finished"] = not keep
    executor = TaskBatchExecutor(configs, Mock())
    name = config["batch_no"]
    step = executor.dispatches[name]
    busy = pool.reserve("crm", "other", True)
    async def exercise():
        task = asyncio.create_task(executor._run_batches())
        await until(lambda: pool.usage()["reserved"] == 19)
        assert not executor.execute_single_user_task.called
        assert states()[ids[0]]["first_dispatch"] is None
        step.change("cancel", executor.releases[name])
        assert pool.usage()["reserved"] == 0
        pool.release(busy)
        await asyncio.wait_for(task, 3)
        assert not executor.execute_single_user_task.called
    with patch.object(executor, "execute_single_user_task", new_callable=AsyncMock):
        asyncio.run(exercise())
    assert states()[ids[0]]["state"] == "cancelled"
    assert group(ids[0])[0]["fail_user"] == 0


@pytest.mark.parametrize("policy", ["launch", "finish"])
def test_overlap_and_last_short_batch(setup, source, policy):
    ids, configs = submit(setup, source, count=5, policy=policy)
    executor = TaskBatchExecutor(configs, Mock())
    called = []
    gate = asyncio.Event()

    async def execute(manager, user, config, logger):
        called.append(user[0])
        config["dispatch"].entered(user[0])
        if config is configs[0]:
            await gate.wait()
        return user[0], True

    async def exercise():
        task = asyncio.create_task(executor._run_batches())
        await until(lambda: len(called) >= 2)
        if policy == "launch":
            await until(lambda: len(called) == 5)
            assert not gate.is_set()
        else:
            await asyncio.sleep(.35)
            assert len(called) == 2 and not pool.usage()["reserved"]
        gate.set()
        await asyncio.wait_for(task, 4)
    with patch.object(executor, "execute_single_user_task", side_effect=execute), \
            patch("src.frame.task_batch_executor.WebDriverManager", side_effect=lambda _: AsyncMock(user_driver_map={})):
        asyncio.run(exercise())
    assert called == [f"mock-{i}" for i in range(2, 7)]
    assert [b["success_user"] for b in group(ids[0])] == [2,2,1]
    assert pool.usage()["free"] == 20


def test_independent_clocks_and_pause_cancel(setup, source):
    ids, configs = submit(setup, source, gap=30)
    executor = TaskBatchExecutor(configs, Mock())
    first, second, third = executor.dispatches.values()
    first.count = 2
    first.entered("a")
    assert second.delay(time.monotonic()) is None
    first.entered("b", failed=True)
    at = first.ready_at
    first.entered("a")
    assert first.ready_at == at
    first.last_login = at + 40
    assert second.delay(at+5) == 35
    assert second.delay(at+5, include_login=False) == 25
    first.ready_at = first.last_login = time.monotonic()-50
    manager = TaskManager(Mock())
    manager.task_batch_executors[first.action] = executor
    first.state = "running"
    pool.set_capacity(2)
    ticket = pool.reserve("crm", "other", True)

    async def exercise():
        wait = asyncio.create_task(second.acquire(["x","y"]))
        await until(lambda: pool.usage()["reserved"] == 1)
        manager.schedule_command(second.number, second.action, "pause")
        assert first.state == "running" and second.state == third.state == "paused"
        assert pool.usage()["free"] == 1
        manager.schedule_command(second.number, second.action, "resume")
        await until(lambda: pool.usage()["reserved"] == 1)
        manager.schedule_command(second.number, second.action, "cancel")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(wait, 2)
        assert third.delay(time.monotonic()) == 0
        pool.release(ticket)
        await asyncio.wait_for(third.acquire(["c","d"]), 2)
        assert third.begin()
        with pytest.raises(BusinessException):
            manager.schedule_command(third.number, third.action, "cancel")
        assert third.state == "running"
    asyncio.run(exercise())


def test_interrupted_queue_recovery_requires_explicit_confirmation(setup, source):
    ids, configs = submit(setup, source, count=8)
    executor = TaskBatchExecutor(configs, Mock())
    first, second, third, fourth = executor.dispatches.values()
    assert pool.request_batch(first.number, ["mock-2", "mock-3"]) == 2
    assert pool.commit_batch(first.number) and first.begin()
    fourth.change("pause", executor.releases[fourth.number])
    pool.finish(first.number)
    schedule.detect_interruption(db)
    schedule.detect_interruption(db)
    assert [states()[i]["state"] for i in ids] == ["review","confirm","confirm","paused"]
    assert pool.usage()["free"] == 20
    assert db.task_batch_dao.local_page({"dispatch_state":"confirm"}, 1, 10)[1] == 1
    review, _ = db.task_batch_dao.local_page({"dispatch_state":"review"}, 1, 10)
    assert [r["id"] for r in review] == ids[:1]
    with pytest.raises(BusinessException):
        start(ids[:1], recover={ids[0]:first.action})
    actions = {bid:first.action for bid in ids[1:3]}
    with patch("src.frame.task_batch_executor.TaskBatchExecutor", side_effect=RuntimeError):
        with pytest.raises(RuntimeError):
            TaskManager(Mock()).start_ids(list(actions), recover=actions)
    assert [states()[i]["state"] for i in ids] == ["review","confirm","confirm","paused"]
    restored = start(list(reversed(actions)), recover=actions)
    assert [c["batch_info"]["id"] for c in restored] == ids[1:3]
    assert [states()[i]["state"] for i in ids] == ["review","queued","queued","paused"]
    with pytest.raises(BusinessException):
        start(list(actions), recover=actions)
    schedule.close_interruption(db, {ids[0]:first.action})
    assert group(ids[0])[0]["execute_status"] == 3
    assert pool.usage()["free"] == 20


def test_policy_hidden_for_single_and_persisted_for_multi(setup, source):
    service, t, *_ = setup
    single = service.save_excel(preview(t, selection(source, 2, 5), 5, policy="launch", gap=10))
    assert "policy" not in json.loads(group(single[0])[0]["plan"])
    ids, configs = submit(setup, source, gap=75)
    assert all(c["policy"] == "launch" and c["gap"] == 75 for c in configs)
    from src.ui.running_center.ui_task_batch import UITaskBatch
    app = quick_app()
    with patch.object(UITaskBatch, "first_load_data"):
        table = UITaskBatch(1)
    try:
        records = table.get_records({"batch_id":ids[0]}, 1, 10)
        table.render_table(True, "", records)
        table._set_row_selected(0, True)
        table._control_options()
        assert "取消本批" in [a.text() for a in table.control_menu.actions()]
        schedule.detect_interruption(db)
        table.render_table(True, "", table.get_records({"batch_id":ids[0]}, 1, 10))
        table._control_options()
        assert "确认恢复排队" in [a.text() for a in table.control_menu.actions()]
    finally:
        table.close()
        app.processEvents()


def test_second_window_cannot_initialize_database(tmp_path):
    from src.ui.ui_main_window import claim_workspace, watch_workspace
    from PyQt5.QtWidgets import QWidget
    app = quick_app()
    path = tmp_path / "instance.db"
    workspace = claim_workspace(path)
    window = QWidget()
    window.restore_window = Mock()
    timer = watch_workspace(workspace, window)
    try:
        assert claim_workspace(path) is None
        timer.timeout.emit()
        timer.timeout.emit()
        window.restore_window.assert_called_once()
        assert not path.exists()
    finally:
        timer.stop()
        workspace[0].unlock()
        window.close()
        app.processEvents()


def test_login_and_gap_controls(setup, source):
    from src.ui.config_center import ui_quick_create as ui
    from PyQt5.QtTest import QTest
    app = quick_app()
    with patch.object(ui, "ActivationManager"):
        page = ui.QuickCreatePage()
        def ready():
            for _ in range(300):
                if page.review:
                    return
                QTest.qWait(10)
            assert page.review
        try:
            page._select_file(source["workbook_addr"])
            ready()
            page.cells["start"].setText("2")
            page.cells["end"].setText("10")
            page.split.setChecked(True)
            page.size_per_batch.setValue(3)
            ready()
            assert not page.timing.isHidden()
            page.policy.setCurrentIndex(page.policy.findData("launch"))
            page.minutes.setValue(2)
            page.seconds.setValue(5)
            ready()
            assert (page.review.plan.gap, page.review.plan.policy) == (125, "launch")
            plan = page.review.plan
            page.split.setChecked(False)
            ready()
            assert page.timing.isHidden() and page.review.plan.gap == 0
            assert page.cells["start"].text() == "2"
            ids = setup[0].save_excel(plan)
            page._continue_creation()
            page.load_group(group(ids[0]), False)
            ready()
            assert page.minutes.value() == 2 and page.seconds.value() == 5
            assert page.policy.currentData() == "launch"
        finally:
            page.close()
            app.processEvents()


def test_recovery_never_refills_skipped_rows(setup, source):
    from src.frame.services.batch_roster import StartConflict
    service, t, *_ = setup
    occupied = service.save_excel(preview(t, selection(source, 2, 2)))
    ids = service.save_excel(preview(t, selection(source, 2, 5)))
    running = start(occupied)[0]
    with pytest.raises(StartConflict) as exc:
        start(ids)
    cfg = start(ids, confirmed=exc.value.conflicts)[0]
    db.task_batch_dao.update_status(running["batch_no"], 2)
    schedule.detect_interruption(db)
    restored = start(ids, recover={ids[0]:cfg["batch_info"]["action_id"]})[0]
    assert restored["batch_info"]["user_info"]["selected_rows"] == [3, 4, 5]
    assert group(ids[0])[0]["total_user"] == 3


def test_failed_launch_releases_slot_and_next_batch_runs(setup, source):
    ids, configs = submit(setup, source, count=3)
    for cfg in configs:
        cfg["task_tmpl"]["is_quit_browser_when_finished"] = False
    executor = TaskBatchExecutor(configs, Mock())
    visited = []

    async def execute(manager, user, config, logger):
        visited.append(user[0])
        if user[0] == "mock-2":
            return "", False
        config["dispatch"].entered(user[0])
        return user[0], True

    pool.set_capacity(2)
    with patch.object(executor, "execute_single_user_task", side_effect=execute), \
            patch("src.frame.task_batch_executor.WebDriverManager", side_effect=lambda _: AsyncMock(user_driver_map={})):
        asyncio.run(asyncio.wait_for(executor._run_batches(), 5))
    assert visited == ["mock-2","mock-3","mock-4"]
    assert [b["fail_user"] for b in group(ids[0])] == [1,0]
    assert pool.usage()["free"] == 2


def test_active_batch_stop_does_not_cancel_following_batches(setup, source):
    ids, configs = submit(setup, source, count=4, policy="finish")
    manager = TaskManager(Mock())
    executor = TaskBatchExecutor(configs, Mock())
    first, second = executor.dispatches.values()
    manager.task_batch_executors[first.action] = executor
    launched = []

    async def execute(_, user, config, logger):
        launched.append(user[0])
        config["dispatch"].entered(user[0])
        if config is configs[0]:
            await asyncio.sleep(60)
        return user[0], True

    async def exercise():
        task = asyncio.create_task(executor._run_batches())
        await until(lambda: len(launched) == 2)
        await asyncio.to_thread(manager.schedule_command, first.number, first.action, "stop")
        await asyncio.wait_for(task, 4)

    with patch.object(executor, "execute_single_user_task", side_effect=execute), \
            patch("src.frame.task_batch_executor.WebDriverManager", side_effect=lambda _: AsyncMock(user_driver_map={})):
        asyncio.run(exercise())
    assert states()[first.bid]["state"] == "stopped"
    assert states()[second.bid]["state"] == "done"
    assert group(ids[0])[1]["success_user"] == 2
    assert pool.usage()["free"] == 20


def test_recovery_rechecks_excel_and_preserves_paused_and_cancelled(setup, source):
    from openpyxl import load_workbook
    ids, configs = submit(setup, source)
    executor = TaskBatchExecutor(configs, Mock())
    first, second, third = executor.dispatches.values()
    first.change("cancel", executor.releases[first.number])
    second.change("pause", executor.releases[second.number])
    schedule.detect_interruption(db)
    assert [states()[i]["state"] for i in ids] == ["cancelled", "paused", "confirm"]
    assert group(ids[0])[0]["execute_status"] == 3
    book = load_workbook(source["workbook_addr"])
    book.active["A6"] = "reordered"
    book.save(source["workbook_addr"])
    with pytest.raises(BusinessException):
        start(ids[2:], recover={third.bid:third.action})
    assert states()[third.bid]["state"] == "confirm"
    assert pool.usage()["free"] == 20


def test_device_capacity_survives_offline_edits(tmp_path):
    from src.frame.services.device_capacity import DeviceCapacity
    limit = DeviceCapacity(tmp_path, False)
    assert limit.state.value == 100
    limit.edit(24, limit.state, False)
    assert pool.capacity == DeviceCapacity(tmp_path, False).state.value == 24
    limit.receive(limit.state, dict(capacity=24, capacity_revision=1), paired=True)
    sent = limit.state
    limit.edit(40, sent, True)
    limit.receive(sent, dict(capacity=24, capacity_revision=1))
    pending = DeviceCapacity(tmp_path, True)
    assert pending.state.payload() == dict(value=40, revision=1)
    pending.receive(pending.state, dict(capacity=18, capacity_revision=3, capacity_conflict=True))
    assert pending.state.conflict and pool.capacity == 18
    with pytest.raises(ValueError):
        pending.edit(30, sent, True)
    pending.edit(18, pending.state, True)
    assert pending.state.payload() == dict(value=18, revision=3)
    pending.receive(pending.state, dict(capacity=18, capacity_revision=4))
    assert not pending.state.pending and not pending.state.conflict
    pending.receive(pending.state, dict(capacity=10, capacity_revision=5))
    assert DeviceCapacity(tmp_path, False).state.value == 10
    for bad in (0, 101, 1.5, False):
        with pytest.raises(ValueError):
            pending.edit(bad, pending.state, False)


def test_device_capacity_migration_and_inflight_change(tmp_path):
    from src.frame.services.device_capacity import DeviceCapacity
    limit = DeviceCapacity(tmp_path, True)
    assert limit.state.value == 1 and not limit.state.pending
    limit.receive(limit.state, dict(capacity=12))
    assert limit.legacy and pool.capacity == 12
    limit.receive(limit.state, dict(capacity=12, capacity_revision=0))
    limit.edit(37, limit.state, True)
    sent = limit.state
    limit.edit(42, sent, True)
    limit.receive(sent, dict(capacity=37, capacity_revision=1))
    assert pool.capacity == 42 and limit.state.payload() == dict(revision=1, value=42)
    with patch("pathlib.Path.replace", side_effect=OSError):
        with pytest.raises(OSError):
            limit.edit(60, limit.state, False)
    assert pool.capacity == 42


def test_device_capacity_recomputes_holds():
    pool.set_capacity(5)
    a = pool.reserve("local", "a", False)
    b = pool.reserve("crm", "b", True)
    assert pool.request_batch("waiting", ["c", "d", "e"]) == 3
    pool.set_capacity(1)
    assert pool.usage() == dict(local=1, remote=1, free=0, reserved=0)
    assert not pool.reserve("extra", "extra", True)
    pool.release(a)
    assert not pool.reserve("extra", "extra", True)
    pool.release(b)
    pool.set_capacity(3)
    assert pool.commit_batch("waiting")
    assert pool.usage()["reserved"] == 3


def test_live_reduction_pauses_between_logins(setup, source):
    ids, configs = submit(setup, source, count=3, size=3)
    configs[0]["task_tmpl"]["is_quit_browser_when_finished"] = True
    executor = TaskBatchExecutor(configs, Mock())
    gate = asyncio.Event()
    started = []

    async def execute(manager, user, config, logger):
        started.append(user[0])
        config["dispatch"].entered(user[0])
        if len(started) == 1:
            pool.set_capacity(1)
            await gate.wait()
        return user[0], True

    async def exercise():
        task = asyncio.create_task(executor._run_batches())
        await until(lambda: len(started) == 1)
        await asyncio.sleep(.3)
        assert started == ["mock-2"] and pool.usage()["reserved"] == 0
        assert pool.suspended_logins() == 2
        assert not pool.reserve("crm", "other", True)
        gate.set()
        await asyncio.wait_for(task, 4)

    with patch.object(executor, "execute_single_user_task", side_effect=execute), patch(
            "src.frame.task_batch_executor.WebDriverManager", side_effect=lambda _: AsyncMock(user_driver_map={})):
        asyncio.run(exercise())
    assert started == ["mock-2", "mock-3", "mock-4"]
    assert group(ids[0])[0]["success_user"] == 3


def test_capacity_rechecked_after_workbook_validation(setup, source):
    ids, configs = submit(setup, source, count=3, size=3)
    executor = TaskBatchExecutor(configs, Mock())
    step, = executor.dispatches.values()
    names = ["a", "b", "c"]
    asyncio.run(step.acquire(names))
    assert pool.usage()["reserved"] == 3
    pool.set_capacity(2)
    assert not step.begin()
    assert not pool.usage()["reserved"]
    assert states()[ids[0]]["first_dispatch"] is None
    pool.set_capacity(3)
    asyncio.run(step.acquire(names))
    assert step.begin()
    assert pool.reserve(step.number, "a", False)


def test_capacity_edited_while_pairing(tmp_path):
    from src.frame.services.device_capacity import DeviceCapacity
    limit = DeviceCapacity(tmp_path, False)
    sent = limit.state
    limit.edit(18, sent, False)
    limit.receive(sent, dict(capacity=100, capacity_revision=1), paired=True)
    assert limit.state.payload() == dict(value=18, revision=1)
    assert DeviceCapacity(tmp_path, True).state == limit.state
    standalone = DeviceCapacity(tmp_path, False)
    assert standalone.state.value == 18 and standalone.state.payload() is None
