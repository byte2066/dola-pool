"""只使用回环 TCP、内存 ASGI 与本地桩，不启动应用生命周期或访问外部站点。"""
import asyncio
import base64
import http.client
import io
import json
import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from dola_pool.generation import request_audit as audit
from dola_pool.network import upload_probe as probe


ROUTE = dict(enabled=True, site_scope="doubao", mode="static", protocol="http",
             host="127.0.0.1", port=10001, username="probe-user", password="test-private")
AUTH = "Basic " + base64.b64encode(b"probe-user:test-private").decode()
ADMIN = "/api/admin/upload-health"
CHECK = ADMIN + "/route-local/probe"


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    original = socket.getaddrinfo

    def resolve(host, *args, **kwargs):
        assert host == "127.0.0.1"
        return original(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


@pytest.mark.parametrize("target", [
    "", "127.0.0.1", "localhost", probe.CONTROL + ".invalid", probe.CONTROL + ":443",
    "https://" + probe.STORAGE[0], probe.STORAGE[0] + "/upload", probe.CONTROL + "\r\nX: injected",
])
def test_target_is_an_exact_allowlisted_host(monkeypatch, target):
    monkeypatch.setattr(probe, "_Connection", lambda *a, **kw: pytest.fail("未授权目标不能建立连接"))
    with pytest.raises(ValueError):
        probe.probe(ROUTE, target)


@pytest.mark.parametrize("change", [
    {"enabled": False}, {"mode": "dynamic"}, {"protocol": "socks5"}, {"site_scope": "dola"},
    {"site_scope": "all"}, {"host": ""}, {"port": None},
])
def test_probe_requires_enabled_static_http_doubao_proxy(monkeypatch, change):
    monkeypatch.setattr(probe, "_Connection", lambda *a, **kw: pytest.fail("不支持的代理不能建立连接"))
    with pytest.raises(ValueError):
        probe.probe({**ROUTE, **change}, probe.CONTROL)


def _proxy_once(listener, mode):
    with listener.accept()[0] as conn:
        conn.settimeout(3)
        header = b""
        while not header.endswith(b"\r\n\r\n"):
            chunk = conn.recv(1024)
            assert chunk and len(header) < 8192
            header += chunk
        if mode == "tls":
            conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            # 接收完整 ClientHello 后正常关写，避免未读数据引起 RST 而非 TLS EOF。
            with conn.makefile("rb") as stream:
                record = stream.read(5)
                assert len(record) == 5 and record[0] == 22
                length = int.from_bytes(record[3:], "big")
                assert len(stream.read(length)) == length
        elif mode == "denied":
            conn.sendall(b"HTTP/1.1 407 test-private\r\nContent-Length: 0\r\n\r\n")
        conn.shutdown(socket.SHUT_WR)
        return header.decode("ascii")


@pytest.mark.parametrize("mode,stage,issue,phase", [
    ("tunnel", "tunnel", "disconnected", "tunnel"),
    ("denied", "tunnel", "disconnected", "tunnel"),
    ("tls", "tls", "tls_eof", "handshake"),
])
def test_real_connect_eof_and_wrapped_exception_stage(monkeypatch, mode, stage, issue, phase):
    phases = []
    connect = probe._Connection.connect

    def capture(connection):
        try:
            connect(connection)
        except Exception as exc:
            wrapped = RuntimeError("token=test-private")
            wrapped.__cause__ = exc
            phases.append(probe.failure_phase(wrapped))
            raise

    monkeypatch.setattr(probe._Connection, "connect", capture)
    with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as worker:
        listener.settimeout(4)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        traffic = worker.submit(_proxy_once, listener, mode)
        route = dict(ROUTE, port=listener.getsockname()[1])
        result = probe.probe(route, probe.STORAGE[0], timeout=3)
        request = traffic.result(timeout=4)
    assert request.startswith(f"CONNECT {probe.STORAGE[0]}:443 HTTP/")
    assert "Proxy-Authorization: " + AUTH in request and "Cookie:" not in request
    assert phases == [phase]
    assert result == dict(stage=stage, issue=issue, status=None, elapsed_ms=result["elapsed_ms"])
    assert result["elapsed_ms"] >= 0


@pytest.mark.parametrize("failure,issue", [
    (ssl.SSLCertVerificationError("test-private"), "certificate"),
    (ssl.SSLError("test-private"), "tls_error"), (TimeoutError("test-private"), "timeout"),
    (ConnectionError("test-private"), "disconnected"), (http.client.BadStatusLine("test-private"), "disconnected"),
])
def test_failures_return_enums_only_and_close(monkeypatch, failure, issue):
    closed = []

    def connect(connection):
        connection.stage = "tls"
        raise failure

    monkeypatch.setattr(probe._Connection, "connect", connect)
    monkeypatch.setattr(probe._Connection, "close", lambda self: closed.append(True))
    result = probe.probe(ROUTE, probe.CONTROL)
    assert result["stage"] == "tls" and result["issue"] == issue and result["status"] is None
    assert closed == [True] and "test-private" not in json.dumps(result)


@pytest.mark.parametrize("status", [200, 302, 403, 429, 503])
def test_head_only_no_redirect_no_identity_or_proxy_auth_at_target(monkeypatch, status):
    calls = []

    class Connection:
        def __init__(self, host, port, timeout, context):
            assert (host, port, timeout) == (ROUTE["host"], ROUTE["port"], 2)
            assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname

        def set_tunnel(self, host, port, headers):
            assert (host, port, headers) == (probe.CONTROL, 443, {"Proxy-Authorization": AUTH})

        def connect(self):
            calls.append("connect")

        def request(self, method, path, headers):
            assert (method, path, headers) == ("HEAD", "/", {"Connection": "close"})
            calls.append("head")

        def getresponse(self):
            return self

        def __enter__(self):
            return SimpleNamespace(status=status, headers={"Location": "https://invalid.test/secret"})

        def __exit__(self, *args):
            calls.append("response_closed")

        def close(self):
            calls.append("closed")

    monkeypatch.setattr(probe, "_Connection", Connection)
    result = probe.probe(ROUTE, probe.CONTROL, timeout=2)
    assert result == dict(stage="response", issue="", status=status, elapsed_ms=result["elapsed_ms"])
    assert calls == ["connect", "head", "response_closed", "closed"]


def test_failure_phase_is_from_stack_not_error_text():
    error = ssl.SSLEOFError("SSLEOFError do_handshake _tunnel getresponse sendall")
    error.__cause__ = error
    assert probe.failure_phase(error) == "unknown"
    response = http.client.HTTPResponse(SimpleNamespace(makefile=lambda *_: io.BytesIO()))
    with pytest.raises(http.client.RemoteDisconnected) as raised:
        response.begin()
    assert probe.failure_phase(raised.value) == "response"

    def closed():
        raise ssl.SSLEOFError("test-private")

    with pytest.raises(ssl.SSLEOFError) as raised:
        ssl.SSLSocket.sendall(SimpleNamespace(_checkClosed=closed), b"")
    assert probe.failure_phase(raised.value) == "write"


def test_upload_transport_is_local_redacted_and_scoped_to_running_attempt(monkeypatch):
    monkeypatch.setattr(audit, "_start_probe", lambda *_: pytest.fail("上传审计不应查询出口"))
    session = SimpleNamespace(proxies={"https": "http://probe-user:test-private@LOCALHOST:10001"})
    tag = probe.transport_tag("http://localhost:10001")
    assert len(tag) == 24 and tag != probe.transport_tag("http://localhost:10002")
    assert not any(probe.transport_tag(u) for u in ("", "http://localhost", "socks5://localhost:10", "http://x:bad"))

    async def check():
        async with audit.task_scope():
            first = {"outcome": "running"}
            audit.bind(first)
            await asyncio.to_thread(audit.upload_transport, session, ssl.SSLEOFError("test-private"))
            data = first["upload_transport"]
            assert data == dict(tag=tag, phase="unknown", at=data["at"]) and data["at"] > 0
            first["outcome"] = "failed"
            audit.upload_transport(session)
            assert first["upload_transport"] == data
            second = {"outcome": "running"}
            audit.bind(second)
            audit.upload_transport(session)
            assert second["upload_transport"]["phase"] == "uploaded"
            assert all(word not in json.dumps([first, second]) for word in ("localhost", "probe-user", "test-private"))
            assert "requests" not in first and "requests" not in second

    asyncio.run(check())


@pytest.fixture
def admin_api(monkeypatch, tmp_path):
    import server
    sessions = {name: dict(role=name, username=name, expires_at=time.time() + 60) for name in ("employee", "owner")}
    monkeypatch.setattr(server, "ADMIN_SESSIONS", sessions)
    monkeypatch.setattr(server.user_store, "load_session", sessions.get)
    monkeypatch.setattr(server, "user_get", lambda role: {"role": role, "enabled": True})
    snapshot = AsyncMock(return_value={"orders": {}, "groups": {}})
    check = AsyncMock(return_value={"stage": "tls", "issue": "tls_eof", "status": None})
    pool = SimpleNamespace(_conn=object(), upload_monitor=SimpleNamespace(check=check))
    monkeypatch.setattr(server.upload_monitor, "snapshot", snapshot)
    monkeypatch.setattr(server, "pool", pool)
    monkeypatch.setattr(server, "store", SimpleNamespace(db_path=tmp_path / "unused.db"))
    return server, snapshot, check


def test_health_http_boundary_and_explicit_proxy_only(admin_api):
    server, snapshot, check = admin_api

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                     base_url="http://local.invalid") as client:
            for headers, expected in (({}, 401), ({"Authorization": "Bearer client"}, 401),
                                      ({"X-Admin-Key": "invalid"}, 401), ({"X-Admin-Key": "employee"}, 403)):
                denied = await client.get(ADMIN, headers=headers)
                assert denied.status_code == expected and "X-Dola-Video-Build" not in denied.headers
                assert (await client.post(CHECK, headers=headers)).status_code == expected
            snapshot.assert_not_awaited()
            check.assert_not_awaited()
            client.headers["X-Admin-Key"] = "owner"
            overview = await client.get(ADMIN)
            assert overview.status_code == 200 and overview.json() == snapshot.return_value
            assert "no-store" in overview.headers["cache-control"]
            assert overview.headers["X-Dola-Video-Build"] == server.VIDEO_BUILD
            snapshot.assert_awaited_once_with(server.pool, server.store.db_path, build=server.VIDEO_BUILD)
            check.assert_not_awaited()
            reply = await client.post(CHECK, json={"target": "invalid.test", "password": "test-private"})
            assert reply.status_code == 200 and reply.json() == check.return_value
            check.assert_awaited_once_with(server.pool._conn, "route-local")

    asyncio.run(exercise())


@pytest.mark.parametrize("kind,expected", [(ValueError, 400), (RuntimeError, 429), (OSError, 503)])
def test_http_error_mapping_never_echoes_private_details(admin_api, kind, expected):
    server, snapshot, check = admin_api
    snapshot.side_effect = check.side_effect = kind("http://probe-user:test-private@localhost:10001")

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                     base_url="http://local.invalid", headers={"X-Admin-Key": "owner"}) as client:
            overview, reply = await client.get(ADMIN), await client.post(CHECK)
            assert overview.status_code == 503 and reply.status_code == expected
            assert "test-private" not in overview.text + reply.text

    asyncio.run(exercise())


@pytest.mark.parametrize("n, size", [(134, "small"), (262144, "medium"), (1048576, "large")])
def test_storage_eof_keeps_only_fixed_target_and_bucket(n, size):
    import requests
    from dola_pool.generation.doubao_gen import _upload_error

    host = probe.STORAGE[-1]
    url = "https://" + host + "/upload/v1/private?signature=secret"
    req = requests.Request("POST", url, data=b"a"*n).prepare()
    exc = requests.exceptions.SSLError("SSLEOFError(8, secret)", request=req)
    assert probe.transfer_metadata(exc) == {"target": host.split(".")[0], "size": size}
    error = _upload_error(exc, 1)
    assert error.storage_target == "tos-d-x-hl" and "secret" not in str(error)
    req.url = url.replace(host, "private.example")
    assert probe.transfer_metadata(exc) == {}
