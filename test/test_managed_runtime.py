import base64
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from src.frame.services import resource_pool, template_package as wire
from src.frame.services.crm_components import ComponentCache
from src.utils.sys_path_utils import SysPathUtils


def test_local_and_managed_slots(monkeypatch):
    monkeypatch.setattr(resource_pool, "capacity", 2)
    ticket = resource_pool.reserve("local", "fixture", False)
    try:
        assert ticket and not resource_pool.reserve("managed", "fixture", True)
        assert resource_pool.reserve("managed", "other", True)
        assert not resource_pool.reserve("extra", None, False)
        assert resource_pool.snapshot() == (1, [wire.sha(b"fixture")])
    finally:
        resource_pool.release(ticket)
        resource_pool.finish("managed")
    assert resource_pool.snapshot() == (0, [])


def test_component_scope_and_tamper(tmp_path, monkeypatch):
    monkeypatch.setattr(SysPathUtils, "get_root_dir", classmethod(lambda cls: str(tmp_path)))
    key = Ed25519PrivateKey.generate()
    profile = dict(device_id=5, installation_id="test", delivery_key=base64.b64encode(
        key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode())
    cache = ComponentCache()
    raw = b"# harmless fixture"
    current = dict(task_id=7, attempt_id=10, template=dict(key="t", revision="a"))
    def command(i, mode):
        spec = dict(protocol="crm-component-v1", device=5, installation="test", old="original",
                    key="t", revision="a", mode=mode, digest=wire.sha(raw), requires=[],
                    after_task=8, attempts=[10] if mode=="hot" else [], nonce=str(i))
        return dict(instruction=spec, id=i, signature=base64.b64encode(key.sign(wire.canonical(spec))),
                    source=base64.b64encode(raw))
    cache.store(command(1,"cache"), profile)
    assert not cache.select(current,"original")
    cache.store(command(2,"new"), profile)
    assert not cache.select(current,"original")
    assert cache.select(dict(current,task_id=9),"original")["id"]==2
    cache.store(command(3,"hot"), profile)
    assert cache.select(current,"original")["id"]==3
    assert not cache.select(dict(current,attempt_id=11),"original")
    with pytest.raises(ValueError):
        cache.store(dict(command(4,"hot"),source=base64.b64encode(b"changed")), profile)
    with pytest.raises(ValueError):
        cache.store(command(5,"hot"),dict(profile,device_id=4))


def test_safe_swap_and_fallback(monkeypatch):
    from src.frame.task import Task
    from queue import SimpleQueue
    cache = SimpleNamespace(results=SimpleQueue(), select=lambda *_:dict(id=8, nonce="r", path="unused",digest="new"))
    remote = SimpleNamespace(components=cache, component_hashes={1:"old"},assignment={"attempt_id":7})
    task = Task.__new__(Task)
    task.task_config = {"remote_run":remote}
    task._crm_checked = {}
    task._stop_requested = task.pause_requested = False
    task.component_manager = SimpleNamespace(reviewed_version=lambda *_: SimpleNamespace(digest="new",node_class=SimpleNamespace))
    old = SimpleNamespace(node_id=1,node_config={})
    task.create_node_instance = lambda *a,**k: SimpleNamespace(node_id=1)
    task._active_node = old
    task.pause_requested = True
    assert not task.prepare_hot_reload(old)
    task.pause_requested = False
    assert task.prepare_hot_reload(old)
    assert task._prepared_reload[1]._crm_release["id"] == 8
    remote.component_hashes[1] = "old"
    def fail(*args,**kwargs):
        raise RuntimeError()
    task.create_node_instance = fail
    assert not task.prepare_hot_reload(old)
    assert remote.component_hashes[1] == "old"
    assert cache.results.get_nowait()["state"]=="failed"


def test_retained_browser_conflict_counts_failure(monkeypatch):
    import asyncio
    from contextlib import AsyncExitStack
    from unittest.mock import Mock
    from src.frame import task_batch_executor as worker

    async def run(calls, **kwargs):
        func, args, _ = calls[0]
        await func(*args)

    async def exercise():
        config = dict(batch_info=dict(batch_no="local", user_mode=0),
                      task_tmpl=dict(is_quit_browser_when_finished=False))
        executor = worker.TaskBatchExecutor([config], Mock())
        executor.db = Mock()
        async with AsyncExitStack() as stack:
            with pytest.raises(RuntimeError, match="容量被占用"):
                await executor._run_batch(config, asyncio.Lock(), stack)
        executor.db.task_batch_dao.add_one_fail_user.assert_called_once_with("local")
        executor.db.task_batch_dao.add_one_success_user.assert_not_called()

    monkeypatch.setattr(worker, "WebDriverManager", Mock())
    monkeypatch.setattr(worker, "CoroutineScheduler", lambda _: SimpleNamespace(add_tasks_with_interval=run))
    monkeypatch.setattr(resource_pool, "capacity", 1)
    ticket = resource_pool.reserve("other", "fixture", True)
    try:
        asyncio.run(exercise())
        assert not resource_pool.reserve("extra", None, False)
    finally:
        resource_pool.release(ticket)
