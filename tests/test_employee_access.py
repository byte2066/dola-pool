"""员工访问、真实 SQLite 绑定与登录编排。仅替换外部网站。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import threading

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
    monkeypatch.setattr(server.store, "busy_account_ids", lambda: set())
    for key in ("JOBS", "ADMIN_SESSIONS", "LOGIN_CONTROLS", "LOGIN_TASKS"):
        monkeypatch.setattr(server, key, {})
    monkeypatch.setattr(server, "ADD_ACCOUNT_SEM", asyncio.Semaphore(1))
    monkeypatch.setattr(server, "ADD_SEM_HOLDER", {"what": ""})
    result = BrowserPool("accounts", str(db))
    monkeypatch.setattr(server, "pool", result)
    monkeypatch.setattr(config, 'ADMIN_KEY', 'local-owner-test-password')
    user_store._seed()

    async def qr(*args, **kwargs):
        return cookies()

    monkeypatch.setattr(server, "doubao_login_flow", qr)
    monkeypatch.setattr(doubao_gen, "probe_employee_login", lambda path, url: bool(url))
    yield result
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
        assert len(rows) == 1 and set(rows[0]) == {"name", "note", "login_ok", "login_checked_at", "created_at"}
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
        monkeypatch.setattr(doubao_gen, "probe_employee_login", lambda *args: None)
        assert (await request(key, "POST", verify))["verified"] is None
        assert pool._meta(name)["login_ok"] == 1
        monkeypatch.setattr(doubao_gen, "probe_employee_login", lambda *args: False)
        assert not (await request(key, "POST", verify))["verified"]
        assert pool._meta(name)["login_ok"] == 0
        assert proxies.list_proxies()[0]["remaining_slots"] == 0
        proxies.update_proxy(pid, auto_assign=False)
        monkeypatch.setattr(doubao_gen, "probe_employee_login", lambda *args: True)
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
        assert pool._conn.execute("SELECT used FROM usage WHERE account=?", (name,)).fetchone()[0] == 2
        await request(key, "POST", STAFF + "/login", again, 409)
        pool.set_login_status(name, False)
        proxies.update_proxy(pid, enabled=False)
        await request(key, "POST", verify, status=409)
        await request(key, "POST", STAFF + "/login", again, 409)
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
            return resume.wait(5)

        monkeypatch.setattr(doubao_gen, "probe_employee_login", probe)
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
            return cookies(sid="changed-session")

        monkeypatch.setattr(server, "doubao_phone_flow", phone)
        data = dict(NEW, method="phone", phone="13800000000", terms_accepted=True, relogin=True)
        for result in (False, None):
            monkeypatch.setattr(doubao_gen, "probe_employee_login", lambda *args: result)
            await complete(key, data, "failed")
            assert state.read_bytes() == old
            assert proxies.get_account_proxy(name)["id"] == pid
        monkeypatch.setattr(doubao_gen, "probe_employee_login", lambda *args: True)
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
