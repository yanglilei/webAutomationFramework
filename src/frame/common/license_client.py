"""小怪兽客户版：设备私钥由 Windows 当前用户保护，服务端只接收公钥。"""
import base64
import hashlib
import json
import os
from pathlib import Path
import platform
import secrets
import time

import requests

from src.license_endpoint import license_endpoint
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.exceptions import InvalidSignature


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def encode(value):
    return base64.b64encode(value).decode("ascii")


def machine_id():
    import winreg
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
                        0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
        guid = winreg.QueryValueEx(key, "MachineGuid")[0]
    if not guid:
        raise ValueError("无法识别本机")
    return hashlib.sha256(("xgs/v1/" + guid.lower()).encode()).hexdigest()


class DeviceStore:
    def __init__(self, root, name="software-license.bin"):
        self.path = Path(root) / name

    def read(self):
        import win32crypt
        import pywintypes
        if not self.path.exists():
            return {}
        raw = self.path.read_bytes()
        try:
            return json.loads(win32crypt.CryptUnprotectData(raw, None, None, None, 1)[1])
        except (pywintypes.error, ValueError) as exc:
            raise UnreadableDevice("无法读取原设备凭据，请联系管理员解绑后输入新码") from exc

    def save(self, data):
        import win32crypt
        encrypted = win32crypt.CryptProtectData(canonical(data), "小怪兽软件授权", None, None, None, 1)
        self.path.parent.mkdir(exist_ok=True, parents=True)
        tmp = self.path.with_suffix(".new")
        tmp.write_bytes(encrypted)
        os.replace(tmp, self.path)


class Denied(Exception):
    pass


class UnreadableDevice(Denied):
    pass


class LicenseClient:
    @classmethod
    def open_device(cls, url, public_key, device, root, *, activating=False, **options):
        local = options.get("environment") == "local"
        store = DeviceStore(root, "software-license-local.bin" if local else "software-license.bin")
        try:
            return cls(url, public_key, device, store, **options)
        except UnreadableDevice:
            if not activating:
                raise
        # 换机时先持久化新密钥与请求编号。只有新激活成功才替换旧凭据。
        import win32api
        from win32security import GetTokenInformation, OpenProcessToken, TokenUser, ConvertSidToStringSid
        import win32con
        token = OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid = ConvertSidToStringSid(GetTokenInformation(token, TokenUser)[0])
        finally:
            token.Close()
        suffix = hashlib.sha256((device + sid).encode()).hexdigest()[:24]
        prefix = "license-local-rebind" if local else "license-rebind"
        staged = DeviceStore(root, f"{prefix}-{suffix}.bin")
        client = cls(url, public_key, device, staged, **options)
        client.destination = store
        return client

    def __init__(self, url, public_key, device, store, post=None, clock=time.time, *, environment="production"):
        self.url = license_endpoint(url, environment)
        if post is None and self.url.startswith("http://"):
            # 本机 HTTP 不经过系统代理。
            session = requests.Session()
            session.trust_env = False
            post = session.post
        self.server = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True))
        self.device = device
        self.store = store
        self.post = post or requests.post
        self.clock = clock
        self.destination = None
        self.data = store.read()
        if not self.data:
            key = Ed25519PrivateKey.generate()
            self.data = {"private": encode(key.private_bytes_raw()), "device": device}
            self.store.save(self.data)
        if not isinstance(self.data, dict) or self.data.get("device") != device:
            raise UnreadableDevice("设备信息已变更，请联系管理员解绑后输入新码")
        try:
            self.key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(self.data["private"], validate=True))
        except (KeyError, TypeError, ValueError) as exc:
            raise UnreadableDevice("本机凭据损坏，请联系管理员解绑后输入新码") from exc
        self.public = encode(self.key.public_key().public_bytes_raw())

    def check(self, response, nonce=None):
        payload = response["receipt"]
        self.server.verify(base64.b64decode(response["signature"], validate=True), canonical(payload))
        if (payload["product"] != "xgs" or payload["device"] != self.device
                or payload["public_key"] != self.public or (nonce and payload["nonce"] != nonce)):
            raise InvalidSignature()
        return payload

    def cached(self):
        record = self.data.get("record")
        if not record:
            return None
        return self.check(record)

    def seconds_left(self, payload):
        current = self.clock()
        elapsed = current - self.data["received"]
        if elapsed < 0 or current + 2 < self.data.get("latest", current):
            raise Denied("本机时间异常，请联网校验")
        if current - self.data.get("latest", current) >= 30:
            self.data["latest"] = current
            self.store.save(self.data)
        end = min(payload["offline_until"], payload["expires_at"])
        return end - payload["server_time"] - elapsed

    def sync(self, code=""):
        operation = "activate" if code else "verify"
        data = dict(product="xgs", operation=operation, device=self.device, public_key=self.public,
                    nonce=secrets.token_hex(16))
        if code:
            digest = hashlib.sha256(code.encode()).hexdigest()
            if self.data.get("pending") != digest:
                self.data.update(pending=digest, pending_id=secrets.token_hex(16))
                self.store.save(self.data)
            data.update(request_id=self.data["pending_id"], code=code, name=platform.node()[:80] or "电脑")
        else:
            if not self.data.get("binding_id"):
                raise Denied("请输入管理员发放的一次性激活码")
            data.update(request_id=self.data["request_id"], binding_id=self.data["binding_id"])
        data["signature"] = encode(self.key.sign(canonical(data)))
        before = self.clock()
        response = self.post(self.url + "/api/v1/software-client/" + operation, json=data,
                             timeout=(4, 7), allow_redirects=False)
        if response.status_code >= 500 or response.status_code == 429:
            raise requests.ConnectionError()
        if response.status_code != 200:
            if not code:
                self.data.pop("record", None)
                self.store.save(self.data)
            raise Denied(response.json().get("error", "设备验证失败"))
        result = response.json()
        payload = self.check(result, data["nonce"])
        if not code:
            if payload["binding_id"] != self.data["binding_id"]:
                raise InvalidSignature()
            try:
                previous = self.cached()
            except (InvalidSignature, KeyError, TypeError, ValueError):
                previous = None  # 允许一次可信的联网结果修复损坏的本地回执
            if previous and (payload["version"] < previous["version"] or
                             (previous["status"] == "revoked" and payload["status"] != "revoked")):
                raise InvalidSignature()
        if self.clock() < before:
            raise Denied("本机时间异常，请重新验证")
        self.data.update(record=result, received=before, latest=before, binding_id=payload["binding_id"],
                         request_id=data["request_id"])
        if code:
            self.data.pop("pending", None)
            self.data.pop("pending_id", None)
        if code and self.destination is not None:
            self.store.save(self.data)
            os.replace(self.store.path, self.destination.path)
            self.store = self.destination
            self.destination = None
        else:
            self.store.save(self.data)
        return payload
