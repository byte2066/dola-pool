"""参考图 DNS 只用模拟解析和回环 HTTP，禁止访问外网。"""
import asyncio
import errno
import io
import shutil
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

from dola_pool.media import references as media
from dola_pool.tasks.store import TaskStore


HOST = "images.test"
PUBLIC = "8.8.8.8"
URL = f"https://{HOST}/ref.png"


@pytest.fixture()
def lookup(monkeypatch):
    resolve = Mock(return_value=[PUBLIC])
    monkeypatch.setattr(media, "awaitable_getaddrinfo", resolve)
    monkeypatch.setattr(media.config, "PROXY", "")
    return resolve


def test_transient_dns_failure_recovers_and_reuses_same_host(lookup):
    lookup.side_effect = [socket.gaierror(socket.EAI_AGAIN, "again"), [PUBLIC]]
    urls = [f"https://{HOST}/{i}.png" for i in range(9)]
    assert asyncio.run(media.validate_reference_urls(urls + [urls[0]])) == urls
    assert [call.args for call in lookup.call_args_list] == [(HOST,)] * 2


@pytest.mark.parametrize("error", [TimeoutError(), socket.gaierror(socket.EAI_NONAME, "unknown")])
def test_dns_failure_is_bounded_and_next_request_can_recover(lookup, error):
    lookup.side_effect = error
    with pytest.raises(ValueError, match=f"无法解析参考图片域名: {HOST}"):
        asyncio.run(media.validate_reference_urls([URL]))
    assert lookup.call_count == 3
    lookup.side_effect = None
    assert asyncio.run(media.validate_reference_urls([URL])) == [URL]
    assert lookup.call_count == 4


def test_sync_validation_retries_empty_result(lookup):
    lookup.side_effect = [[], [PUBLIC]]
    assert media.validate_public_url(URL) == URL
    assert lookup.call_count == 2


def test_normalized_dns_name_reused_across_paths_and_ports(lookup):
    urls = ["https://多名.com/one", "http://XN--EQR70J.com:8080/two"]
    assert asyncio.run(media.validate_reference_urls(urls)) == urls
    lookup.assert_called_once_with("xn--eqr70j.com")


@pytest.mark.parametrize("invalid", [f"https://user:pass@{HOST}/b", f"file://{HOST}/b",
                                     "http://127.0.0.1/b", "http://[::1]/b"])
def test_reuse_still_checks_each_url(lookup, invalid):
    with pytest.raises(ValueError):
        asyncio.run(media.validate_reference_urls([URL, invalid]))
    lookup.assert_called_once_with(HOST)


def test_download_rechecks_after_submission_and_rejects_mixed_dns_without_retry(lookup):
    lookup.side_effect = [[PUBLIC], [PUBLIC, "10.0.0.1"]]

    async def scenario():
        refs = await media.validate_reference_urls([URL])
        with pytest.raises(ValueError, match="内网或保留地址"):
            await media.download_reference_images(refs, "changed")

    asyncio.run(scenario())
    assert lookup.call_count == 2


@pytest.mark.parametrize("redirect", [HOST, "cdn.test", "private.test"])
def test_download_reuses_checked_ips_and_validates_redirects(lookup, monkeypatch, redirect):
    buf = io.BytesIO()
    Image.new("RGB", (2, 2)).save(buf, format="PNG")
    hits = []
    lookup.side_effect = lambda host: ["::1"] if host == "private.test" else [PUBLIC]

    async def handle(request):
        hits.append((request.host, request.path))
        if request.path == "/start":
            raise web.HTTPFound(f"http://{redirect}:{request.url.port}/end")
        return web.Response(body=buf.getvalue())

    async def scenario():
        app = web.Application()
        app.router.add_get("/{name}", handle)
        async with TestServer(app) as server:
            loop = asyncio.get_running_loop()
            connect = loop.sock_connect

            async def local_connect(sock, address):
                assert address == (PUBLIC, server.port)
                await connect(sock, ("127.0.0.1", server.port))

            async def unexpected_lookup(*args, **kwargs):
                pytest.fail("HTTP 直连不应再次解析已校验的域名")

            monkeypatch.setattr(loop, "sock_connect", local_connect)
            monkeypatch.setattr(loop, "getaddrinfo", unexpected_lookup)
            origin = f"{HOST}:{server.port}"
            urls = [f"http://{origin}/{name}" for name in ("first", "start")]
            if redirect == "private.test":
                with pytest.raises(ValueError, match="内网或保留地址"):
                    await media.download_reference_images(urls, "private")
                assert hits == [(origin, "/first"), (origin, "/start")]
            else:
                root, paths = await media.download_reference_images(urls, "dns")
                try:
                    assert [Path(p).read_bytes() for p in paths] == [buf.getvalue()] * 2
                    assert hits == [(origin, "/first"), (origin, "/start"),
                                    (f"{redirect}:{server.port}", "/end")]
                finally:
                    shutil.rmtree(root)
        assert [call.args[0] for call in lookup.call_args_list] == (
            [HOST] if redirect == HOST else [HOST, redirect])

    asyncio.run(scenario())


def test_proxy_failure_falls_back_using_checked_origin(lookup, monkeypatch):
    async def scenario():
        monkeypatch.setattr(media.config, "PROXY", "http://proxy.test:7890")
        attempts = []

        async def proxy_dns(self, host, port, family):
            assert (host, port) == ("proxy.test", 7890)
            attempts.append("proxy")
            raise socket.gaierror(socket.EAI_AGAIN, "proxy unavailable")

        async def direct_connect(sock, address):
            assert address == (PUBLIC, 443)
            attempts.append("direct")
            raise ConnectionRefusedError(errno.ECONNREFUSED, "offline")

        monkeypatch.setattr(media.aiohttp.ThreadedResolver, "resolve", proxy_dns)
        monkeypatch.setattr(asyncio.get_running_loop(), "sock_connect", direct_connect)
        with pytest.raises(ValueError, match="offline"):
            await media.download_reference_images([URL], "proxy")
        assert attempts == ["proxy", "direct"]
        lookup.assert_called_once_with(HOST)

    asyncio.run(scenario())


@pytest.mark.parametrize("recovered", [True, False])
def test_dns_retry_does_not_resubmit_video(lookup, monkeypatch, tmp_path, recovered):
    import server

    failure = socket.gaierror(socket.EAI_AGAIN, "again")
    lookup.side_effect = [failure, [PUBLIC]] if recovered else failure
    db = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", db)
    monkeypatch.setattr(server, "save_reference_thumbnails", lambda *a: [])
    monkeypatch.setattr(server, "_prune_downloads", lambda: None)
    submitted = []

    async def fake_download(session, url, dest, **kwargs):
        dest.write_bytes(b"fixture")
        return dest

    async def generate(*args, **kwargs):
        submitted.append([p.read_bytes() for p in map(Path, kwargs["reference_image_paths"])])
        raise ValueError("模拟生成端拒绝")

    monkeypatch.setattr(media, "download_one_image", fake_download)
    monkeypatch.setattr(server, "pool", SimpleNamespace(generate_video=generate))
    model = "doubao-seedance-2.0-fast"
    urls = [f"https://{HOST}/{i}.png" for i in range(9)]
    try:
        db.create("dns", model, "prompt", "9:16", 8)
        asyncio.run(server._run_task("dns", model, "prompt", "9:16", 8, urls, {}))
        assert submitted == ([[b"fixture"] * 9] if recovered else [])
        assert lookup.call_count == (2 if recovered else 3)
        assert db.get("dns")["error"] == ("模拟生成端拒绝" if recovered else f"无法解析参考图片域名: {HOST}")
    finally:
        db._conn.close()
