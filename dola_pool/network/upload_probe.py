"""静态 HTTP 代理的只读连通性诊断。固定站点，不带账号身份或文件，不跟随重定向。"""
from __future__ import annotations

import base64
import http.client
import ssl
import time


CONTROL = "www.doubao.com"
STORAGE = tuple(f"tos-d-{zone}.bytedancevod.com" for zone in ("hl", "x-lf", "x-lq", "lf", "lq", "x-hl"))


class _Connection(http.client.HTTPSConnection):
    stage = "connect"

    def _tunnel(self):
        self.stage = "tunnel"
        super()._tunnel()
        self.stage = "tls"


def supported(proxy):
    return bool(proxy and proxy.get("enabled") and proxy.get("site_scope") == "doubao"
                and proxy.get("mode") == "static" and proxy.get("protocol") == "http"
                and proxy.get("host") and proxy.get("port"))


def probe(proxy, target, *, timeout=5):
    """只返回枚举、HTTP 状态和耗时。HTTP 错误也能证明 TLS 握手已完成。"""
    if target not in (CONTROL, *STORAGE) or not supported(proxy):
        raise ValueError("不支持的诊断线路或目标")
    start = time.monotonic()
    connection = None
    stage, issue, status = "connect", "", None
    try:
        headers = {}
        if proxy.get("username"):
            auth = f"{proxy['username']}:{proxy.get('password') or ''}".encode("latin1")
            headers["Proxy-Authorization"] = "Basic " + base64.b64encode(auth).decode("ascii")
        connection = _Connection(proxy["host"], int(proxy["port"]), timeout=timeout,
                                 context=ssl.create_default_context())
        connection.set_tunnel(target, 443, headers)
        connection.connect()
        connection.stage = "http"
        connection.request("HEAD", "/", headers={"Connection": "close"})
        with connection.getresponse() as response:
            status = response.status
        stage = "response"
    except ssl.SSLCertVerificationError:
        issue = "certificate"
    except ssl.SSLEOFError:
        issue = "tls_eof"
    except ssl.SSLError:
        issue = "tls_error"
    except TimeoutError:
        issue = "timeout"
    except (ValueError, OSError, http.client.HTTPException):
        issue = "disconnected"
    finally:
        if connection:
            if issue:
                stage = connection.stage
            connection.close()
    return dict(stage=stage, issue=issue, status=status, elapsed_ms=round(1000 * (time.monotonic() - start)))


def transport_tag(proxy_url):
    """只保留路由一致性标记。不记代理 URL、认证字段或实际地址。"""
    import hashlib
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(proxy_url or "")
        if parts.scheme != "http" or not parts.hostname or not parts.port:
            return ""
        endpoint = f"{parts.scheme}://{parts.hostname.lower()}:{parts.port}"
        return hashlib.sha256(endpoint.encode()).hexdigest()[:24]
    except (ValueError, AttributeError, TypeError):
        return ""


def failure_phase(exc):
    """只读取已执行的栈帧名称，缺失证据时不能从 EOF 文案推断握手失败。"""
    chain = set()
    frames = set()
    while exc is not None and id(exc) not in chain and len(chain) < 12:
        chain.add(id(exc))
        tb = exc.__traceback__
        while tb:
            frame = tb.tb_frame
            if frame.f_globals.get("__name__") in ("ssl", "http.client", "urllib3.connection"):
                frames.add(frame.f_code.co_name)
            tb = tb.tb_next
        exc = exc.__cause__ or exc.__context__
    if "_tunnel" in frames:
        return "tunnel"
    if "do_handshake" in frames:
        return "handshake"
    if "_read_status" in frames or "getresponse" in frames:
        return "response"
    if "sendall" in frames or "write" in frames:
        return "write"
    return "unknown"


def transfer_metadata(exc):
    """仅保留固定 TOS 分区和请求体大小档，绝不记录路径、文件、请求头或签名。"""
    from urllib.parse import urlsplit

    request = getattr(exc, "request", None)
    if getattr(request, "method", None) != "POST":
        return {}
    try:
        url = urlsplit(request.url)
        if url.hostname not in STORAGE or not url.path.startswith("/upload/v1/"):
            return {}
        metadata = {"target": url.hostname.split(".")[0]}
        body = getattr(request, "body", None)
        if isinstance(body, (bytes, bytearray)):
            metadata["size"] = "small" if len(body) < 262144 else "medium" if len(body) < 1048576 else "large"
        return metadata
    except (AttributeError, TypeError, ValueError):
        return {}
