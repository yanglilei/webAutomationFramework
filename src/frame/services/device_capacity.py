"""One persisted device limit. Only explicit local edits travel upstream."""
from dataclasses import asdict, dataclass, replace
import json
from pathlib import Path
from threading import RLock

from src.frame.services import resource_pool


@dataclass(frozen=True)
class Limit:
    value: int
    revision: int = -1
    pending: bool = False
    conflict: bool = False

    def __post_init__(self):
        if (type(self.value) is not int or not 1 <= self.value <= 100
                or type(self.revision) is not int or self.revision < -1
                or type(self.pending) is not bool or type(self.conflict) is not bool):
            raise ValueError("设备容量无效")

    def payload(self):
        if self.pending:
            return {"value": self.value, "revision": self.revision}
        return None


class DeviceCapacity:
    def __init__(self, directory, bound):
        self.path = Path(directory) / "device-capacity.json"
        self.lock = RLock()
        self.problem = ""
        self.legacy = False
        try:
            self.state = Limit(**json.loads(self.path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            # Upgraded devices must first learn their existing CRM setting.
            self.state = Limit(1 if bound else 100)
        except (ValueError, OSError, TypeError):
            self.problem = "容量文件读取失败，已临时限制为 1，请重新设置"
            self.state = Limit(1)
        if not bound:
            self.state = Limit(self.state.value)
        resource_pool.set_capacity(self.state.value)

    def _apply(self, state, *, local=False):
        if state == self.state and not self.problem:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(asdict(state)), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            if local:
                raise
            self.problem = "容量未能保存到本机，正在重试"
        else:
            self.problem = ""
        self.state = state
        resource_pool.set_capacity(state.value)

    def edit(self, value, expected, bound):
        with self.lock:
            if self.state != expected:
                raise ValueError("容量已更新，请核对最新数值后重新保存")
            # The binding acknowledgement can arrive before the Qt connection signal.
            linked = bound or self.state.revision >= 0
            self._apply(Limit(value, self.state.revision if linked else -1, linked), local=True)

    def receive(self, sent, response, *, paired=False):
        with self.lock:
            current = self.state
            revision = response.get("capacity_revision")
            self.legacy = revision is None
            if self.legacy:
                # A legacy server cannot acknowledge a local edit. Keep it for upgrade.
                if current.pending or paired:
                    self._apply(replace(current, pending=True, revision=-1))
                else:
                    self._apply(Limit(response["capacity"]))
                return
            remote = Limit(response["capacity"], revision, False, response.get("capacity_conflict", False))
            if not paired and revision < current.revision:
                return
            if paired and current != sent:
                # Pairing sent the old local value. Send the newer edit next heartbeat.
                self._apply(Limit(current.value, revision, pending=True))
                return
            if current != sent and current.pending:
                # Edits made during the request stay pending. Advance the base only
                # when this reply actually acknowledges our previous write.
                if sent.pending and remote.value == sent.value and not remote.conflict:
                    self._apply(replace(current, revision=revision))
                return
            self._apply(remote)
