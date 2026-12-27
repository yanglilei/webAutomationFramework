"""Only signed releases for this installation enter the managed cache."""
import base64
from importlib.metadata import version
from pathlib import Path
from queue import SimpleQueue
from threading import Lock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from src.frame.services import template_package as wire
from src.utils.sys_path_utils import SysPathUtils


class ComponentCache:
    def __init__(self):
        self.ready = False
        self.after = 0
        self.releases = {}
        self.lock = Lock()
        self.results = SimpleQueue()

    def store(self, row, profile):
        spec = row["instruction"]
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(profile["delivery_key"], validate=True))
        key.verify(base64.b64decode(row["signature"], validate=True), wire.canonical(spec))
        raw = base64.b64decode(row["source"], validate=True)
        digest = wire.sha(raw)
        if (spec["protocol"] != "crm-component-v1" or spec["device"] != profile["device_id"]
                or spec["installation"] != profile["installation_id"] or digest != spec["digest"]
                or spec["mode"] not in ("new", "cache", "hot")):
            raise ValueError("组件清单与设备或版本不匹配")
        for requirement in spec["requires"]:
            name, expected = requirement.split("==")
            if version(name) != expected:
                raise ValueError("组件依赖不匹配")
        path = Path(SysPathUtils.get_root_dir()).resolve() / "components" / "crm_updates" / digest / "component.py"
        if path.resolve() != path:
            raise ValueError("组件缓存目录不可重定向")
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with path.open("xb") as stream:
                stream.write(raw)
        if path.read_bytes() != raw:
            raise ValueError("缓存内容不一致")
        if spec["mode"] != "cache":
            with self.lock:
                self.releases[row["id"]] = dict(spec, path=str(path), id=row["id"])

    def sync(self, client, profile):
        endpoint = "/component-releases"
        while not self.results.empty():
            result = self.results.get()
            try:
                client.post(endpoint, result)
            except Exception:
                self.results.put(result)
                raise
        response = client.post(endpoint, dict(after=self.after))
        rows = response["rows"]
        for row in rows:
            try:
                self.store(row, profile)
                state = "downloaded" if row["instruction"]["mode"] == "cache" else "active"
            except Exception:
                state = "failed"
            client.post(endpoint, dict(id=row["id"], nonce=row["instruction"]["nonce"], state=state))
            self.after = row["id"]
        self.after = response["after"]
        self.ready = not response["more"]

    def select(self, assignment, old):
        t = assignment["template"]
        with self.lock:
            for item in reversed(self.releases.values()):
                if (item["key"], item["revision"], item["old"]) != (t["key"], t["revision"], old):
                    continue
                if (assignment["task_id"] > item["after_task"] or
                        assignment["attempt_id"] in item["attempts"]):
                    return item
        return None
