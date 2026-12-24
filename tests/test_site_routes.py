"""Site-scoped login and generation with fake accounts and no upstream traffic."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import config
from dola_pool.network import account_transport, proxy_store
from dola_pool.network.account_proxy_selection import bind_selected_proxy, validate_proxy_ids


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(proxy_store, "DB_PATH", tmp_path / "pool.db")
    monkeypatch.setattr(config, "PROXY", "http://overseas.invalid:8888")
    monkeypatch.setattr(config, "ISOLATE_SHARED_EGRESS", False)


def domestic():
    return proxy_store.create_proxy("cn", "http", "cn.invalid", 8181, site_scope="doubao")["id"]


def seed(name):
    folder = Path("accounts") / name
    folder.mkdir(parents=True)
    (folder / "cookie_state.json").write_text(json.dumps({"cookies_list": [{"domain": ".doubao.com"}]}))


def test_existing_direct_accounts_survive_rebalance_and_default_change():
    from dola_pool.scheduling.browser_pool import BrowserPool
    from dola_pool.identity.doubao_login import proxy_kwargs_for

    names = [f"old{i}" for i in range(12)]
    for name in names:
        seed(name)
    pool = SimpleNamespace(accounts=names + ["other"], _locks={}, site_of=proxy_store.account_site,
                           _ensure_proxy_row=BrowserPool._ensure_proxy_row)
    domestic()
    overseas = proxy_store.create_proxy("jp", "http", "jp.invalid", 8081)["id"]
    assert BrowserPool.rebalance_proxy_bindings(pool)["moved_count"] == 1
    assert proxy_store.get_account_proxy("other")["id"] == overseas
    assert len(BrowserPool.bind_proxies(pool, ["http://jp.invalid:8081"])["skipped"]) == 12
    assert proxy_kwargs_for("new") is None
    assert account_transport.requests_proxy("dola") == config.PROXY
    for name in names:
        assert proxy_store.get_account_proxy(name) is None
        assert account_transport.requests_proxy(name) is None
        assert account_transport.browser_proxy(name) is None
        assert proxy_store.egress_key_for(name) == "direct"


def test_scope_checks_and_blocked_endpoint_changes():
    cn = domestic()
    jp = proxy_store.create_proxy("jp", "http", "jp.invalid", 8081)["id"]
    with pytest.raises(ValueError, match="静态"):
        proxy_store.create_proxy("rotating", "http", "cn.invalid", 8888, mode="dynamic", site_scope="doubao")
    with pytest.raises(ValueError, match="静态"):
        proxy_store.update_proxy(cn, mode="dynamic")
    for site, pid in [("doubao", jp), ("dola", cn)]:
        with pytest.raises(ValueError, match="不匹配"):
            validate_proxy_ids([pid], site=site)
        with pytest.raises(ValueError, match="不匹配"):
            proxy_store.set_account_proxy("sample", pid, site=site)
    bind_selected_proxy("sample", cn, site="doubao")
    seed("sample")
    with pytest.raises(ValueError, match="已绑定"):
        proxy_store.update_proxy(cn, site_scope="dola")
    with pytest.raises(ValueError, match="已绑定"):
        proxy_store.update_proxy(cn, host="other.invalid")
    with pytest.raises(ValueError, match="已绑定"):
        proxy_store.delete_proxy(cn)
    proxy_store.update_proxy(cn, enabled=False)
    from dola_pool.identity.doubao_login import proxy_kwargs_for
    for resolve in (proxy_kwargs_for, account_transport.requests_proxy, account_transport.browser_proxy):
        with pytest.raises(RuntimeError, match="已停用"):
            resolve("sample")


def test_qr_verification_and_generation_keep_the_chosen_route(monkeypatch):
    import server
    from dola_pool.generation import doubao_gen
    from dola_pool.identity import cookie_login, doubao_login
    from dola_pool.scheduling.browser_pool import BrowserPool

    cn = domestic()
    monkeypatch.setattr(server, "pool", Mock(accounts=[]))
    monkeypatch.setattr(server, "JOBS", {})
    monkeypatch.setattr(server, "ADD_ACCOUNT_SEM", asyncio.Semaphore(1))
    monkeypatch.setattr(server, "_admin_auth", lambda _: None)
    monkeypatch.setattr(cookie_login, "browser_backend_available", lambda: (False, "test"))
    seen = []

    async def scan(name, stage):
        assert not Path("accounts", name).exists()
        seen.append(doubao_login.proxy_kwargs_for(name)["server"])
        return [{"name": "sessionid", "domain": ".doubao.com", "value": "test"}]

    def verify(state, proxy):
        seen.append(proxy)
        return True, ""

    monkeypatch.setattr(server, "doubao_login_flow", scan)
    monkeypatch.setattr(doubao_gen, "probe_login", verify)

    async def scenario():
        await server.admin_account_add(server.AccountAdd(
            name="fresh", site="doubao", login_method="qr", proxy_id=cn))
        await server.LOGIN_TASKS["fresh"]

    asyncio.run(scenario())
    assert server.JOBS["fresh"]["status"] == "success"
    assert server.JOBS["fresh"]["verified"]
    seen.extend([BrowserPool._proxy_url_for(None, "fresh"), account_transport.browser_proxy("fresh")])
    assert seen == ["http://cn.invalid:8181"] * 4
    env = proxy_store.login_environment_snapshot(["fresh"])["fresh"]
    assert env["login_proxy_name"] == "cn" and not env["proxy_changed_since_login"]


def test_previous_qr_responses_cannot_replace_fresh_image_or_leak_payloads():
    import base64
    from dola_pool.identity.doubao_login import _attach_qr_network_hooks, _invalidate_qr
    from dola_pool.identity.login.interaction import LoginControl
    state, job, events = {}, {}, {}
    control = LoginControl(job.update)
    page = SimpleNamespace(on=events.__setitem__)
    _attach_qr_network_hooks(page, state, job.update, control.invalidate_qr)

    def request(endpoint):
        req = SimpleNamespace(url="https://example.invalid/passport/web/" + endpoint + "/?token=secret")
        events["request"](req)
        return req

    async def reply(req, http, **data):
        events["response"](SimpleNamespace(request=req, url=req.url, status=http,
            json=AsyncMock(return_value={"data": dict(data, token="secret")})))
        await asyncio.sleep(0)

    async def scenario():
        code = base64.b64encode(b"\x89PNG\r\n\x1a\nfresh").decode()
        old = request("get_qrcode")
        check = request("check_qrconnect")
        control.set_qr("old")
        control.request_refresh()
        control.set_qr("late")
        assert job["qr_image"] is None and control.consume_refresh()
        _invalidate_qr(state, control.invalidate_qr)
        await reply(request("get_qrcode"), 200, qrcode=code)
        await reply(old, 200, qrcode=base64.b64encode(b"\x89PNG\r\n\x1a\nold").decode())
        await reply(check, 200, status="5")
        assert state["data_url"].endswith(code) and not job["qr_scan"]
        await reply(request("check_qrconnect"), 404, error_code=123, message="secret")
        assert job["qr_check"] == {"http": 404, "code": "123"}
        assert "secret" not in repr(job) and code not in repr(job)
    asyncio.run(scenario())


@pytest.mark.parametrize("unreadable", [True, False])
def test_qr_dom_fallback_only_publishes_fresh_images(monkeypatch, unreadable):
    import base64
    from dola_pool.identity import doubao_login as login
    from dola_pool.identity.login.interaction import LoginControl

    job, events, state, pushes = {}, {}, {}, []
    control = LoginControl(job.update)
    page = SimpleNamespace(on=events.__setitem__, locator=Mock())
    login._attach_qr_network_hooks(page, state, job.update, control.invalidate_qr)
    old = b"\x89PNG\r\n\x1a\nprevious"
    new = b"\x89PNG\r\n\x1a\nnew"
    sleep = asyncio.sleep

    async def fetch():
        req = SimpleNamespace(url="https://example.invalid/passport/web/get_qrcode/")
        events["request"](req)
        read = AsyncMock(side_effect=ValueError("bad body")) if unreadable else AsyncMock(return_value={"data": {}})
        events["response"](SimpleNamespace(request=req, url=req.url, status=200, json=read))
        await sleep(0)

    async def refresh(page, force):
        if force:
            assert job.get("qr_image") is None
            await fetch()
            return "clicked"
        return ""

    async def capture(page):
        if capture.calls:
            assert job.get("qr_image") is None
        capture.calls += 1
        return old if capture.calls <= 2 else new

    capture.calls = 0

    def publish(url):
        pushes.append(base64.b64decode(url.split(",")[1]))
        control.set_qr(url)

    monkeypatch.setattr(login, "_capture_qr_image", capture)
    monkeypatch.setattr(login, "_refresh_qr", refresh)
    monkeypatch.setattr(login, "_find_login_dialog", AsyncMock(return_value=None))
    monkeypatch.setattr(login, "_try_login_dialog", AsyncMock(return_value=True))
    monkeypatch.setattr(login, "_is_qr_scanned", AsyncMock(return_value=False))
    monkeypatch.setattr(login, "_collect_settled_cookies", AsyncMock(return_value=[]))
    monkeypatch.setattr(login, "QR_POLL_SECONDS", 0)
    monkeypatch.setattr(login.asyncio, "sleep", AsyncMock())
    context = SimpleNamespace(pages=[page], cookies=AsyncMock(side_effect=[
        [], [], [], [{"name": "sessionid", "value": "fake"}]]))
    manual = iter([False, True, False])

    async def run():
        await fetch()
        await login._wait_for_login(context, page, qr_state=state, on_qr=publish,
            refresh_requested=lambda: next(manual), invalidate_qr=control.invalidate_qr)

    asyncio.run(run())
    assert pushes == [old, new]
    assert job["qr_refreshes"] == 1
