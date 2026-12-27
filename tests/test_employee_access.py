"""员工访问、真实 SQLite 绑定与登录编排。仅替换外部网站。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import threading
import time

import httpx
import pytest

import config
import server
from dola_pool.generation import doubao_gen
from dola_pool.identity import cred_store, user_store
from dola_pool.identity.login.interaction import LoginTimeout
from dola_pool.network import proxy_store as proxies
from dola_pool.scheduling.browser_pool import BrowserPool
from test_task_deadline import _run

API = "/api/admin"
STAFF = "/employee"
ADDITIONS = "/employee-additions"
PW = "local-test-password"
ALL = dict(view=True, add=True, edit=True, verify=True, delete=True)
NEW = dict(name="豆包一号", method="qr")


def cookies(uid="123456789012", sid="sample"):
    values = [dict(name="sessionid", value=sid, domain=".doubao.com")]
    if uid:
        values.append(dict(name="multi_sids", value=f"{uid}:{sid}", domain=".doubao.com"))
    return values


def proxy(name="国内", *, auto=True):
    record = proxies.create_proxy(name, "http", "127.0.0.1", 9988, site_scope="doubao")
    assert not record["auto_assign"]
    if auto:
        proxies.update_proxy(record["id"], auto_assign=True)
    return record["id"]


@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "test.db"
    monkeypatch.setattr(proxies, "DB_PATH", db)
    monkeypatch.setattr(user_store, "DB_PATH", str(db))
    monkeypatch.setattr(cred_store, "_KEYFILE", tmp_path / "key")
    monkeypatch.setattr(cred_store, "_CREDFILE", tmp_path / "creds")
    monkeypatch.setattr(config, "DOUBAO_PROXY_ACCOUNT_LIMIT", 3)
    monkeypatch.setattr(server, "doubao_qr_use_headless", lambda: True)
    for key in ("JOBS", "ADMIN_SESSIONS", "LOGIN_CONTROLS", "LOGIN_TASKS"):
        monkeypatch.setattr(server, key, {})
    monkeypatch.setattr(server, "ADD_ACCOUNT_SEM", asyncio.Semaphore(1))
    monkeypatch.setattr(server, "ADD_SEM_HOLDER", {"what": ""})
    result = BrowserPool("accounts", str(db))
    tasks = server.TaskStore(str(tmp_path / "tasks.db"))
    tasks.enable_account_generations(result.generation_identity)
    monkeypatch.setattr(server, "store", tasks)
    monkeypatch.setattr(server, "pool", result)
    monkeypatch.setattr(config, 'ADMIN_KEY', 'local-owner-test-password')
    user_store._seed()

    async def qr(*args, **kwargs):
        return cookies()

    monkeypatch.setattr(server, "doubao_login_flow", qr)
    monkeypatch.setattr(doubao_gen, "inspect_employee_login",
                        lambda path, url, phone="": (bool(url), "partial_match" if phone else "not_checked"))
    yield result
    tasks._conn.close()
    result._conn.close()


async def request(key, method, path, body=None, status=200):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
        res = await client.request(method, API + path, headers={"X-Admin-Key": key}, json=body)
    assert res.status_code == status, res.text
    return res.json()


async def login(name):
    password = config.ADMIN_KEY if name == user_store.DEFAULT_ADMIN_USER else PW
    return (await request("", "POST", "/login", dict(username=name, password=password)))["token"]


async def create(owner, name="wang", grants=ALL):
    body = dict(username=name, password=PW, role="employee")
    if grants is not None:
        body["permissions"] = grants
    await request(owner, "POST", "/users", body)
    return await login(name)


async def start(key, data=NEW):
    result = await request(key, "POST", STAFF + "/login", data, 202)
    return STAFF + "/login/" + result["job_id"]


async def complete(key, data=NEW, status="success"):
    path = await start(key, data)
    await asyncio.gather(*list(server.LOGIN_TASKS.values()))
    result = await request(key, "GET", path)
    assert result["status"] == status, result
    return result


def test_owner_only_and_live_permissions(pool):
    async def run():
        owner = await login("admin")
        key = await create(owner, grants=None)
        me = await request(key, "GET", "/me")
        assert me["permissions"] == dict(ALL, add=False, edit=False, delete=False)
        user_store.create_user("operator", PW)
        sub = await login("operator")
        for who in (key, sub):
            await request(who, "POST", "/users", dict(username="li", password=PW, role="employee"), 403)
            await request(who, "PATCH", "/users/wang", dict(permissions=ALL), 403)
            await request(who, "PATCH", "/users/wang", dict(enabled=False), 403)
            await request(who, "DELETE", "/users/wang", status=403)
        assert not (await request(sub, "POST", "/users/delete-batch", {"usernames": ["wang"]}))["deleted"]
        for route in ("/accounts", "/users", "/proxies"):
            await request(key, "GET", route, status=403)
        await request(key, "POST", STAFF + "/login", NEW, 403)
        await request(owner, "PATCH", "/users/wang", dict(permissions=dict(ALL, view=False)))
        await request(key, "GET", STAFF + "/accounts", status=403)
        await request(key, "POST", STAFF + "/login", NEW, 403)
        await request(owner, "PATCH", "/users/wang", dict(permissions=ALL))
        for extra in (dict(method="cookie"), dict(site="dola"), dict(proxy_id="manual")):
            await request(key, "POST", STAFF + "/login", dict(NEW, **extra), 422)
        await request(owner, "PATCH", "/users/wang", dict(enabled=False))
        await request(owner, "PATCH", "/users/wang", dict(enabled=True))
        await request(key, "GET", "/me", status=401)
    _run(run())


def test_only_owner_can_reset_employee_password(pool):
    async def run():
        owner = await login("admin")
        employee = await create(owner)
        user_store.create_user("operator", PW)
        sub = await login("operator")
        change = dict(password="new-local-test-password")

        for actor in (employee, sub):
            await request(actor, "PATCH", "/users/wang", change, 403)
        await request(employee, "GET", "/me")
        assert user_store.verify_login("wang", PW)
        assert not user_store.verify_login("wang", change["password"])

        await request(sub, "PATCH", "/users/operator", change)
        assert user_store.verify_login("operator", change["password"])
        await request(owner, "PATCH", "/users/wang", change)
        await request(employee, "GET", "/me", status=401)
        assert not user_store.verify_login("wang", PW)
        assert user_store.verify_login("wang", change["password"])
    _run(run())


def test_own_accounts_only_rename_and_confirm_delete(pool):
    async def run():
        owner = await login("admin")
        key, other = await create(owner), await create(owner, "li")
        pid = proxy()
        Path("accounts/历史号").mkdir(parents=True)
        await complete(key)
        accounts = STAFF + "/accounts"
        path = accounts + "/豆包一号"
        edit = dict(name="新名字", note="测试备注")
        assert not (await request(other, "GET", accounts))["accounts"]
        rows = (await request(key, "GET", accounts))["accounts"]
        assert len(rows) == 1 and set(rows[0]) == {
            "account_no", "name", "note", "login_ok", "login_checked_at", "created_at"}
        assert rows[0]["account_no"] == 2
        await request(other, "PATCH", path, edit, 404)
        await request(other, "DELETE", path, dict(confirm_name="豆包一号"), 404)
        await request(other, "POST", path + "/verify", status=404)
        await request(other, "POST", STAFF + "/login", dict(NEW, relogin=True), 404)
        await request(key, "PATCH", path, dict(edit, scheduling=False), 422)
        pool._conn.execute("INSERT INTO quota_claims VALUES ('clip',?,1,?)",
                           (NEW["name"], pool._meta(NEW["name"])["created_at"] + 1))
        await request(key, "PATCH", path, edit)
        assert pool._conn.execute("SELECT account FROM quota_claims").fetchone()[0] == edit["name"]
        new_path = accounts + "/新名字"
        assert proxies.get_account_proxy("新名字")["id"] == pid
        await request(owner, "PATCH", "/users/wang", dict(username="renamed"))
        await request(key, "GET", accounts, status=401)
        key = await login("renamed")
        assert (await request(key, "GET", accounts))["accounts"][0]["note"] == edit["note"]
        await create(owner)
        assert not (await request(await login("wang"), "GET", accounts))["accounts"]
        await request(owner, "PATCH", "/users/renamed", dict(permissions=dict(ALL, edit=False, delete=False)))
        await request(key, "PATCH", new_path, edit, 403)
        await request(key, "DELETE", new_path, dict(confirm_name="新名字"), 403)
        await request(owner, "PATCH", "/users/renamed", dict(permissions=ALL))
        await request(key, "DELETE", new_path, dict(confirm_name="错误"), 422)
        assert proxies.list_proxies()[0]["account_count"] == 1
        await request(key, "DELETE", new_path, dict(confirm_name="新名字"))
        assert proxies.list_proxies()[0]["remaining_slots"] == 3
        assert pool.accounts == ["历史号"]
    _run(run())


def test_numbers_and_audit_survive_rename_delete_and_name_reuse(pool, monkeypatch):
    async def run():
        proxy()
        owner = await login("admin")
        user_store.create_user("operator", PW)
        admin = await login("operator")
        employee = await create(owner)
        await request("", "GET", ADDITIONS, status=401)
        await request(employee, "GET", ADDITIONS, status=403)
        await request(admin, "GET", ADDITIONS + "?limit=0", status=422)

        async def imported(name, payload, *, require_login):
            assert not require_login
            Path("accounts", name).mkdir(parents=True)
            return {"verified": False}

        monkeypatch.setattr(server, "import_cookie_account", imported)
        await request(admin, "POST", "/accounts", dict(
            name="管理员号", site="doubao", login_method="cookie", cookies=json.dumps(cookies()),
            cookie_skip_verify=True), 202)
        await asyncio.gather(*list(server.LOGIN_TASKS.values()))
        assert server.JOBS["管理员号"]["status"] == "success"
        assert pool._conn.execute("SELECT account_no FROM account_numbers").fetchone()[0] == 1
        for _ in range(3):
            pool.ensure_account("管理员号")
        before = time.time()
        await complete(employee)
        rows = (await request(admin, "GET", "/accounts"))["accounts"]
        assert {a["name"]: a["account_no"] for a in rows} == {"管理员号": 1, NEW["name"]: 2}
        assert all(a["generation_stats"]["success_rate"] is None for a in rows)
        await request(employee, "GET", "/accounts/" + NEW["name"] + "/generations", status=403)
        row, = (await request(admin, "GET", ADDITIONS))["additions"]
        assert before <= row["created_at"] <= time.time()
        assert row == dict(account_no=2, employee_name="wang", current_employee="wang", backfilled=0,
                           original_name=NEW["name"], current_name=NEW["name"], created_at=row["created_at"])
        await request(employee, "PATCH", STAFF + "/accounts/" + NEW["name"], dict(name="现名", note="内部备注"))
        await request(owner, "PATCH", "/users/wang", dict(username="新员工名"))
        for term in ("wang", "新员工名", "现名", NEW["name"], "%232"):
            logged, = (await request(owner, "GET", ADDITIONS + "?search=" + term))["additions"]
            assert logged == dict(row, current_employee="新员工名", current_name="现名")
        await request(admin, "DELETE", "/accounts/现名")
        await request(owner, "DELETE", "/users/新员工名")
        employee = await create(owner)
        await complete(employee)
        own, = (await request(employee, "GET", STAFF + "/accounts"))["accounts"]
        assert own["account_no"] == 3
        page = await request(admin, "GET", ADDITIONS + "?limit=1")
        assert page["has_more"] and page["additions"][0]["account_no"] == 3
        page = await request(admin, "GET", ADDITIONS + "?limit=1&offset=1")
        assert page == {"has_more": False, "additions": [dict(row, current_employee=None, current_name=None)]}
        assert not (await request(admin, "GET", ADDITIONS + "?search=管理员号"))["additions"]
    _run(run())


def test_failed_publication_rolls_back_number_and_audit(pool, monkeypatch):
    async def run():
        proxy()
        owner = await login("admin")
        key = await create(owner)
        with monkeypatch.context() as patch:
            def fail_publish(*args):
                raise OSError("move failed")
            patch.setattr(Path, "rename", fail_publish)
            await complete(key, status="failed")
        assert not pool.accounts and not pool._meta(NEW["name"])
        assert not (await request(owner, "GET", ADDITIONS))["additions"]
        await complete(key)
        row, = (await request(owner, "GET", ADDITIONS))["additions"]
        assert row["account_no"] == 1
    _run(run())


def test_backfill_only_existing_profiles_in_creation_order_and_restart(pool):
    user = user_store.create_user("wang", PW, role="employee", permissions=ALL)
    uid = user["employee_id"]
    for name in ("a", "b", "c"):
        Path("accounts", name).mkdir(parents=True)
    pool._conn.executemany("INSERT INTO accounts_meta(name, created_at, employee_id) VALUES(?,?,?)",
                           [("残留", 1, None), ("a", 500, uid), ("c", 200, None), ("b", 200, uid)])
    # 模拟尚无序号和日志表的旧库。
    pool._conn.executescript("""
        DROP TRIGGER rename_account_number;
        DROP TRIGGER delete_account_number;
        DROP TABLE account_numbers;
        DROP TABLE employee_account_additions;
    """)
    for i in range(2):
        restarted = BrowserPool("accounts", str(proxies.DB_PATH))
        try:
            if not i:
                user_store.update_user("wang", new_username="li")
            assert {x["name"]: x["account_no"] for x in restarted.list_accounts()} == {"c": 1, "b": 2, "a": 3}
            events = restarted.list_employee_additions(search="", limit=10, offset=0)
            assert [(e["employee_name"], e["current_employee"], e["original_name"], e["created_at"],
                     e["account_no"], e["backfilled"]) for e in events] == [
                ("wang", "li", "a", 500, 3, 1), ("wang", "li", "b", 200, 2, 1)]
        finally:
            restarted._conn.close()


def test_concurrent_import_employee_publish_and_duplicate_discovery(pool):
    uid = user_store.create_user("wang", PW, role="employee", permissions=ALL)["employee_id"]
    proxy()
    node, token = proxies.reserve_employee_proxy("employee", uid)
    barrier = threading.Barrier(6)
    Path("accounts").mkdir()
    workers = [BrowserPool("accounts", str(proxies.DB_PATH)) for _ in range(5)]

    def add(i):
        barrier.wait(5)
        if not i:
            conn = proxies._connect()
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    proxies.finalize_employee_binding(conn, "employee", node, token, uid, time.time())
                    Path("accounts/employee").mkdir()
            finally:
                conn.close()
        else:
            name = f"admin{i % 3}"
            Path("accounts", name).mkdir(exist_ok=True)
            workers[i - 1].ensure_account(name)
            assert name in workers[i - 1].accounts

    try:
        with ThreadPoolExecutor(6) as executor:
            list(executor.map(add, range(6)))
        numbers = {r["name"]: r["account_no"] for r in pool.list_accounts()}
        assert sorted(numbers.values()) == [1, 2, 3, 4]
        event, = pool.list_employee_additions(search="", limit=10, offset=0)
        assert event["account_no"] == numbers["employee"]
        latest = max(numbers, key=numbers.get)
        pool.delete_account(latest)
        Path("accounts", latest).mkdir()
        pool.ensure_account(latest)
        assert pool._conn.execute("SELECT account_no FROM account_numbers WHERE name=?", (latest,)).fetchone()[0] == 5
    finally:
        for worker in workers:
            worker._conn.close()


def test_relogin_only_original_identity_and_preserve_meta(pool, monkeypatch):
    async def run():
        pid = proxy()
        monkeypatch.setattr(config, "DOUBAO_PROXY_ACCOUNT_LIMIT", 1)
        owner = await login("admin")
        key = await create(owner)
        await complete(key)
        name = NEW["name"]
        pool.set_note(name, "keep")
        pool._conn.execute("UPDATE accounts_meta SET scheduling=0")
        pool._conn.execute("INSERT INTO usage (account,day,used) VALUES (?,?,?)", (name, "2026-10-01", 2))
        pool._conn.commit()
        state = Path("accounts") / name / "cookie_state.json"
        old = state.read_bytes()
        verify = STAFF + "/accounts/" + name + "/verify"
        await request(owner, "PATCH", "/users/wang", dict(permissions=dict(ALL, verify=False)))
        await request(key, "POST", verify, status=403)
        again = dict(NEW, relogin=True)
        await request(key, "POST", STAFF + "/login", again, 403)
        await request(owner, "PATCH", "/users/wang", dict(permissions=dict(ALL, add=False)))
        monkeypatch.setattr(doubao_gen, "inspect_employee_login", lambda *args: (None, "not_checked"))
        assert (await request(key, "POST", verify))["verified"] is None
        assert pool._meta(name)["login_ok"] == 1
        monkeypatch.setattr(doubao_gen, "inspect_employee_login", lambda *args: (False, "not_checked"))
        assert not (await request(key, "POST", verify))["verified"]
        assert pool._meta(name)["login_ok"] == 0
        assert proxies.list_proxies()[0]["remaining_slots"] == 0
        proxies.update_proxy(pid, auto_assign=False)
        monkeypatch.setattr(doubao_gen, "inspect_employee_login", lambda *args: (True, "partial_match"))
        for identity in ("987654321000", None, "123456789012"):
            async def qr(name, progress, *, relogin):
                assert relogin
                return cookies(identity, "new-session")
            monkeypatch.setattr(server, "doubao_login_flow", qr)
            if identity == "123456789012":
                await complete(key, again)
                assert state.read_bytes() != old
            else:
                result = await complete(key, again, "failed")
                assert "原豆包账号" in result["error"]
                assert state.read_bytes() == old
                assert pool._meta(name)["login_ok"] == 0
            assert proxies.get_account_proxy(name)["id"] == pid
        row = pool._meta(name)
        assert (row["login_ok"], row["scheduling"], row["note"]) == (1, 0, "keep")
        event, = (await request(owner, "GET", ADDITIONS))["additions"]
        assert event["account_no"] == 1 and event["created_at"] == row["created_at"]
        assert pool._conn.execute("SELECT used FROM usage WHERE account=?", (name,)).fetchone()[0] == 2
        await request(key, "POST", STAFF + "/login", again, 409)
        pool.set_login_status(name, False)
        proxies.update_proxy(pid, enabled=False)
        await request(key, "POST", verify, status=409)
        await request(key, "POST", STAFF + "/login", again, 409)
    _run(run())


def test_phone_duplicate_tracks_existing_number_with_owner_isolation(pool, monkeypatch, tmp_path):
    async def run():
        proxy()
        owner = await login("admin")
        key, other = await create(owner), await create(owner, "li")
        await complete(key)
        original = Path("accounts", NEW["name"], "cookie_state.json")
        contents = original.read_bytes()
        number = pool.generation_identity(NEW["name"])["account_no"]

        async def phone(name, number, control):
            control.phone_trace.screenshot = "closed"
            return cookies(sid="different-session")

        monkeypatch.setattr(server, "doubao_phone_flow", phone)
        for actor, own in [(key, True), (other, False)]:
            body = dict(name="新登录", method="phone", phone="13800000000", terms_accepted=True)
            path = await start(actor, body)
            await asyncio.gather(*list(server.LOGIN_TASKS.values()))
            job = await request(actor, "GET", path)
            assert job["status"] == "failed" and job["phase"] == "duplicate"
            assert "未新增" in job["error"] and "screenshot" not in job
            assert ("#" + str(number) in job["error"]) == own
            assert "duplicate_account_nos" not in job and NEW["name"] not in str(job)
            await request(actor, "GET", path + "/screenshot", status=404)
            await request(actor, "GET", "/jobs", status=403)
            admin_job = (await request(owner, "GET", "/jobs"))["jobs"][body["name"]]
            assert admin_job["duplicate_account_nos"] == [number]
            assert "screenshot" not in admin_job and "verified" not in admin_job
            await request(owner, "DELETE", "/jobs/" + body["name"], status=409)
            await request(owner, "POST", "/jobs/" + body["name"] + "/retry", status=409)
            assert not proxies.get_account_proxy(body["name"]) and pool._meta(body["name"]) is None
            assert not Path("accounts", body["name"]).exists() and original.read_bytes() == contents
            assert len((await request(owner, "GET", ADDITIONS))["additions"]) == 1
            log = next((tmp_path / "phone_diagnostics").glob("*.log")).read_text()
            last = json.loads(log.splitlines()[-1])
            assert last["outcome"] == "duplicate" and last["duplicate_account_nos"] == [number]
            assert last["duplicate_basis"] == "session_uid" and last["phone_check"] == "partial_match"
            assert all(x not in log for x in (NEW["name"], body["phone"], "different-session", "123456789012"))

        await request(key, "PATCH", STAFF + "/accounts/" + NEW["name"], dict(name="改名后", note=""))
        assert pool.generation_identity("改名后")["account_no"] == number
        assert "#" not in (await request(other, "GET", path))["error"]
        assert server.JOBS[body["name"]]["duplicate_account_nos"] == [number]

        duplicate_qr = await complete(other, dict(NEW, name="扫码重复"), "failed")
        assert duplicate_qr["phase"] == "duplicate" and "#" not in duplicate_qr["error"]
        qr_log = next((tmp_path / "qr_diagnostics").glob("*.log")).read_text()
        assert json.loads(qr_log.splitlines()[-1])["phase"] == "duplicate"

    _run(run())


@pytest.mark.parametrize("case", [
    "missing", "stale", "secondary_only", "legacy_match", "conflict", "relogin_secondary",
])
def test_employee_identity_uncertain_never_publishes_or_claims_duplicate(pool, monkeypatch, case):
    async def run():
        proxy()
        key = await create(await login("admin"))
        await complete(key)
        name = NEW["name"]
        state = Path("accounts", name, "cookie_state.json")
        secondary = dict(name="flow_cur_user_sec_id", value="a" * 48, domain=".doubao.com")
        old = cookies(None if case == "legacy_match" else "123456789012") + [secondary]
        state.write_text(json.dumps({"cookies_list": old}))
        before = state.read_bytes()
        relogin = case == "relogin_secondary"
        if relogin:
            pool.set_login_status(name, False)

        async def qr(*args, **kwargs):
            if case == "missing":
                return cookies(None)
            if case == "stale":
                return cookies(None, "new") + cookies()[1:] + [secondary]
            uid = "987654321012" if case in ("conflict", "legacy_match") else None
            return cookies(uid, "new") + [secondary]

        monkeypatch.setattr(server, "doubao_login_flow", qr)
        job = await complete(key, dict(NEW, name=name if relogin else "new", relogin=relogin), "failed")
        assert job["phase"] == "failed" and "已入池" not in job["error"]
        assert "身份" in job["error"] or "原豆包账号" in job["error"]
        assert state.read_bytes() == before and pool.accounts == [name]
        assert not proxies.get_account_proxy("new") and not list(pool.accounts_dir.glob(".employee-*"))

    _run(run())


@pytest.mark.parametrize("mobile,result", [
    ("+86 138******12", "partial_match"), ("138****0012", "partial_match"),
    ("13800000012", "full_match"), ("138******21", "mismatch"),
    ("139******12", "mismatch"), ("138****1012", "mismatch"),
    ("", "unavailable"), (None, "unavailable"), ("***12", "unavailable"),
])
def test_employee_phone_compares_only_visible_digits(mobile, result):
    assert doubao_gen._compare_mobile(mobile, "13800000012") == result


@pytest.mark.parametrize("case,expected", [
    ("ok", (True, "partial_match")), ("wrong", (True, "mismatch")),
    ("timeout", (True, "unavailable")), ("malformed", (True, "unavailable")),
    ("expired", (False, "not_checked")), ("qr", (True, "not_checked")),
])
def test_phone_profile_uses_verified_session_without_submitting_mobile(monkeypatch, case, expected):
    from unittest.mock import Mock

    dp, session, ctx = Mock(BASE="https://example.invalid"), Mock(), {}
    mobile = "138******12" if case == "ok" else "138******21"
    data = {"code": 0, "data": {"base_account_info": {"mobile": mobile}}}
    if case == "timeout":
        dp.dola_api_post_response.side_effect = TimeoutError()
    elif case == "malformed":
        data.pop("data")
    elif case == "expired":
        data["code"] = next(iter(doubao_gen.LOGIN_EXPIRED_CODES))
    dp.request_json.return_value = data
    monkeypatch.setattr(doubao_gen, "_site", lambda: dp)
    monkeypatch.setattr(doubao_gen, "_session", lambda *args: (session, ctx, {}))
    monkeypatch.setattr(doubao_gen, "_check_login", lambda *args: (True, "logged_in"))
    phone = "" if case == "qr" else "13800000012"
    assert doubao_gen.inspect_employee_login("stage", "local", phone) == expected
    session.close.assert_called_once()
    if case == "qr":
        dp.dola_api_post_response.assert_not_called()
    else:
        dp.dola_api_post_response.assert_called_once_with(
            session, ctx, "/alice/user/get_account_info", {}, label="employee_account_info",
            referer="https://example.invalid/chat/", timeout=5)


@pytest.mark.parametrize("case", ["unavailable", "mismatch", "changed"])
def test_unconfirmed_phone_never_claims_duplicate_or_replaces_original(pool, monkeypatch, case):
    async def phone(*args, **kwargs):
        return cookies(sid="new")

    def inspect(state, proxy, expected):
        if case == "changed":
            state.write_text(json.dumps({"cookies_list": cookies("987654321012")}))
            return True, "partial_match"
        return True, case

    async def run():
        proxy()
        key = await create(await login("admin"))
        await complete(key)
        name = NEW["name"]
        state = pool.accounts_dir / name / "cookie_state.json"
        before = state.read_bytes()
        pool.set_login_status(name, False)
        monkeypatch.setattr(server, "doubao_phone_flow", phone)
        monkeypatch.setattr(doubao_gen, "inspect_employee_login", inspect)
        for relogin in (False, True):
            job = await complete(key, dict(name=name if relogin else "other", method="phone",
                                           phone="13800000012", terms_accepted=True, relogin=relogin), "failed")
            assert job["phase"] == "failed" and "已入池" not in job["error"]
            assert "身份已变化" in job["error"] if case == "changed" else "绑定号码" in job["error"]
            assert state.read_bytes() == before and pool._meta(name)["login_ok"] == 0
            assert pool.accounts == [name] and not proxies.get_account_proxy("other")

    _run(run())


@pytest.mark.parametrize("swapped", [False, True])
def test_concurrent_phone_mfa_out_of_order_and_wrong_binding(pool, monkeypatch, tmp_path, swapped):
    monkeypatch.setattr(config, "DOUBAO_PROXY_ACCOUNT_LIMIT", 5)
    monkeypatch.setattr(server, "PHONE_LOGINS", server.PhoneLoginQueue(3))
    names = ["window0", "window1", "window2"]
    phones = ["13800000010", "13900000021", "13600000032"]
    uids = ["123456789012", "123456789013", "123456789014"]
    allow = [asyncio.Event() for _ in names]

    async def phone(name, number, control):
        i = names.index(name)
        assert phones[i] == number
        assert await control.ask("code", "等待短信", 5) == "10000" + str(i)
        control.update(phase="waiting_user", phone_mfa="scan", qr_image="qr-" + name)
        await allow[i].wait()
        account = 2 - i if swapped else i
        return cookies(uids[account], "private-" + str(account))

    def inspect(state, proxy, expected):
        session = json.loads(state.read_text())["cookies"]["sessionid"]["value"]
        bound = phones[int(session[-1])]
        return True, doubao_gen._compare_mobile(bound[:3] + "******" + bound[-2:], expected)

    async def run():
        proxy()
        owner = await login("admin")
        key = await create(owner)
        await complete(key)
        async def second(*args, **kwargs):
            return cookies(uids[1], "other")
        monkeypatch.setattr(server, "doubao_login_flow", second)
        await complete(key, dict(NEW, name="second"))
        originals = {p: p.read_bytes() for p in pool.accounts_dir.glob("*/cookie_state.json")}
        monkeypatch.setattr(server, "doubao_phone_flow", phone)
        monkeypatch.setattr(doubao_gen, "inspect_employee_login", inspect)
        paths = [await start(key, dict(name=name, method="phone", phone=number, terms_accepted=True))
                 for name, number in zip(names, phones)]
        tasks = [server.LOGIN_TASKS[name] for name in names]
        async with asyncio.timeout(5):
            while not all(server.JOBS[n].get("challenge") for n in names):
                await asyncio.sleep(.005)
            for i in [2, 0, 1]:
                job = await request(key, "GET", paths[i])
                answer = dict(action="answer", challenge_id=job["challenge"]["id"], code="10000" + str(i))
                if i == 2:
                    await request(key, "POST", paths[0], answer, 409)
                await request(key, "POST", paths[i], answer)
            while not all(server.JOBS[n].get("qr_image") for n in names):
                await asyncio.sleep(.005)
            for i in [1, 2, 0]:
                job = await request(key, "GET", paths[i])
                assert job["qr_image"] == "qr-" + names[i] and job["phone_tail"] == phones[i][-4:]
                allow[i].set()
                await tasks[i]
        log = next((tmp_path / "phone_diagnostics").glob("*.log")).read_text()
        ends = {e["attempt"]: e for e in map(json.loads, log.splitlines()) if e["event"] == "finish"}
        for i, name in enumerate(names):
            job = server.JOBS[name]
            end = ends[paths[i].split("/")[-1]]
            assert end["tail"] == phones[i][-4:] and end["outcome"] == job["phase"]
            if swapped and i != 1:
                assert job["phase"] == "failed" and "号码不符" in job["error"]
                assert end["phone_check"] == "mismatch" and "duplicate_account_nos" not in job
            elif i == 2:
                assert job["phase"] == "success" and end["phone_check"] == "partial_match"
            else:
                assert job["phase"] == "duplicate" and end["duplicate_account_nos"] == [i + 1]
                assert end["duplicate_basis"] == "session_uid" and end["phone_check"] == "partial_match"
        assert all(p.read_bytes() == original for p, original in originals.items())
        assert len(pool.accounts) == (2 if swapped else 3)
        assert proxies.list_proxies()[0]["reserved_count"] == 0
        assert all(value not in log for value in [*phones, *uids, "private-", "qr-window"])

    _run(run())


def test_two_phone_jobs_for_one_uid_publish_once(pool, monkeypatch):
    barrier = threading.Barrier(2, timeout=5)

    def inspect(*args):
        barrier.wait()
        return True, "partial_match"

    async def phone(name, number, control):
        return cookies(sid=name)

    async def run():
        proxy()
        key = await create(await login("admin"))
        monkeypatch.setattr(server, "PHONE_LOGINS", server.PhoneLoginQueue(2))
        monkeypatch.setattr(server, "doubao_phone_flow", phone)
        monkeypatch.setattr(doubao_gen, "inspect_employee_login", inspect)
        for i in range(2):
            await start(key, dict(name=f"n{i}", method="phone", phone=f"13800000{i}12", terms_accepted=True))
        await asyncio.gather(*list(server.LOGIN_TASKS.values()))
        jobs = {job["phase"]: job for job in server.JOBS.values()}
        assert set(jobs) == {"success", "duplicate"}
        assert len(pool.accounts) == 1 and jobs["duplicate"]["duplicate_account_nos"] == [1]
        assert proxies.list_proxies()[0]["reserved_count"] == 0

    _run(run())


def test_phone_challenge_private_and_last_slot_reserved_before_login(pool, monkeypatch):
    async def run():
        proxy()
        monkeypatch.setattr(config, "DOUBAO_PROXY_ACCOUNT_LIMIT", 1)
        owner = await login("admin")
        key, other = await create(owner), await create(owner, "li")
        waiting = asyncio.Event()
        calls = []

        async def phone(name, number, control):
            calls.append(name)
            waiting.set()
            assert await control.ask("code", "测试", 5) == "123456"
            return cookies()

        monkeypatch.setattr(server, "doubao_phone_flow", phone)
        data = dict(NEW, method="phone", phone="13800000000", terms_accepted=True)
        path = await start(key, data)
        await asyncio.wait_for(waiting.wait(), 2)
        row = proxies.list_proxies()[0]
        assert (row["account_count"], row["reserved_count"], row["remaining_slots"]) == (0, 1, 0)
        assert not (await request(other, "GET", STAFF + "/accounts"))["jobs"]
        await request(other, "GET", path, status=404)
        result = await request(key, "GET", path)
        assert not ({"phone", "proxy_id", "employee_id"} & result.keys())
        answer = dict(action="answer", challenge_id=result["challenge"]["id"], code="123456")
        await request(other, "POST", path, answer, 404)
        for body in (data, NEW):
            refused = await request(other, "POST", STAFF + "/login", dict(body, name="second"), 409)
            assert "暂无可用代理节点" in refused["detail"]
        assert calls == [NEW["name"]]
        await request(key, "POST", path, answer)
        await asyncio.gather(*list(server.LOGIN_TASKS.values()))
        assert (await request(key, "GET", path))["status"] == "success"
        entry, = (await request(owner, "GET", ADDITIONS))["additions"]
        assert entry["employee_name"] == "wang" and entry["original_name"] == NEW["name"]
        assert "13800000000" not in entry.values() and "123456" not in entry.values()
        row = proxies.list_proxies()[0]
        assert (row["account_count"], row["reserved_count"], row["remaining_slots"]) == (1, 0, 0)
    _run(run())


def test_qr_cancel_timeout_and_permission_revoked_while_waiting(pool, monkeypatch):
    async def run():
        proxy()
        owner = await login("admin")
        key, other = await create(owner), await create(owner, "li")
        shown = asyncio.Event()
        finish = asyncio.Event()

        async def qr(name, progress, on_qr):
            on_qr("test-image")
            shown.set()
            await finish.wait()
            return cookies()

        monkeypatch.setattr(server, "doubao_login_flow", qr)
        path = await start(key)
        await asyncio.wait_for(shown.wait(), 2)
        await request(other, "GET", path, status=404)
        assert (await request(key, "GET", path))["qr_image"] == "test-image"
        queued = await start(other, dict(NEW, name="queued"))
        assert NEW["name"] not in str(await request(other, "GET", queued))
        await request(other, "POST", queued, dict(action="cancel"))
        assert proxies.list_proxies()[0]["reserved_count"] == 1
        await request(key, "POST", path, dict(action="cancel"))
        assert proxies.list_proxies()[0]["remaining_slots"] == 3
        shown.clear()
        path = await start(key)
        await asyncio.wait_for(shown.wait(), 2)
        await request(owner, "PATCH", "/users/wang", dict(permissions=dict(ALL, add=False)))
        await request(key, "GET", path, status=404)
        assert not server.LOGIN_TASKS
        finish.set()
        await asyncio.gather(*list(server.LOGIN_TASKS.values()), return_exceptions=True)
        assert not pool.accounts
        assert proxies.list_proxies()[0]["remaining_slots"] == 3

        async def timeout(*args):
            raise LoginTimeout("超时")

        monkeypatch.setattr(server, "doubao_login_flow", timeout)
        assert (await complete(other, status="failed"))["phase"] == "timeout"
        assert not (await request(owner, "GET", ADDITIONS))["additions"]
        assert proxies.list_proxies()[0]["remaining_slots"] == 3
    _run(run())


def test_shared_record_limit_and_restart_recovery(pool, monkeypatch):
    one, two = proxy("A", auto=False), proxy("B")
    proxies.update_proxy(two, enabled=False)
    foreign = proxies.create_proxy("海外", "http", "127.0.0.1", 9988)["id"]
    with pytest.raises(ValueError):
        proxies.update_proxy(foreign, auto_assign=True)
    with pytest.raises(ValueError, match="暂无可用"):
        proxies.reserve_employee_proxy("first", "test-owner")
    proxies.update_proxy(one, auto_assign=True)
    proxies.set_account_proxy("old", one)
    proxies.update_proxy(two, enabled=True)
    assert proxies.reserve_employee_proxy("partial", "test-owner")[0] == two
    proxies.set_account_proxy("other", two)
    proxies.recover_reservations(Path("accounts"))
    assert not proxies.get_account_proxy("partial")
    assert proxies.get_account_proxy("other")["id"] == two
    for i in range(2):
        proxies.set_account_proxy(f"A{i}", one)
        proxies.set_account_proxy(f"B{i}", two)
    with pytest.raises(ValueError, match="暂无可用"):
        proxies.reserve_employee_proxy("full", "test-owner")
    monkeypatch.setattr(config, "DOUBAO_PROXY_ACCOUNT_LIMIT", 1)
    proxies.set_account_proxy("old", one)
    with pytest.raises(ValueError, match="已满"):
        proxies.set_account_proxy("old", two)
    assert proxies.get_account_proxy("old")["id"] == one
    for i in range(4):
        proxies.set_account_proxy(f"dola{i}", foreign)
    assert all(p["remaining_slots"] == 0 for p in proxies.list_proxies() if p["site_scope"] == "doubao")


def test_simultaneous_reservations_and_manual_cap(pool):
    node = proxy()
    for name in ("existing", "offline"):
        proxies.set_account_proxy(name, node)
    barrier = threading.Barrier(2)

    def reserve(name):
        barrier.wait(3)
        try:
            _, token = proxies.reserve_employee_proxy(name, "test-owner")
            return name, token
        except ValueError as exc:
            assert "暂无可用代理" in str(exc)

    with ThreadPoolExecutor(2) as executor:
        winners = [r for r in executor.map(reserve, ["a", "b"]) if r]
    assert len(winners) == 1
    with pytest.raises(ValueError, match="已满"):
        proxies.set_account_proxy("manual", node)
    name, token = winners[0]
    proxies.release_reservation(name, token)
    proxies.reserve_employee_proxy(name, "test-owner")
    proxies.release_reservation(name, token)
    assert proxies.list_proxies()[0]["reserved_count"] == 1
    proxies.set_account_proxy("existing", None)
    proxies.set_account_proxy("manual", node)
    assert proxies.list_proxies()[0]["remaining_slots"] == 0


def test_revoke_during_final_verification_prevents_publish(pool, monkeypatch):
    async def run():
        proxy()
        owner = await login("admin")
        key = await create(owner)
        entered, resume = threading.Event(), threading.Event()

        def probe(*args):
            entered.set()
            return resume.wait(5), "not_checked"

        monkeypatch.setattr(doubao_gen, "inspect_employee_login", probe)
        path = await start(key)
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            await request(owner, "PATCH", "/users/wang", dict(permissions=dict(ALL, add=False)))
            await request(key, "GET", path, status=403)
            await request(owner, "PATCH", "/users/wang", dict(permissions=ALL))
        finally:
            resume.set()
        await asyncio.gather(*list(server.LOGIN_TASKS.values()))
        await request(key, "GET", path, status=403)
        assert not pool.accounts and not pool._meta(NEW["name"])
        assert proxies.list_proxies()[0]["remaining_slots"] == 3
    _run(run())


def test_old_bindings_migrate_and_runtime_limit_survives_restart(pool, monkeypatch):
    from dola_pool.core import runtime_settings

    node = proxy(auto=False)
    proxies.set_account_proxy("existing", node)
    db = proxies._connect()
    try:
        db.execute("ALTER TABLE proxies DROP COLUMN auto_assign")
        db.execute("ALTER TABLE account_proxy DROP COLUMN reservation")
        db.execute("ALTER TABLE account_proxy DROP COLUMN reservation_owner")
        db.commit()
    finally:
        db.close()
    proxies._ready_paths.discard(str(proxies.DB_PATH))
    record = proxies.list_proxies()[0]
    assert not record["auto_assign"] and record["account_count"] == 1
    key = "DOUBAO_PROXY_ACCOUNT_LIMIT"
    monkeypatch.setattr(runtime_settings, "_saved", {})
    with pytest.raises(ValueError):
        runtime_settings.update({key: 0})
    raw, staged = runtime_settings.update({key: 1})
    runtime_settings.commit(raw, staged)
    config.DOUBAO_PROXY_ACCOUNT_LIMIT = 3
    assert runtime_settings.apply_saved(raw) == []
    assert proxies.list_proxies()[0]["remaining_slots"] == 0
    assert proxies.get_account_proxy("existing")["id"] == node


def test_admin_bulk_binding_includes_employee_occupancy(pool):
    async def run():
        owner = await login("admin")
        key = await create(owner)
        node = proxy()
        await complete(key)
        root = Path("accounts")
        for i in range(3):
            name = f"old{i}"
            (root / name).mkdir()
            (root / name / "cookie_state.json").write_bytes((root / NEW["name"] / "cookie_state.json").read_bytes())
        result = await request(owner, "POST", "/accounts/batch-proxy",
                               dict(names=["old0", "old1", "old2"], proxy_id=node))
        assert len(result["updated"]) == 2
        assert "已满" in result["failed"][0]["error"]
        assert proxies.list_proxies()[0]["account_count"] == 3
        assert proxies.get_account_proxy(NEW["name"])["id"] == node
    _run(run())


def test_relogin_phone_rejects_invalid_session_and_release_on_delete_only(pool, monkeypatch):
    async def run():
        key = await create(await login("admin"))
        pid = proxy()
        await complete(key)
        name = NEW["name"]
        pool.set_login_status(name, False)
        state = pool.accounts_dir / name / "cookie_state.json"
        old = state.read_bytes()

        async def phone(account, number, control, *, relogin):
            assert relogin and account == name
            assert control.replace_phone_proxy is None
            return cookies(sid="changed-session")

        monkeypatch.setattr(server, "doubao_phone_flow", phone)
        data = dict(NEW, method="phone", phone="13800000000", terms_accepted=True, relogin=True)
        for result in (False, None):
            monkeypatch.setattr(doubao_gen, "inspect_employee_login", lambda *args: (result, "not_checked"))
            await complete(key, data, "failed")
            assert state.read_bytes() == old
            assert proxies.get_account_proxy(name)["id"] == pid
        monkeypatch.setattr(doubao_gen, "inspect_employee_login", lambda *args: (True, "partial_match"))
        await complete(key, data)
        assert state.read_bytes() != old
        async with pool._use_account(name, "generating"):
            await request(key, "DELETE", STAFF + "/accounts/" + name, dict(confirm_name=name), 409)
        assert proxies.list_proxies()[0]["account_count"] == 1
    _run(run())


def test_verification_distinguishes_network_failure_from_expiration(monkeypatch):
    monkeypatch.setattr(doubao_gen, "_site", lambda: object())

    def network_error(*args):
        raise TimeoutError()

    def expired(*args):
        raise doubao_gen.PureLoginExpired("expired")

    monkeypatch.setattr(doubao_gen, "_session", network_error)
    assert doubao_gen.probe_employee_login("sample", "http://localhost:9988") is None
    monkeypatch.setattr(doubao_gen, "_session", expired)
    assert doubao_gen.probe_employee_login("sample", "http://localhost:9988") is False
    assert doubao_gen.probe_employee_login("sample", "") is None


def test_restart_after_publish_before_commit_restores_owner_and_one_binding(pool, monkeypatch):
    async def run():
        owner = await login("admin")
        key, other = await create(owner), await create(owner, "li")
        uid = user_store.get_user("wang")["employee_id"]
        node = proxy()
        # 在目录移动后立刻退出，故意跳过事务提交和所有 finally。
        crash = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from dola_pool.network import proxy_store
from dola_pool.identity import cookie_login
from dola_pool.identity.employee_login import EmployeeLogin

proxy_store.DB_PATH = Path(sys.argv[2])
operation = EmployeeLogin(None, "example", sys.argv[3], lambda: None, False)
stage = Path("accounts/.staging")
stage.mkdir(parents=True)
cookie_login._write_cookie_state(stage, [
    dict(name="sessionid", value="fake", domain=".doubao.com")
], {})
rename = Path.rename
def move_and_exit(src, dst):
    rename(src, dst)
    os._exit(17)
Path.rename = move_and_exit
operation.publish(stage, Path("accounts/example"))
"""
        root = Path(__file__).resolve().parents[1]
        child = subprocess.run([sys.executable, "-c", crash, str(root), str(proxies.DB_PATH), uid],
                               timeout=20)
        assert child.returncode == 17
        assert proxies.list_proxies()[0]["reserved_count"] == 1
        restarted = BrowserPool("accounts", str(proxies.DB_PATH))
        try:
            monkeypatch.setattr(server, "pool", restarted)
            for _ in range(2):
                proxies.recover_reservations(Path("accounts"))
                row = restarted._meta("example")
                assert row["employee_id"] == uid
                assert not (Path("accounts/example") / proxies.PUBLISH_MARKER).exists()
                assert row["login_ok"] == 1 and row["source"] == "cookie"
                assert proxies.get_account_proxy("example")["id"] == node
                record = proxies.list_proxies()[0]
                assert (record["account_count"], record["reserved_count"], record["remaining_slots"]) == (1, 0, 2)
                assert not (await request(other, "GET", STAFF + "/accounts"))["accounts"]
                assert [r["name"] for r in (await request(key, "GET", STAFF + "/accounts"))["accounts"]] == ["example"]
                event, = (await request(owner, "GET", ADDITIONS))["additions"]
                assert (event["account_no"], event["employee_name"], event["backfilled"]) == (1, "wang", 0)
        finally:
            restarted._conn.close()
    _run(run())


def test_unrelated_directory_does_not_inherit_reserved_owner(pool):
    proxy()
    proxies.reserve_employee_proxy("unrelated", "test-owner")
    account = Path("accounts/unrelated")
    account.mkdir(parents=True)
    (account / "cookie_state.json").write_text("{}")
    (account / proxies.PUBLISH_MARKER).write_text("different-operation")
    pool.ensure_account("unrelated")
    proxies.recover_reservations(Path("accounts"))
    assert not pool._meta("unrelated")["employee_id"]
    assert not proxies.get_account_proxy("unrelated")
    assert proxies.list_proxies()[0]["remaining_slots"] == 3


def test_parallel_employee_phone_windows_remain_private_and_release_reservations(pool, monkeypatch):
    queue = server.PhoneLoginQueue(2)
    monkeypatch.setattr(server, "PHONE_LOGINS", queue)

    async def phone(name, number, control):
        assert await control.ask("code", "等待短信", 5) == "00000" + number[-1]
        return cookies(uid="12345678901" + number[-1])

    monkeypatch.setattr(server, "doubao_phone_flow", phone)

    async def scenario():
        proxy()
        owner = await login("admin")
        key, other = await create(owner), await create(owner, "li")
        data = dict(method="phone", terms_accepted=True)
        paths = [await start(key, dict(data, name=f"n{i}", phone=f"1380000000{i}")) for i in range(2)]
        async with asyncio.timeout(2):
            while not all(server.JOBS[n].get("challenge") for n in ("n0", "n1")):
                await asyncio.sleep(.005)
        assert not (await request(other, "GET", STAFF + "/accounts"))["jobs"]
        listing = await request(key, "GET", STAFF + "/accounts")
        assert listing["phone_concurrency"] == 2
        jobs = listing["jobs"]
        assert set(jobs) == {"n0", "n1"}
        assert "1380000000" not in json.dumps(jobs) and "proxy" not in json.dumps(jobs)
        assert jobs["n0"]["phone_tail"] == "0000" and jobs["n1"]["phone_tail"] == "0001"
        await request(other, "POST", STAFF + "/login", dict(data, name="alias", phone="+86 13800000000"), 409)
        assert proxies.list_proxies()[0]["reserved_count"] == 2
        payload = dict(action="answer", challenge_id=jobs["n1"]["challenge"]["id"], code="000001")
        await request(key, "POST", paths[0], payload, 409)
        await request(other, "POST", paths[1], payload, 404)
        task = server.LOGIN_TASKS["n1"]
        await request(key, "POST", paths[1], payload)
        await task
        assert (await request(key, "GET", paths[1]))["status"] == "success"
        assert set((await request(key, "GET", STAFF + "/accounts"))["jobs"]) == {"n0"}
        await request(owner, "PATCH", "/users/wang", dict(permissions=dict(ALL, add=False)))
        assert not (await request(key, "GET", STAFF + "/accounts"))["jobs"]
        assert not queue.slots.active and not server.LOGIN_TASKS
        assert proxies.list_proxies()[0]["reserved_count"] == 0
        assert pool.accounts == ["n1"]

    _run(scenario())


def test_phone_mfa_images_scoped_to_running_job(pool, monkeypatch):
    async def phone(name, number, control):
        control.update(phase="waiting_user", phone_mfa="scan", mfa_expires_at=123,
                       qr_image="image-" + name)
        await asyncio.Event().wait()

    monkeypatch.setattr(server, "doubao_phone_flow", phone)
    monkeypatch.setattr(server, "PHONE_LOGINS", server.PhoneLoginQueue(2))

    async def scenario():
        proxy()
        owner = await login("admin")
        key, other = await create(owner), await create(owner, "li")
        paths = [await start(k, dict(method="phone", name=f"n{i}", phone=f"1380000000{i}", terms_accepted=True))
                 for i, k in enumerate((key, other))]
        async with asyncio.timeout(3):
            while not all(server.JOBS[n].get("qr_image") for n in ("n0", "n1")):
                await asyncio.sleep(.005)
        try:
            for i, k in enumerate((key, other)):
                jobs = (await request(k, "GET", STAFF + "/accounts"))["jobs"]
                assert set(jobs) == {f"n{i}"} and jobs[f"n{i}"]["qr_image"] == f"image-n{i}"
                job = await request(k, "GET", paths[i])
                assert job["phone_mfa"] == "scan" and job["mfa_expires_at"] == 123
                await request(k, "GET", paths[1-i], status=404)
                await request(k, "POST", paths[i], {"action": "refresh"}, 409)
            await request(owner, "PATCH", "/users/wang", dict(permissions=dict(ALL, add=False)))
            assert not (await request(key, "GET", STAFF + "/accounts"))["jobs"]
            assert (await request(other, "GET", paths[1]))["qr_image"] == "image-n1"
        finally:
            for name in list(server.LOGIN_TASKS):
                await server._login_service().cancel(name)
        assert not server.LOGIN_TASKS and not server.JOBS

    _run(scenario())


def test_failed_phone_screenshot_is_private_and_bound_to_current_job(pool, monkeypatch, tmp_path):
    from dola_pool.identity.doubao_login import DoubaoLoginError

    async def fail(name, number, control):
        trace = control.phone_trace
        (tmp_path / "phone_diagnostics" / (trace.attempt + ".png")).write_bytes(b"\x89PNG\r\n\x1a\nimage")
        trace.screenshot = "saved"
        raise DoubaoLoginError("豆包未确认登录，请重新添加或改用扫码登录")

    async def run():
        proxy()
        owner = await login("admin")
        key, other = await create(owner), await create(owner, "other")
        monkeypatch.setattr(server, "doubao_phone_flow", fail)
        data = dict(NEW, method="phone", phone="13800001234", terms_accepted=True)
        path = await start(key, data)
        await asyncio.gather(*list(server.LOGIN_TASKS.values()))
        job = await request(key, "GET", path)
        assert job["screenshot"] == "saved" and "proxy" not in str(job)
        shot = path + "/screenshot"
        admin = "/phone-logins/" + path.split("/")[-1] + "/screenshot"
        await request("", "GET", shot, status=401)
        await request(other, "GET", shot, status=404)
        await request(key, "GET", admin, status=403)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            for actor, url in ((key, shot), (owner, admin)):
                response = await client.get(API + url, headers={"X-Admin-Key": actor})
                assert response.status_code == 200 and response.content.endswith(b"image")
                assert response.headers["content-type"] == "image/png"
                assert "no-store" in response.headers["cache-control"]
        server.JOBS[NEW["name"]]["revoked"] = True
        await request(key, "GET", shot, status=403)
        await request(owner, "GET", admin, status=404)
        server.JOBS.clear()
        await request(key, "GET", shot, status=404)
        await request(owner, "GET", admin, status=404)
        events = [json.loads(line) for line in next((tmp_path / "phone_diagnostics").glob("*.log")).read_text().splitlines()]
        assert events[0]["tail"] == "1234" and events[0]["employee"] and events[0]["proxy"]
        assert events[-1]["outcome"] == "failed" and events[-1]["screenshot"] == "saved"
        assert "未确认登录" in events[-1]["hints"] and data["phone"] not in str(events)
    _run(run())


def test_employee_retry_shot_only_while_new_challenge_is_active(pool, monkeypatch, tmp_path):
    async def phone(name, number, control):
        trace = control.phone_trace
        first = await control.ask("code", "初次输入", 10)
        assert first == "111111"
        (tmp_path / "phone_diagnostics" / (trace.attempt + "-1.png")).write_bytes(b"\x89PNG\r\n\x1a\nretry")
        control.update(code_retry=True, screenshot="saved", screenshot_index=1)
        assert await control.ask("code", "验证码错误，请重新输入", 10) == "222222"
        return cookies()

    async def run():
        proxy()
        owner = await login("admin")
        key, other = await create(owner), await create(owner, "other")
        monkeypatch.setattr(server, "doubao_phone_flow", phone)
        path = await start(key, dict(NEW, method="phone", phone="13800001234", terms_accepted=True))
        shot = path + "/screenshot"
        async with asyncio.timeout(4):
            while not server.JOBS[NEW["name"]].get("challenge"):
                await asyncio.sleep(.01)
        first = (await request(key, "GET", path))["challenge"]["id"]
        await request(key, "GET", shot, status=404)
        body = dict(action="answer", challenge_id=first, code="111111")
        await request(key, "POST", path, body)
        async with asyncio.timeout(4):
            while not server.JOBS[NEW["name"]].get("code_retry"):
                await asyncio.sleep(.01)
        detail = await request(key, "GET", path)
        assert detail["code_retry"] and detail["screenshot"] == "saved"
        assert "screenshot_index" not in detail
        assert (await request(key, "GET", STAFF + "/accounts"))["jobs"][NEW["name"]]["code_retry"]
        await request(key, "POST", path, body, 409)
        await request(other, "GET", shot, status=404)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            r = await client.get(API + shot, headers={"X-Admin-Key": key})
            assert r.status_code == 200 and r.content.endswith(b"retry")
        await request(key, "POST", path, dict(body, challenge_id=detail["challenge"]["id"], code="222222"))
        await asyncio.gather(*list(server.LOGIN_TASKS.values()))
        assert (await request(key, "GET", path))["status"] == "success"
        await request(key, "GET", shot, status=404)
    _run(run())


@pytest.mark.parametrize("scenario", ["success", "both_timeout", "no_backup", "send_timeout", "after_send", "blocked"])
def test_employee_phone_failover_only_while_opening(pool, monkeypatch, tmp_path, scenario):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from dola_pool.identity import doubao_login, doubao_phone

    # 其他导入测试可能留下不含异常类型的 Patchright 桩。这里与模拟窗口一起隔离。
    monkeypatch.setitem(sys.modules, "patchright.async_api",
                        SimpleNamespace(Error=RuntimeError, TimeoutError=TimeoutError))
    opened, closed, sent, verified = [], [], [], []
    first = proxy("第一条")
    second = proxy("第二条", auto=scenario != "no_backup")
    proxies.update_proxy(second, port=9989)
    if scenario == "both_timeout":
        third = proxy("第三条")
        proxies.update_proxy(third, port=9990)

    @asynccontextmanager
    async def window(platform, selected, *, headless):
        assert len(opened) == len(closed)
        opened.append(selected["server"])
        goto = AsyncMock(return_value=SimpleNamespace(status=200))
        if scenario == "blocked":
            goto.return_value.status = 403
        elif scenario not in ("send_timeout", "after_send"):
            if len(opened) == 1:
                goto.side_effect = TimeoutError("private-url")
            elif scenario == "both_timeout":
                goto.return_value.status = 504
        page = SimpleNamespace(goto=goto, url="about:blank", is_closed=lambda: False,
                               on=Mock(), remove_listener=Mock(), evaluate=AsyncMock(return_value={}))
        try:
            yield SimpleNamespace(new_page=AsyncMock(return_value=page))
        finally:
            closed.append(selected["server"])

    async def send(page, phone, control, *, can_send):
        assert can_send()
        assert control.replace_phone_proxy is None
        sent.append(proxies.get_account_proxy(NEW["name"])["id"])
        if scenario == "send_timeout":
            raise doubao_login.ProxyOpenTimeout("点击发码时超时")
        return True

    async def wait(page, phone, *, can_send, trace):
        assert can_send()
        assert phone == "13800001234" and trace is not None
        if scenario == "after_send":
            raise doubao_login.ProxyOpenTimeout("短信已发出，等待超时")
        return 6

    async def confirm(*args):
        verified.append(proxies.get_account_proxy(NEW["name"])["id"])
        return cookies()

    monkeypatch.setattr(doubao_login, "login_window", window)
    monkeypatch.setattr(doubao_phone, "_request_sms", send)
    monkeypatch.setattr(doubao_phone, "_wait_for_sms", wait)
    monkeypatch.setattr(doubao_phone, "_verify_sms", AsyncMock())
    monkeypatch.setattr(doubao_phone, "_wait_for_result", confirm)

    async def run():
        owner = await login("admin")
        key = await create(owner)
        path = await start(key, dict(NEW, method="phone", phone="13800001234", terms_accepted=True))
        task = server.LOGIN_TASKS[NEW["name"]]
        if scenario == "success":
            async with asyncio.timeout(3):
                while not task.done() and not server.JOBS[NEW["name"]].get("challenge"):
                    await asyncio.sleep(.01)
            job = await request(key, "GET", path)
            assert job.get("challenge") and "proxy" not in str(job)
            await request(key, "POST", path, dict(action="answer", challenge_id=job["challenge"]["id"], code="111111"))
        await task
        job = await request(key, "GET", path)
        assert "private-url" not in str(job) and first not in str(job) and second not in str(job)
        if scenario == "success":
            assert job["status"] == "success" and sent == verified == [second]
            assert proxies.get_account_proxy(NEW["name"])["id"] == second
            env = proxies.login_environment_snapshot([NEW["name"]])[NEW["name"]]
            assert env["login_proxy_name"] == "第二条" and env["proxy_changed_since_login"] is False
        else:
            assert job["status"] == "failed" and not verified
            assert sent == ([first] if scenario in ("send_timeout", "after_send") else [])
            assert not proxies.get_account_proxy(NEW["name"])
            if scenario == "no_backup":
                assert "暂无其他可用代理" in job["error"]
            if scenario == "both_timeout":
                assert "更换代理后" in job["error"]
        assert not any(p["reserved_count"] for p in proxies.list_proxies())
        switched = scenario in ("success", "both_timeout")
        assert opened == closed == ["http://127.0.0.1:9988"] + (["http://127.0.0.1:9989"] if switched else [])
        log = next((tmp_path / "phone_diagnostics").glob("*.log")).read_text()
        events = [json.loads(line) for line in log.splitlines()]
        assert len({e["attempt"] for e in events}) == 1
        assert sum(e["event"] == "proxy_switched" for e in events) == int(switched)
        assert first not in log and second not in log and "127.0.0.1" not in log
    _run(run())
