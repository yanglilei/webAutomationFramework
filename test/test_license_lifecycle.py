import copy
import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from src.frame.common.license_client import Denied, LicenseClient, encode, canonical
import base64


class Memory:
    def __init__(self):
        self.value = {}

    def read(self):
        return copy.deepcopy(self.value)

    def save(self, value):
        self.value = copy.deepcopy(value)


def test_receipt_lifetime_and_integrity(tmp_path):
    storage = Memory()
    now = [10]
    signer = Ed25519PrivateKey.generate()
    public = encode(signer.public_key().public_bytes_raw())

    def post(url, json, **kwargs):
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(json["public_key"]))
        key.verify(base64.b64decode(json.pop("signature")), canonical(json))
        payload = dict(product="xgs", device=json["device"], nonce=json["nonce"],
                       public_key=json["public_key"], binding_id=1, license="test", version=1,
                       status="active", server_time=10, offline_until=86410, expires_at=123456)
        class Response:
            status_code = 200

            def json(self):
                return dict(receipt=payload, signature=encode(signer.sign(canonical(payload))))
        return Response()

    args = ("https://license.invalid", public, "a"*64, storage, post, lambda: now[0])
    client = LicenseClient(*args)
    with pytest.raises(Denied):
        client.sync()
    assert client.seconds_left(client.sync("1"*32)) == 86400
    assert "1"*32 not in str(storage.value)
    now[0] += 86399
    client = LicenseClient(*args)
    assert client.seconds_left(client.cached()) == 1
    now[0] += 1
    assert client.seconds_left(client.cached()) == 0
    now[0] -= 30
    with pytest.raises(Denied):
        client.seconds_left(client.cached())
    storage.value["record"]["receipt"]["expires_at"] += 1
    with pytest.raises(InvalidSignature):
        LicenseClient(*args).cached()
    with pytest.raises(Denied):
        LicenseClient(args[0], public, "b"*64, storage)

    import sys
    if sys.platform == "win32":
        path = tmp_path / "software-license.bin"
        path.write_bytes(b"unreadable")
        with pytest.raises(Denied):
            LicenseClient.open_device(*args[:3], tmp_path, post=post)
        new = LicenseClient.open_device(*args[:3], tmp_path, post=post, activating=True)
        assert path.read_bytes() == b"unreadable"
        assert new.sync("2"*32)["status"] == "active"
        restored = LicenseClient.open_device(*args[:3], tmp_path, post=post)
        assert restored.public == new.public
        assert restored.cached()["status"] == "active"


def test_manager_expiry_renew_and_unbind(monkeypatch):
    from PyQt5.QtCore import QCoreApplication
    from src.frame.common import activate_manager as module
    from src.frame.services.license_gate import LicenseGate
    app = QCoreApplication.instance() or QCoreApplication([])
    clock = [10]
    guard = LicenseGate(lambda: clock[0])
    monkeypatch.setattr(module, "gate", guard)
    monkeypatch.setattr(module.ActivationManager.__wrapped__, "refresh", lambda self: None)
    manager = module.ActivationManager.__wrapped__(is_need_verify=True)
    manager.timer.stop()
    payload = dict(status="active", expires_at=100, offline_until=100, license="isolated")
    assert not manager.is_activate()
    manager._apply((payload, 100, "正常", True))
    assert manager.is_activate()
    clock[0] = 100
    manager.update_remaining_time()
    assert guard.state() == "closing" and not manager.is_activate()
    manager._apply((payload, 200, "断网", False))
    assert guard.deadline == 100
    clock[0] = 399
    manager._apply((dict(payload, expires_at=800, offline_until=800), 800, "续期", True))
    assert manager.is_activate()
    generation = guard.generation
    clock[0] = 400
    assert guard.allowed() and guard.generation == generation
    manager._apply((dict(payload, status="revoked"), 800, "已解绑", True))
    assert guard.state() == "stopped" and not manager.is_activate()
    app.processEvents()


def test_loopback_policy_and_separate_storage(tmp_path):
    import sys
    public = encode(Ed25519PrivateKey.generate().public_key().public_bytes_raw())
    with pytest.raises(ValueError):
        LicenseClient("http://127.0.0.1:5080", public, "a"*64, Memory())
    with pytest.raises(ValueError):
        LicenseClient("http://host.invalid", public, "a"*64, Memory(), environment="local")
    local = LicenseClient("http://localhost:5080", public, "a"*64, Memory(), environment="local")
    assert local.url == "http://127.0.0.1:5080" and not local.post.__self__.trust_env
    if sys.platform == "win32":
        live = LicenseClient.open_device("https://service.invalid", public, "a"*64, tmp_path)
        saved = live.store.path.read_bytes()
        demo = LicenseClient.open_device(local.url, public, "a"*64, tmp_path, environment="local")
        assert demo.store.path != live.store.path
        assert saved == live.store.path.read_bytes()
