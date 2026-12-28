"""不访问豆包，不调用生产服务；真实本地 TLS 和原有员工 HTTP 接口。"""
import asyncio
import secrets
import time

import aiohttp
import pytest

import server
from dola_pool.identity.doubao_login import DoubaoLoginError
from dola_pool.identity.login.interaction import LoginControl
from dola_pool.network import proxy_store
from dola_pool.phone_workers.agent import Agent, parse_invite
from dola_pool.phone_workers import hub as module
from dola_pool.phone_workers.hub import Hub
from test_employee_access import pool, login, request, create, start, cookies
from test_task_deadline import _run

BASE = "/phone-devices"


async def wait_until(check, timeout=5):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(.01)


async def connect(hub, session, cfg=None, **extra):
    if not cfg:
        cfg = parse_invite(hub.registry.invite(hub.prefix, 2))
    url = f"wss://{cfg['host']}:{cfg['port']}/v1/phone"
    ws = await session.ws_connect(url, ssl=aiohttp.Fingerprint(bytes.fromhex(cfg["pin"])))
    msg = dict(op="hello", version=1, pilot=False, name="test", key=cfg["key"], invite=cfg["invite"])
    msg.update(extra)
    await ws.send_json(msg)
    result = await ws.receive_json(timeout=3)
    if result["op"] == "welcome":
        await ws.send_json(dict(op="beat", cpu=11, memory=20, paused=False, active=0))
        assert (await ws.receive_json(timeout=3))["op"] == "ack"
    return ws, result


def test_pairing_certificate_role_and_revocation(pool, tmp_path, monkeypatch):
    async def run():
        owner = await login("admin")
        staff = await create(owner)
        await request(staff, "GET", BASE, status=403)
        await request(owner, "GET", BASE, status=409)
        hub = Hub(tmp_path / "h")
        await hub.start("127.0.0.1", 0)
        monkeypatch.setattr(server.app.state, "phone_hub", hub, raising=False)
        try:
            await request(staff, "POST", BASE + "/invite", {}, status=403)
            await request(owner, "POST", BASE + "/invite", {"limit": 0}, status=422)
            body = await request(owner, "POST", BASE + "/invite", {"limit": 2})
            cfg = parse_invite(body["invite"])
            async with aiohttp.ClientSession() as s:
                with pytest.raises(aiohttp.ServerFingerprintMismatch):
                    await connect(hub, s, {**cfg, "pin": "00" * 32})
                _, rejected = await connect(hub, s, cfg, pilot=True)
                assert rejected["op"] == "rejected"
                ws, msg = await connect(hub, s, cfg)
                assert msg["op"] == "welcome"
                _, retry = await connect(hub, s, cfg)
                assert retry["op"] == "retry" and len(hub.connections) == 1
                _, rejected = await connect(hub, s, cfg, key=secrets.token_urlsafe(32))
                assert rejected["op"] == "rejected"
                view = await request(owner, "GET", BASE)
                assert len(view["devices"]) == 1 and "digest" not in str(view)
                for secret in [cfg["key"], cfg["invite"]]:
                    assert secret not in str(view) and secret not in hub.registry.path.read_text()
                dev = view["devices"][0]["id"]
                await request(staff, "POST", BASE + "/" + dev, {"remove": True}, 403)
                await request(owner, "POST", BASE + "/" + dev, {"paused": True})
                assert not hub.choose(set())
                await request(owner, "POST", BASE + "/local", {"limit": 0})
                await request(owner, "POST", BASE + "/" + dev, {"remove": True})
                assert not hub.connections and not hub.registry.entries
                _, rejected = await connect(hub, s, cfg)
                assert rejected["op"] == "rejected"
                await ws.close()
        finally:
            await hub.close()
    _run(run())


def test_pre_gate_drop_post_gate_uncertainty_and_private_results(tmp_path, monkeypatch):
    async def run():
        hub = Hub(tmp_path)
        await hub.start("127.0.0.1", 0)
        local = []
        async def home():
            local.append(1)
            return "mac"
        async def dispatch():
            return await hub.run("13800000000", LoginControl(lambda **_: None),
                                 {"server": "http://a:1"}, local=home)
        try:
            async with aiohttp.ClientSession() as session:
                ws, _ = await connect(hub, session)
                task = asyncio.create_task(dispatch())
                assert (await ws.receive_json(timeout=3))["op"] == "start"
                waiter = asyncio.create_task(dispatch())
                await asyncio.sleep(.03)
                assert not waiter.done() and len(hub.tasks) == 1
                waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiter
                assert len(hub.proxies) == 1
                await ws.close()
                assert await asyncio.wait_for(task, 3) == "mac"
                second, _ = await connect(hub, session)
                task = asyncio.create_task(dispatch())
                job = (await second.receive_json(timeout=3))["id"]
                await second.send_json(dict(id=job, op="gate"))
                assert (await second.receive_json(timeout=3))["op"] == "permit"
                foreign, _ = await connect(hub, session)
                await foreign.send_json(dict(id=job, op="result", cookies=cookies()))
                assert not (await foreign.receive_json(timeout=3))["accepted"]
                assert not task.done()
                await second.close()
                await wait_until(lambda: hub.tasks[job].disconnected is not None)
                hub.tasks[job].disconnected -= 30
                with pytest.raises(DoubaoLoginError, match="未自动重发"):
                    await asyncio.wait_for(task, 3)
                assert local == [1] and not hub.proxies and not hub.tasks
        finally:
            await hub.close()
    _run(run())


def test_late_result_same_device_once_and_cancel(tmp_path):
    async def run():
        hub = Hub(tmp_path)
        await hub.start("127.0.0.1", 0)
        cfg = parse_invite(hub.registry.invite(hub.prefix, 1))
        try:
            async with aiohttp.ClientSession() as session:
                ws, _ = await connect(hub, session, cfg)
                async def login_job():
                    return await hub.run("13800000000", LoginControl(lambda **_: None), {"server": "http://a:1"})
                task = asyncio.create_task(login_job())
                job = (await ws.receive_json(timeout=2))["id"]
                await ws.send_json(dict(id=job, op="gate"))
                assert (await ws.receive_json(timeout=2))["op"] == "permit"
                await ws.close()
                await wait_until(lambda: not hub.connections)
                ws, _ = await connect(hub, session, cfg)
                packet = dict(id=job, op="result", cookies=cookies())
                await ws.send_json(packet)
                assert await asyncio.wait_for(task, 2) == cookies()
                assert (await ws.receive_json(timeout=2))["accepted"]
                await ws.send_json(packet)
                assert not (await ws.receive_json(timeout=2))["accepted"]
                task = asyncio.create_task(login_job())
                job = (await ws.receive_json(timeout=2))["id"]
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                cancel = await ws.receive_json(timeout=2)
                assert cancel["op"] == "cancel" and cancel["id"] == job
                assert not hub.tasks and not hub.proxies
        finally:
            await hub.close()
    _run(run())


def test_employee_remote_control_and_verified_publication(pool, tmp_path, monkeypatch):
    async def run():
        record = proxy_store.create_proxy("测试", "http", "192.0.2.44", 9988, site_scope="doubao")
        proxy_store.update_proxy(record["id"], auto_assign=True)
        owner = await login("admin")
        staff = await create(owner)
        other = await create(owner, "other")
        hub = Hub(tmp_path / "service")
        await hub.start("127.0.0.1", 0)
        monkeypatch.setattr(server.app.state, "phone_hub", hub, raising=False)
        cfg = parse_invite(hub.registry.invite(hub.prefix, 1))
        seen = []
        async def execute(name, number, control):
            assert control.worker_proxy == {"server": "http://192.0.2.44:9988"}
            assert control.phone_trace is None
            await control.before_sms()
            await control.before_sms()
            seen.append(name)
            assert await control.ask("code", "测试", 5) == "456781"
            return cookies()
        monkeypatch.setattr(module, "DEAD", 15)
        monkeypatch.setattr("dola_pool.identity.doubao_phone.doubao_phone_flow", execute)
        agent = Agent(cfg, metrics=lambda: (10, 20))
        task = asyncio.create_task(agent.run())
        try:
            await wait_until(lambda: hub.choose(set()))
            async def attempt(name, phone):
                path = await start(staff, dict(name=name, method="phone", phone=phone, terms_accepted=True))
                await wait_until(lambda: server.JOBS[name].get("challenge") or server.JOBS[name]["status"] != "running")
                progress = await request(staff, "GET", path)
                assert "challenge" in progress, progress
                assert "worker_id" not in progress and "proxy" not in progress
                answer = dict(action="answer", challenge_id=progress["challenge"]["id"], code="456781")
                await request(other, "POST", path, answer, 404)
                await request(staff, "POST", path, dict(answer, challenge_id="stale"), 409)
                await request(staff, "POST", path, answer)
                await asyncio.gather(*list(server.LOGIN_TASKS.values()))
                return await request(staff, "GET", path)
            assert (await attempt("first", "13800000001"))["status"] == "success"
            assert (await attempt("second", "13800000002"))["phase"] == "duplicate"
            monkeypatch.setattr("dola_pool.generation.doubao_gen.inspect_employee_login",
                                lambda *args: (True, "mismatch"))
            bad = await attempt("third", "13800000003")
            assert bad["status"] == "failed" and "号码不符" in bad["error"]
            assert len(pool.accounts) == 1 and len(set(seen)) == 3
            assert proxy_store.list_proxies()[0]["reserved_count"] == 0
            assert not hub.tasks
            for file in (tmp_path / "phone_diagnostics").glob("*.log"):
                assert all(s not in file.read_text() for s in ("456781", "13800000001", "sessionid=sample"))
        finally:
            agent.stop.set()
            await task
            await hub.close()
    _run(run())


def test_worker_cannot_complete_without_permit_and_expiry(tmp_path):
    async def run():
        hub = Hub(tmp_path)
        await hub.start("127.0.0.1", 0)
        try:
            async with aiohttp.ClientSession() as session:
                cfg = parse_invite(hub.registry.invite(hub.prefix, 2))
                hub.registry.invites[cfg["invite"]] = (0, 2)
                ws, reply = await connect(hub, session, cfg)
                assert reply["op"] == "rejected"
                ws, _ = await connect(hub, session)
                device = hub.choose(set())
                link = hub.connections[device]
                link.seen -= 31
                assert hub.choose(set()) is None
                link.seen = time.monotonic()
                link.memory = 99
                assert hub.choose(set()) is None
                link.memory = 20
                task = asyncio.create_task(hub.run("13800000000", LoginControl(lambda **_: None),
                                                   {"server": "http://a:1"}))
                job = (await ws.receive_json(timeout=2))["id"]
                await ws.send_json(dict(id=job, op="result", cookies=cookies()))
                with pytest.raises(DoubaoLoginError):
                    await task
        finally:
            await hub.close()
    _run(run())


def test_local_fallback_no_listener_and_non_http_proxy(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from dola_pool.phone_workers import integration

    async def run():
        app = FastAPI()
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("DOLA_PHONE_WORKER_HOST", raising=False)
        await integration.startup(app)
        assert not hasattr(app.state, "phone_hub") and not (tmp_path / "data").exists()
        monkeypatch.setenv("DOLA_PHONE_WORKER_HOST", "0.0.0.0")
        await integration.startup(app)
        assert not hasattr(app.state, "phone_hub")
        hub = Hub(tmp_path / "hub")
        await hub.start("127.0.0.1", 0)
        monkeypatch.setenv("DOLA_PHONE_WORKER_HOST", "127.0.0.1")
        monkeypatch.setenv("DOLA_PHONE_WORKER_PORT", hub.prefix.split("|")[1])
        try:
            await integration.startup(app)
            assert not hasattr(app.state, "phone_hub")
            async with aiohttp.ClientSession() as session:
                await connect(hub, session)
                async def local():
                    return "local"
                assert await hub.run("13800000000", LoginControl(lambda **_: None),
                                     {"server": "socks5://a:1234"}, local=local) == "local"
                assert not hub.local_active and not hub.tasks
        finally:
            await hub.close()
    _run(run())


def test_concurrent_proxy_wait_and_worker_limit(tmp_path):
    async def run():
        hub = Hub(tmp_path / "hub")
        await hub.start("127.0.0.1", 0)
        try:
            async with aiohttp.ClientSession() as session:
                ws, _ = await connect(hub, session)
                device = hub.choose(set())
                await hub.configure(device, limit=1)
                assert (await ws.receive_json(timeout=2))["limit"] == 1
                async def dispatch(number):
                    return await hub.run(number, LoginControl(lambda **_: None), {"server": "http://a:1"})
                t1 = asyncio.create_task(dispatch("13800000001"))
                first = await ws.receive_json(timeout=2)
                assert not hub.choose(set())
                t2 = asyncio.create_task(dispatch("13800000002"))
                await asyncio.sleep(.02)
                assert len(hub.proxies) == 1 and not t2.done()
                await ws.send_json(dict(id=first["id"], op="error", reason="login", detail="private detail"))
                with pytest.raises(DoubaoLoginError, match="未许可发送短信"):
                    await t1
                assert not (await ws.receive_json(timeout=2))["accepted"]
                second = await ws.receive_json(timeout=2)
                assert second["phone"] == "13800000002" and second["id"] != first["id"]
                t2.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await t2
                assert not hub.proxies and not hub.tasks
        finally:
            await hub.close()
    _run(run())


def test_remote_progress_only_shares_known_messages():
    seen = {}
    control = LoginControl(seen.update)
    Hub.progress(control, dict(stage="sensitive", payload="not allowed"))
    assert seen == {}
    with pytest.raises(ValueError):
        Hub.progress(control, dict(phone_mfa="unknown"))
    with pytest.raises(ValueError):
        Hub.progress(control, dict(phone_mfa="scan", mfa_expires_at=1, qr_image="https://example.invalid/"))
    Hub.progress(control, dict(phone_mfa="scan", mfa_expires_at=1, qr_image="data:image/png;base64,iVBORw0KGgo="))
    assert seen["phone_mfa"] == "scan" and seen["qr_image"].startswith("data:image/png")
    Hub.progress(control, dict(phone_mfa=None, stage="private"))
    assert seen["qr_image"] is None and "private" not in str(seen)


def test_mac_local_proxy_never_sent_to_windows(tmp_path):
    async def run():
        hub = Hub(tmp_path / "hub")
        await hub.start("127.0.0.1", 0)
        try:
            async with aiohttp.ClientSession() as session:
                await connect(hub, session)
                assert hub.choose(set())

                async def local():
                    return "mac"

                for host in ("127.0.0.1", "127.3.2.1", "127.1", "localhost", "LOCALHOST.",
                             "proxy.localhost", "[::1]", "[::ffff:127.0.0.1]", "0.0.0.0", "169.254.2.3"):
                    async def dispatch():
                        return await hub.run("13800000000", LoginControl(lambda **_: None),
                                             {"server": f"http://{host}:9988"}, local=local)
                    await hub.configure("local", limit=1)
                    assert await asyncio.wait_for(dispatch(), 1) == "mac"
                    await hub.configure("local", limit=0)
                    with pytest.raises(DoubaoLoginError, match="只支持本机"):
                        await asyncio.wait_for(dispatch(), 1)
                assert not hub.local_active and not hub.tasks and not hub.proxies
        finally:
            await hub.close()
    _run(run())
