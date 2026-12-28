"""使用隔离的 HTTPS 网关、内层 WSS 及模拟任务，不访问公网或真实登录。"""
import asyncio
from contextlib import asynccontextmanager
import json
import secrets
import socket
import ssl
import time
from types import SimpleNamespace

import aiohttp
from fastapi import FastAPI
import pytest
import uvicorn

from dola_pool.phone_workers import integration, relay
from dola_pool.identity.login.interaction import LoginControl
from dola_pool.phone_workers.agent import Agent, parse_invite
from dola_pool.phone_workers.hub import Hub
from test_task_deadline import _run


async def eventually(check, timeout=8):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(.03)


@asynccontextmanager
async def gateway(tmp_path, monkeypatch, *, enabled=True):
    app = FastAPI()
    hub = Hub(tmp_path)
    # 这个局域网地址不属于测试主机。中转不能依赖该地址绑定成功。
    await hub.start("192.168.255.254", 0, relay=True)
    if not enabled:
        hub.relay_port = None
    app.state.phone_hub = hub
    app.include_router(integration.router(app, None))
    from dola_pool.phone_workers.devices import server_context
    outer = tmp_path / "gateway"
    outer.mkdir()
    server_context(outer, "127.0.0.1")
    pem = str(outer / "server.pem")
    monkeypatch.setattr(aiohttp.connector, "_SSL_CONTEXT_VERIFIED", ssl.create_default_context(cafile=pem))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        config = uvicorn.Config(app, ssl_certfile=pem, ssl_keyfile=pem, lifespan="off", log_level="error")
        server = uvicorn.Server(config)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            await eventually(lambda: server.started)
            yield hub, f"wss://127.0.0.1:{port}/phone-relay"
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 6)
            await hub.close()


def test_relay_dual_tls_existing_device_reconnect_and_revocation(tmp_path, monkeypatch):
    async def run():
        async with gateway(tmp_path, monkeypatch) as (hub, url):
            cfg = parse_invite(hub.registry.invite(hub.prefix, 17))
            # 内网路径不可用，必须走中转。
            cfg.update(host="127.0.0.1", port=1)
            agent = Agent(cfg, relay=url, metrics=lambda: (8, 20))
            task = asyncio.create_task(agent.run())
            try:
                await eventually(lambda: hub.choose(set()))
                device = hub.choose(set())
                first = hub.connections[device]
                assert first.relayed and "invite" not in cfg
                assert hub.relay_count == 1 and agent.limit == 17
                assert hub.snapshot()["devices"][0]["relayed"]
                await hub.configure(device, limit=15)
                await eventually(lambda: agent.limit == 15)
                # 穿过两层 TLS 和多个二进制帧，检查许可、模拟验证码、结果回执。
                cookies = [{"name": "synthetic", "value": "a" * (relay.CHUNK * 3)}]

                async def simulate(name, number, control):
                    await control.before_sms()
                    assert await control.ask("code", "模拟", 5) == "123456"
                    return cookies

                monkeypatch.setattr("dola_pool.identity.doubao_phone.doubao_phone_flow", simulate)
                control = LoginControl(lambda **kw: None)
                login = asyncio.create_task(hub.run("13800000000", control, {"server": "http://example.invalid:8888"}))
                await eventually(lambda: control.challenge_id)
                control.submit(control.challenge_id, "123456")
                assert await asyncio.wait_for(login, 4) == cookies
                await eventually(lambda: agent.success == 1)
                await first.ws.close()
                await eventually(lambda: hub.choose(set()) == device and hub.connections[device] is not first)
                assert len(hub.registry.entries) == 1 and hub.connections[device].relayed
                assert cfg["key"] not in json.dumps(hub.snapshot())
                await hub.configure(device, remove=True)
                await eventually(lambda: not hub.relay_count)
                async with aiohttp.ClientSession() as client:
                    with pytest.raises((TypeError, ConnectionError)):
                        async with relay.tunnel(client, url, cfg):
                            pytest.fail("revoked")
            finally:
                agent.stop.set()
                await asyncio.wait_for(task, 5)
    _run(run())


def test_relay_rejects_browser_unknown_expired_and_bad_pin(tmp_path, monkeypatch):
    async def run():
        async with gateway(tmp_path, monkeypatch) as (hub, url), aiohttp.ClientSession() as client:
            for address, kwargs in [(url, {"origin": "https://example.org"}), (url + "?port=22", {})]:
                with pytest.raises(aiohttp.WSServerHandshakeError) as e:
                    await client.ws_connect(address, **kwargs)
                assert e.value.status == 403
            async with client.ws_connect(url) as ws:
                assert len(await ws.receive_bytes()) == 32
                await ws.send_bytes(secrets.token_bytes(32))
                assert (await ws.receive()).data == 1008
            cfg = parse_invite(hub.registry.invite(hub.prefix, 1))
            hub.registry.invites[cfg["invite"]] = (time.monotonic() - 1, 1)
            with pytest.raises((TypeError, ConnectionError)):
                async with relay.tunnel(client, url, cfg):
                    pytest.fail("expired invite")
            cfg = parse_invite(hub.registry.invite(hub.prefix, 1))
            agent = Agent({**cfg, "pin": "00" * 32, "port": 1}, relay=url)
            await asyncio.wait_for(agent.run(), 5)
            assert "身份不匹配" in agent.state
            assert not hub.connections and not hub.registry.entries and cfg["invite"] in hub.registry.invites
            await eventually(lambda: hub.relay_count == 0)
    _run(run())


def test_relay_disabled_preserves_direct_connection(tmp_path, monkeypatch):
    async def run():
        async with gateway(tmp_path, monkeypatch, enabled=False) as (hub, url):
            async with aiohttp.ClientSession() as client:
                with pytest.raises(aiohttp.WSServerHandshakeError):
                    await client.ws_connect(url)
            cfg = parse_invite(hub.registry.invite(hub.prefix, 2))
            # 把回环测试端口视作备用局域网地址，仅替换 agent 模块内的选路判断。
            monkeypatch.setattr("dola_pool.phone_workers.agent.ipaddress",
                                SimpleNamespace(ip_address=lambda _: SimpleNamespace(is_loopback=False)))
            cfg["host"] = "127.0.0.1"
            agent = Agent(cfg, relay=url, metrics=lambda: (8, 20))
            task = asyncio.create_task(agent.run())
            try:
                await eventually(lambda: hub.choose(set()))
                assert not hub.connections[hub.choose(set())].relayed and hub.relay_count == 0
            finally:
                agent.stop.set()
                await asyncio.wait_for(task, 5)
    _run(run())


@pytest.mark.parametrize("url", ["ws://a/phone-relay", "wss://a/admin", "wss://x:y@a/phone-relay",
                                 "wss://a/phone-relay?id=1", "wss:///phone-relay"])
def test_relay_url_is_secure_and_dedicated(url):
    with pytest.raises(ValueError):
        relay.relay_url(url)
