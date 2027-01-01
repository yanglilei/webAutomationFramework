"""打包与客户端使用同一套授权服务地址校验规则。"""
from ipaddress import ip_address
import re
from urllib.parse import urlsplit


def license_endpoint(value, environment):
    if environment not in ("local", "production"):
        raise ValueError('ENV 只能是 "local" 或 "production"')
    url = value.strip()
    if any(ord(c) < 32 or c.isspace() or c in "\\?#%" for c in url):
        raise ValueError("授权服务须为无参数的根地址")
    parsed = urlsplit(url)
    host = parsed.hostname
    if (not host or parsed.scheme not in ("http", "https") or parsed.username is not None
            or parsed.path not in ("", "/") or parsed.port == 0 or parsed.netloc.endswith(":")):
        raise ValueError("请填写授权服务根地址，不能包含账号、密码或 API 路径")
    if not re.fullmatch(r"(?:\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.-]+)(?::[0-9]+)?", parsed.netloc):
        raise ValueError("请检查授权服务域名或端口")
    try:
        loopback = ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if environment == "local":
        if not loopback:
            raise ValueError("本地测试只允许回环地址，例如 http://127.0.0.1:5080")
        if host == "localhost" and parsed.scheme == "http":
            return "http://127.0.0.1" + (f":{parsed.port}" if parsed.port else "")
    elif parsed.scheme != "https" or loopback:
        raise ValueError("正式环境须使用非回环的 HTTPS 根地址")
    return parsed.scheme + "://" + parsed.netloc
