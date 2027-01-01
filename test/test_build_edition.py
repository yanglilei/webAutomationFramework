import base64
from unittest.mock import patch

import pytest

import release_build as build


@pytest.fixture
def configuration(monkeypatch):
    config = {
        "local": {
            "url": "http://127.0.0.1:5080",
            "public_key": base64.b64encode(bytes(range(32))).decode(),
        },
        "production": {
            "url": "https://crm.example.invalid/",
            "public_key": base64.b64encode(bytes(reversed(range(32)))).decode(),
        },
    }
    monkeypatch.setattr(build, "LICENSE_CONFIG", config)
    return config


@pytest.mark.parametrize("args", [
    ["--activate"], ["--edition", "internal", "--activate"],
    ["--edition", "customer", "--edition", "internal"], ["--ed", "internal"],
    ["--edition", "customer", "--environment", "typo"],
    ["--edition", "customer", "--environment", "local", "--environment", "production"],
])
def test_rejects_unknown_or_ambiguous_options(args):
    with patch.object(build, "build") as run, pytest.raises(SystemExit):
        build.main(args)
    run.assert_not_called()


@pytest.mark.parametrize("url", ["", "http://a.invalid", "https://a.invalid/api", "https://user@a.invalid"])
def test_bad_service(configuration, url):
    configuration["production"]["url"] = url
    with pytest.raises(ValueError):
        build.license_settings("production")


@pytest.mark.parametrize("set_url, set_key", [(False, False), (True, False), (False, True), (True, True)])
def test_only_dictionary_selects_credentials(configuration, monkeypatch, set_url, set_key):
    monkeypatch.delenv("XGS_LICENSE_URL", raising=False)
    monkeypatch.delenv("XGS_LICENSE_PUBLIC_KEY", raising=False)
    if set_url:
        monkeypatch.setenv("XGS_LICENSE_URL", "https://override.invalid")
    if set_key:
        monkeypatch.setenv("XGS_LICENSE_PUBLIC_KEY", base64.b64encode(bytes(32)).decode())
    assert build.license_settings("local") == ("http://127.0.0.1:5080", configuration["local"]["public_key"])
    assert build.license_settings("production") == ("https://crm.example.invalid", configuration["production"]["public_key"])


@pytest.mark.parametrize("field, value", [
    ("url", ""), ("public_key", ""), ("public_key", "invalid!"), ("public_key", "YQ=="),
])
def test_invalid_settings_stop_before_build(configuration, monkeypatch, tmp_path, field, value):
    monkeypatch.setattr(build, "ROOT", tmp_path)
    configuration["production"][field] = value
    monkeypatch.setenv("XGS_LICENSE_URL", "https://override.invalid")
    monkeypatch.setenv("XGS_LICENSE_PUBLIC_KEY", base64.b64encode(bytes(32)).decode())
    with pytest.raises(ValueError, match="production"):
        build.build(edition="customer", environment="production")
    assert not (tmp_path / "tmp").exists()


def test_build_requires_explicit_options(configuration):
    with pytest.raises(TypeError):
        build.build()
    with pytest.raises(TypeError):
        build.build(edition="customer")
    with pytest.raises(ValueError, match="必须指定"):
        build.build(edition=None, environment="local")
    with pytest.raises(ValueError, match="未知打包环境"):
        build.build(edition="customer", environment="typo")


def test_internal_skips_license_lookup(configuration):
    configuration.clear()
    # 用无效版本号停在参数检查阶段，避免实际启动构建。
    with patch.object(build, "license_settings") as lookup, pytest.raises(ValueError, match="版本号"):
        build.build(version="", edition="internal", environment="production")
    lookup.assert_not_called()


@pytest.mark.parametrize("address", [
    "http://192.168.1.3:5080", "http://localhost.example.invalid", "http://127.0.0.1@remote.invalid",
    "http://localhost:0", "http://localhost:65536", "http://localhost/path", "http://localhost?x",
    "http://[::1].invalid", "http://127.0.0.1#x", "file://localhost",
])
def test_reject_nonlocal_http(configuration, address):
    configuration["local"]["url"] = address
    with pytest.raises(ValueError):
        build.license_settings("local")


@pytest.mark.parametrize("address", ["http://127.0.0.1:5080/", "http://localhost:5080", "http://[::1]:5080"])
def test_local_only(configuration, address):
    configuration["local"]["url"] = address
    assert build.license_settings("local")[0] in ("http://127.0.0.1:5080", "http://[::1]:5080")
    configuration["production"]["url"] = address
    with pytest.raises(ValueError):
        build.license_settings("production")


def test_main_supports_ide_defaults_and_overrides():
    with patch.object(build, "build") as run:
        build.main([])
        kwargs = run.call_args.kwargs
        assert kwargs["edition"] == "customer"
        assert kwargs["environment"] == "local"
        assert kwargs["exe_name"] == f"小怪兽V{kwargs['version']}.exe"
        build.main(["--edition", "internal", "--version", "3.0"])
        assert run.call_args.kwargs["edition"] == "internal"
        assert run.call_args.kwargs["exe_name"] == "小怪兽V3.0.exe"
        build.main(["--edition", "customer", "--environment", "production", "--exe-name", "keep.exe", "--update-only"])
        assert run.call_args.kwargs["exe_name"] == "keep.exe"
        assert run.call_args.kwargs["environment"] == "production"
