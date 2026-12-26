"""HTTP 边界策略。Nginx 在应用读入请求之前另做连接、频率和请求体限制。"""
from collections import OrderedDict
import time

from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

import config


class LoginFailures:
    """单进程的短期退避。只记失败，不持久化，不根据客户端自报的转发头识别来源。"""

    def __init__(self):
        self._entries = OrderedDict()

    def retry_after(self, client: str, username: str) -> int:
        count, until = self._entries.get((client, username), (0, 0))
        remaining = until - time.monotonic()
        return int(remaining) + 1 if count >= 5 and remaining > 0 else 0

    def record(self, client: str, username: str, success: bool):
        key = (client, username)
        count, until = self._entries.pop(key, (0, 0))
        if success:
            return
        now = time.monotonic()
        self._entries[key] = (count + 1, until) if until > now else (1, now + 60)
        if len(self._entries) > 4096:
            self._entries.popitem(last=False)


class HTTPPolicy:
    """保留媒体流式传输，不预读大文件。管理请求只接受同源浏览器调用。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        panel = path.startswith(("/api/admin/", "/thumbs/", "/preview/"))
        headers = Headers(scope=scope)

        async def protected_send(message):
            if message["type"] == "http.response.start":
                response = MutableHeaders(scope=message)
                response["X-Content-Type-Options"] = "nosniff"
                response["X-Frame-Options"] = "DENY"
                response["Referrer-Policy"] = "no-referrer"
                response["Content-Security-Policy"] = "frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
                if response.get("content-type", "").startswith(("text/html", "text/javascript", "application/javascript")):
                    response.setdefault("Cache-Control", "no-cache")
                if (panel or headers.get("authorization") or headers.get("x-admin-key")
                        or path.startswith(("/v/", "/videos/"))):
                    if "no-store" not in response.get("cache-control", ""):
                        response["Cache-Control"] = "private, no-store"
            await send(message)

        if path.startswith("/videos/"):
            name = path[len("/videos/"):]
            if ("/" in name or "\\" in name or name.startswith(".")
                    or not name.lower().endswith((".mp4", ".jpg", ".jpeg", ".png", ".webp"))):
                return await JSONResponse({"detail": "not found"}, 404)(scope, receive, protected_send)

        if panel and "origin" in headers:
            origin = headers["origin"]
            host = headers.get("host", "")
            # 容器中 TLS 由宿主机终止，应用可能看到 HTTP。只额外允许配置的 HTTPS 同站地址。
            local = f"{scope['scheme']}://{host}"
            public = origin == f"https://{host}" == config.PUBLIC_BASE.rstrip("/")
            if origin != local and not public:
                return await JSONResponse({"detail": "仅允许同源访问管理面板"}, 403)(scope, receive, protected_send)

        limit = 4096 if path.rstrip("/") == "/api/admin/login" else 64 * 1024 * 1024
        length = headers.get("content-length")
        if length is not None:
            if not length.isdecimal() or len(length) > 18:
                return await JSONResponse({"detail": "invalid content length"}, 400)(scope, receive, protected_send)
            if int(length) > limit:
                return await JSONResponse({"detail": "request too large"}, 413)(scope, receive, protected_send)

        async def bounded_receive():
            nonlocal limit
            message = await receive()
            if message["type"] == "http.request":
                limit -= len(message.get("body", b""))
                if limit < 0:
                    raise HTTPException(413, "request too large")
            return message

        await self.app(scope, bounded_receive, protected_send)
