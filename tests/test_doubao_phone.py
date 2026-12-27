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


def test_phone_windows_resize_cancel_and_answer_out_of_order(srv, monkeypatch, tmp_path):
    from dola_pool.core import runtime_settings

    queue = srv.PhoneLoginQueue(2)
    monkeypatch.setattr(srv, "PHONE_LOGINS", queue)
    monkeypatch.setattr(srv.config, "DOUBAO_PHONE_CONCURRENCY", 2)
    monkeypatch.setattr(runtime_settings, "_saved", {})
    monkeypatch.setattr(srv, "store", srv.TaskStore(str(tmp_path / "tasks.db")))
    answers = {}
    entered = []

    async def login(name, number, control):
        entered.append(name)
        answers[name] = await control.ask("code", "等待短信", 10)
        return [{"name": "sessionid", "value": "dummy-" + name}]

    monkeypatch.setattr(srv, "doubao_phone_flow", login)

    async def scenario():
        async def add(i):
            return await srv.admin_account_add(
                request(srv, name=f"n{i}", phone=f"1380000000{i}", proxy_id=None), "test")

        async def waiting(*names):
            async with asyncio.timeout(2):
                while not all(srv.JOBS[n].get("challenge") for n in names):
                    await asyncio.sleep(.005)

        async def resize(limit):
            await srv.admin_runtime_settings_save(
                srv.RuntimeSettingsPatch(values={"DOUBAO_PHONE_CONCURRENCY": limit}), "test")
            assert (await srv.admin_jobs(x_admin_key="test"))["phone_concurrency"] == limit

        async with srv.ADD_ACCOUNT_SEM:
            srv.ADD_SEM_HOLDER["what"] = "other"
            ids = [(await add(i))["job_id"] for i in range(6)]
            assert len(set(ids)) == 6
            await waiting("n0", "n1")
            assert queue.slots.active == 2 and queue.slots.waiting == 4
            assert srv.JOBS["n2"]["phase"] == "pending"
            for number in ("+86 138-0000-0000", "13800000002"):
                with pytest.raises(HTTPException) as exc:
                    await srv.admin_account_add(request(srv, name="duplicate", phone=number), "test")
                assert exc.value.status_code == 409 and number not in exc.value.detail
                assert "duplicate" not in srv.JOBS
            with pytest.raises(HTTPException) as exc:
                await srv.admin_login_cancel("n0", "test", job_id=ids[1])
            assert exc.value.status_code == 409
            await srv.admin_login_cancel("n3", "test", job_id=ids[3])
            await srv.admin_login_cancel("n0", "test", job_id=ids[0])
            await waiting("n2")
            assert entered == ["n0", "n1", "n2"]
            await resize(1)
            await srv.admin_login_cancel("n2", "test")
            assert queue.slots.active == 1 and queue.slots.waiting == 2
            await resize(0)
            await waiting("n1", "n4", "n5")
            assert queue.slots.active == 3 and queue.slots.waiting == 0
            challenge = {n: j["challenge"]["id"] for n, j in srv.JOBS.items()}
            with pytest.raises(HTTPException) as exc:
                await srv.admin_login_answer("n1", srv.LoginAnswer(challenge_id=challenge["n5"], code="000005"), "test")
            assert exc.value.status_code == 409
            for i in [5, 1, 4]:
                name = f"n{i}"
                task = srv.LOGIN_TASKS[name]
                await srv.admin_login_answer(name, srv.LoginAnswer(challenge_id=challenge[name], code=f"00000{i}"), "test")
                await task
                assert srv.JOBS[name]["status"] == "success"
            assert answers == {"n1": "000001", "n4": "000004", "n5": "000005"}
            assert all(call.args[1][0]["value"] == "dummy-" + call.args[0]
                       for call in srv.import_cookie_account.await_args_list)
            assert srv.ADD_SEM_HOLDER["what"] == "other"
            # 取消后立即重开同名任务，旧卡片不能取消新窗口。
            assert (await add(0))["job_id"] != ids[0]
            with pytest.raises(HTTPException):
                await srv.admin_login_cancel("n0", "test", job_id=ids[0])
            await srv.admin_login_cancel("n0", "test")
            await add(0)
            await srv.admin_login_cancel("n0", "test")
            assert not queue.slots.active and not queue.slots.waiting and not queue.busy("13800000000")
            assert not srv.LOGIN_CONTROLS and not srv.LOGIN_TASKS

    asyncio.run(scenario())


def test_32_simultaneous_sms_challenges_and_33rd_queued(srv, monkeypatch):
    queue = srv.PhoneLoginQueue(32)
    monkeypatch.setattr(srv, "PHONE_LOGINS", queue)
    answers = {}

    async def login(name, number, control):
        answers[name] = await control.ask("code", "等待短信", 10)
        return [{"name": "sessionid", "value": "test-" + name}]

    monkeypatch.setattr(srv, "doubao_phone_flow", login)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=srv.app),
                                     base_url="http://test", headers={"X-Admin-Key": "test"}) as client:
            names = [f"sample{i}" for i in range(33)]
            starts = await asyncio.gather(*(client.post("/api/admin/accounts", json=request(
                srv, name=name, phone=f"1380000{i:04d}", proxy_id=None).model_dump()) for i, name in enumerate(names)))
            assert all(r.status_code == 202 for r in starts)
            async with asyncio.timeout(3):
                while not all(srv.JOBS[n].get("challenge") for n in names[:32]):
                    await asyncio.sleep(.01)
            jobs = (await client.get("/api/admin/jobs")).json()["jobs"]
            assert len({jobs[n]["challenge"]["id"] for n in names[:32]}) == 32
            assert jobs[names[-1]]["phase"] == "pending" and not answers
            assert queue.slots.active == 32 and queue.slots.waiting == 1
            assert (await client.post("/api/admin/jobs/sample0/login-cancel")).status_code == 200
            async with asyncio.timeout(3):
                while not srv.JOBS[names[-1]].get("challenge"):
                    await asyncio.sleep(.01)
            assert queue.slots.active == 32 and queue.slots.waiting == 0
            tasks = list(srv.LOGIN_TASKS.values())
            replies = await asyncio.gather(*(client.post(f"/api/admin/jobs/{names[i]}/login-answer", json={
                "challenge_id": srv.JOBS[names[i]]["challenge"]["id"], "code": f"{i:06d}"}) for i in range(32, 0, -1)))
            assert all(r.status_code == 200 for r in replies)
            await asyncio.gather(*tasks)
            assert answers == {names[i]: f"{i:06d}" for i in range(1, 33)}
            assert all(j["status"] == "success" for j in srv.JOBS.values())
            assert not queue.slots.active and not srv.LOGIN_TASKS and not srv.LOGIN_CONTROLS

    asyncio.run(scenario())


def test_phone_and_serial_import_cannot_use_same_profile(srv, monkeypatch):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def importing(*args):
            entered.set()
            await release.wait()

        monkeypatch.setattr(srv.LoginService, "execute", importing)
        monkeypatch.setattr(srv.cred_store, "store", Mock())
        srv.validate_proxy_ids.return_value = []
        srv.pool.find_accounts_by_email.return_value = []
        body = srv.ImportTextBody(text="demo@example.invalid----test")
        batch = asyncio.create_task(srv.admin_import_accounts(body, "test"))
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(HTTPException) as exc:
            await srv.admin_account_add(request(srv, name="acc1"), "test")
        assert exc.value.status_code == 409 and not srv.LOGIN_TASKS
        release.set()
        assert (await batch)["created"] == ["acc1"]
        assert "batch_name" not in srv.ADD_SEM_HOLDER
        srv.JOBS["acc1"] = {"status": "running", "method": "phone"}
        assert (await srv.admin_import_accounts(body, "test"))["failed"] == ["acc1"]

    asyncio.run(scenario())


def test_phone_diagnostics_fail_open_and_redact(srv, tmp_path, monkeypatch):
    from dola_pool.identity.login.phone_diagnostics import _summary
    from dola_pool.identity.login.phone_screenshot import read_screenshot

    summary = _summary({"code": "123456", "message": "private-token 13800000000", "data": {
        "description": "操作频繁，稍后再试 secret", "verify_url": "https://example.invalid/private",
        "error_code": 1024, "sms_code": 123456, "status": "secret", "password": "secret"}})
    assert summary == {"format": "json", "hints": ["unknown"], "data.error_code": "1024",
                       "data.has_verify_url": True, "data.hints": ["操作频繁", "稍后再试"]}
    folder = tmp_path / "phone_diagnostics"
    folder.symlink_to(tmp_path, target_is_directory=True)
    job = dict(method="phone", status="failed", screenshot="saved", job_id="a"*32)
    (tmp_path / (job["job_id"] + ".png")).write_bytes(b"\x89PNG\r\n\x1a\nother")
    assert read_screenshot(job) is None
    assert read_screenshot(dict(job, job_id="../other")) is None
    monkeypatch.setattr(srv, "doubao_phone_flow", AsyncMock(side_effect=LoginTimeout("等待登录超时")))

    async def run():
        await srv.admin_account_add(request(srv), "test")
        await srv.LOGIN_TASKS["mobile"]
        assert srv.JOBS["mobile"]["phase"] == "timeout" and srv.JOBS["mobile"]["screenshot"] == "no_page"
        assert not list(tmp_path.glob("*.log"))
    asyncio.run(run())


@pytest.mark.parametrize("message", ["验证码已过期", "验证码错误或已失效", "操作过于频繁", "请完成安全验证"])
def test_expired_or_blocked_code_is_not_retryable(message):
    from dola_pool.identity import doubao_phone

    page = Mock()
    page.locator.return_value.count = AsyncMock(return_value=0)

    def text(pattern):
        locator = Mock()
        locator.first.is_visible = AsyncMock(return_value=bool(pattern.search(message)))
        return locator
    page.get_by_text.side_effect = text
    with pytest.raises(doubao_phone.DoubaoLoginError):
        asyncio.run(doubao_phone._check_errors(page, allow_wrong=True))


def test_no_screenshot_for_unloaded_page():
    from dola_pool.identity.login.phone_screenshot import capture

    page = Mock(url="about:blank")
    assert asyncio.run(capture(page, "a"*32, [])) == "no_document"
    page.screenshot.assert_not_called()
