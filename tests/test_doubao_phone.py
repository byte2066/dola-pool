"""手机号添加任务仅使用测试号码，所有浏览器和上游请求都在本地替代。"""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException

from dola_pool.identity.login.interaction import LoginTimeout


@pytest.fixture
def srv(tmp_path, monkeypatch):
    import server

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(server.proxy_store, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(server, "pool", Mock(accounts=[]))
    monkeypatch.setattr(server, "ADD_ACCOUNT_SEM", asyncio.Semaphore(1))
    monkeypatch.setattr(server, "ADD_SEM_HOLDER", {"what": ""})
    for attr in ("JOBS", "LOGIN_CONTROLS", "LOGIN_TASKS"):
        monkeypatch.setattr(server, attr, {})
    monkeypatch.setattr(server, "get_account_proxy", lambda name: None)
    monkeypatch.setattr(server, "validate_proxy_ids", Mock())
    monkeypatch.setattr(server, "bind_selected_proxy", Mock())
    monkeypatch.setattr(server, "set_account_proxy", Mock())
    monkeypatch.setattr(server.cred_store, "store", Mock(side_effect=AssertionError))
    monkeypatch.setattr(server, "import_cookie_account", AsyncMock(return_value={"verified": True}))
    monkeypatch.delenv("DOLA_DOUBAO_QR_HEADLESS", raising=False)

    def admin(key):
        if key != "test":
            raise HTTPException(401)

    monkeypatch.setattr(server, "_admin_auth", admin)
    return server


def request(srv, **changes):
    data = dict(name="mobile", site="doubao", login_method="phone", phone="+86 138-0000-0000",
                terms_accepted=True, proxy_id="domestic")
    return srv.AccountAdd(**{**data, **changes})


@pytest.mark.parametrize("bad", [
    {"site": "dola"}, {"phone": ""}, {"phone": "+1 13800000000"}, {"phone": "12345678901"},
    {"phone": "1380000000a"}, {"phone": "1380000000１"}, {"terms_accepted": False},
    {"email": "test@example.invalid"}, {"password": "pwd"}, {"totp": "otp"},
    {"cookies": "sessionid=test"}, {"cookie_skip_verify": True}, {"login_method": "qr"},
    {"login_method": "cookie", "cookies": "sessionid=test"},
])
def test_reject_invalid_phone_requests_before_start(srv, bad):
    with pytest.raises(HTTPException) as error:
        asyncio.run(srv.admin_account_add(request(srv, **bad), "test"))
    assert error.value.status_code == 400
    assert not srv.JOBS and not srv.LOGIN_TASKS
    srv.bind_selected_proxy.assert_not_called()


@pytest.mark.parametrize("name", ["13800000000(验证码)", "13800000000（工作）", "中" * 32])
def test_phone_account_name_survives_job_and_cleanup(srv, monkeypatch, name):
    login = AsyncMock(side_effect=LoginTimeout("测试结束"))
    monkeypatch.setattr(srv, "doubao_phone_flow", login)
    monkeypatch.setattr(srv.cred_store, "delete", Mock())

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=srv.app),
                                     base_url="http://test", headers={"X-Admin-Key": "test"}) as client:
            response = await client.post("/api/admin/accounts", json=request(srv, name=name).model_dump())
            assert response.status_code == 202
            async with asyncio.timeout(3):
                while name in srv.LOGIN_TASKS:
                    await asyncio.sleep(0.005)
            assert login.await_args.args[:2] == (name, "13800000000")
            jobs = (await client.get("/api/admin/jobs")).json()["jobs"]
            assert jobs[name]["status"] == "failed"
            assert (await client.delete(f"/api/admin/jobs/{name}")).status_code == 200
            srv.pool.delete_account.assert_called_once_with(name)
            assert name not in srv.JOBS

    asyncio.run(scenario())


@pytest.mark.parametrize("name", ["", "中" * 33, "../备注", "号\\码", "名字\n", "号'码", "号 码"])
def test_invalid_account_name_rejected_before_login(srv, name):
    with pytest.raises(HTTPException) as exc:
        asyncio.run(srv.admin_account_add(request(srv, name=name), "test"))
    assert exc.value.status_code == 400 and "账号名" in exc.value.detail
    assert not srv.JOBS and not srv.LOGIN_TASKS


def test_phone_needs_admin_and_uses_same_display_requirements_as_qr(srv, monkeypatch):
    with pytest.raises(HTTPException) as error:
        asyncio.run(srv.admin_account_add(request(srv), None))
    assert error.value.status_code == 401
    monkeypatch.setattr(srv.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert "unavailable" not in srv._login_catalog()["doubao"]["methods"]["phone"]
    monkeypatch.setenv("DOLA_DOUBAO_QR_HEADLESS", "0")
    assert "图形桌面" in srv._login_catalog()["doubao"]["methods"]["phone"]["unavailable"]
    with pytest.raises(HTTPException) as error:
        asyncio.run(srv.admin_account_add(request(srv), "test"))
    assert error.value.status_code == 409 and not srv.JOBS


@pytest.mark.parametrize("digits,code", [(4, "0123"), (6, "001234"), (None, "012345")])
def test_answer_only_once_and_save_after_official_login(srv, monkeypatch, digits, code):
    cookies = [{"name": "sessionid", "value": "fake-session", "domain": ".doubao.com"}]

    async def login(name, phone, control):
        srv.bind_selected_proxy.assert_called_once_with(name, "domestic", site="doubao")
        assert phone == "13800000000"
        assert await control.ask("code", "等待短信", 10, code_length=digits) == code
        return cookies

    monkeypatch.setattr(srv, "doubao_phone_flow", login)

    async def scenario():
        body = request(srv)
        assert body.phone not in repr(body)
        assert (await srv.admin_account_add(body, "test"))["job"] == "running"
        task = srv.LOGIN_TASKS["mobile"]
        job = srv.JOBS["mobile"]
        async with asyncio.timeout(3):
            while not job.get("challenge"):
                await asyncio.sleep(0.005)
        assert job["phase"] == "waiting_user" and job["cancellable"] and not job["retryable"]
        assert not job["email"] and "13800000000" not in json.dumps(job)
        key = job["challenge"]["id"]
        assert job["challenge"].get("code_length", 6) == digits
        srv.import_cookie_account.assert_not_called()
        for token, answer, status in [
            (None, dict(challenge_id=key, code=code), 401),
            ("test", dict(challenge_id="wrong", code=code), 409),
            ("test", dict(challenge_id=key, code="000"), 409),
            ("test", dict(challenge_id=key, age_confirmed=True), 409),
            ("test", dict(challenge_id=key, code="0000" if digits == 6 else "abcdef"), 409),
        ]:
            with pytest.raises(HTTPException) as exc:
                await srv.admin_login_answer("mobile", srv.LoginAnswer(**answer), token)
            assert exc.value.status_code == status
        answer = srv.LoginAnswer(challenge_id=key, code=code)
        assert f"code='{code}'" not in repr(answer)
        await srv.admin_login_answer("mobile", answer, "test")
        with pytest.raises(HTTPException) as exc:
            await srv.admin_login_answer("mobile", answer, "test")
        assert exc.value.status_code == 409 and not job["challenge"]
        await task
        assert job["verified"] and job["status"] == "success"
        assert not srv.LOGIN_TASKS and not srv.LOGIN_CONTROLS
        assert not any(secret in json.dumps(job) for secret in ("13800000000", "fake-session", f'"{code}"'))
        srv.import_cookie_account.assert_awaited_once_with("mobile", cookies, require_login=True)
        srv.pool.set_source.assert_called_once_with("mobile", "cookie")
        assert srv.proxy_store.login_environment_snapshot(["mobile"])["mobile"]["method"] == "phone"

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["cancel", "timeout", "error"])
def test_phone_failure_releases_queue_and_proxy(srv, monkeypatch, outcome):
    async def login(name, phone, control):
        if outcome == "error":
            raise RuntimeError(f"拒绝 {phone}")
        if outcome == "timeout":
            raise LoginTimeout("超时")
        await control.ask("code", "等待短信", 10)

    monkeypatch.setattr(srv, "doubao_phone_flow", login)

    async def scenario():
        await srv.admin_account_add(request(srv), "test")
        task = srv.LOGIN_TASKS["mobile"]
        if outcome == "cancel":
            async with asyncio.timeout(3):
                while not srv.JOBS["mobile"].get("challenge"):
                    await asyncio.sleep(0.005)
            await srv.admin_login_cancel("mobile", "test")
            assert not srv.JOBS
        else:
            await task
            assert srv.JOBS["mobile"]["phase"] == ("failed" if outcome == "error" else "timeout")
            assert "13800000000" not in json.dumps(srv.JOBS)
        assert not srv.ADD_ACCOUNT_SEM.locked() and not srv.LOGIN_CONTROLS and not srv.LOGIN_TASKS
        srv.set_account_proxy.assert_called_once_with("mobile", None)
        srv.import_cookie_account.assert_not_called()
        srv.pool.ensure_account.assert_not_called()

    asyncio.run(scenario())
