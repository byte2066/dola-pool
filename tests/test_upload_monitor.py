"""静态上传隔离、恢复和真实订单指标。所有网络均用本地桩。"""
import asyncio
import json
import sqlite3
import time

import pytest

from dola_pool.generation.doubao_gen import DoubaoTransferEOF
from dola_pool.scheduling import upload_monitor as monitor
from dola_pool.tasks.store import TaskStore
from test_delivery_metrics import add, attempt, NOW, PRIVATE, TRANSFER
from test_doubao import _pool

FAST = monitor.doubao_receipts.FAST_ID


def record(route, now, ok=True, version=None):
    route.record(dict(at=now, ok=ok), now, version or (route.last_failure, route.last_success))


def test_recovery_requires_real_upload_and_rejects_stale_events():
    route = monitor.Route("t")
    route.failed(10)
    assert route.state == "watch" and route.next_check == 40 and not route.paused(20)
    route.failed(20)
    route.uploaded(19)
    assert route.paused(21) and route.next_check == 50
    record(route, 50, False)
    assert route.next_check == 110 and route.paused(110)
    record(route, 110)
    assert route.paused(140) and route.next_check == 140
    record(route, 140)
    assert route.state == "trial" and not route.paused(145)
    route.failed(150)
    assert route.paused(151) and route.next_check == 270
    route.uploaded(160)
    record(route, 161, False, (150, 0))
    assert route.state == "healthy" and not route.paused(162)
    assert route.next_check == 0 and route.failures == 0
    route.failed(170)
    assert route.state == "watch"
    record(route, 200, True, (150, 0))
    assert route.passes == 0
    for n in range(10):
        record(route, 201+n, False)
    assert route.next_check == 510 and len(route.history) == 6
    assert not route.paused(170+monitor.MAX_AGE) and route.state == "trial"


def test_read_only_full_day_rejects_old_bindings_and_wrong_endpoints(tmp_path):
    path = tmp_path / "jobs.db"
    db = TaskStore(str(path))._conn
    def fail(at, **extra):
        return dict(account=PRIVATE, outcome="failed", error=TRANSFER, started_at=at-1,
                    finished_at=at, **extra)
    good = attempt(started_at=NOW-3, finished_at=NOW, upload_transport=dict(tag="t", phase="uploaded", at=NOW-2))
    for n in range(205):
        add(db, n, good)
    add(db, "mixed", fail(NOW-9), fail(NOW-11), fail(NOW-8, upload_transport=dict(tag="old")),
        fail(NOW-6, upload_transport=dict(tag="t", phase="write")), good)
    db.commit()
    db.close()
    snapshot = monitor.read_snapshot(path, NOW, {PRIVATE: ("line", NOW-10)}, {"line": "t"})
    row = snapshot["groups"]["line"]
    assert row["attempts"] == 208 and row["inferred"] == 1 and row["uploaded"] == 206
    assert row["phases"] == dict(unknown=1, write=1) and row["eof"] == 2
    assert row["latest_ok"] == NOW-2 and row["latest_eof"] == NOW-6 and row["previous_eof"] == NOW-9
    assert snapshot["orders"]["windows"]["24h"]["upload_eof"] == 4
    assert PRIVATE not in json.dumps(snapshot)
    watch = monitor.UploadMonitor()
    route = watch.routes["line"] = monitor.Route("t")
    watch.restore(snapshot["groups"], NOW)
    assert route.state == "healthy"
    route = watch.routes["line"] = monitor.Route("t")
    watch.restore({"line": dict(row, latest_ok=NOW-10)}, NOW)
    assert route.state == "cooldown"
    route = watch.routes["line"] = monitor.Route("t")
    watch.restore({"line": dict(row, latest_ok=NOW-8)}, NOW)
    assert route.state == "watch"


def proxy_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
      CREATE TABLE proxies(id TEXT,protocol TEXT,host TEXT,port INTEGER,username TEXT,password TEXT,
        enabled INTEGER, mode TEXT, site_scope TEXT, created_at REAL);
      CREATE TABLE account_proxy(account TEXT, proxy_id TEXT);
      CREATE TABLE accounts_meta(name TEXT,created_at REAL);
      CREATE TABLE account_login_environment(account TEXT,login_proxy_id TEXT,logged_in_at REAL,
        current_proxy_changed_at REAL, login_proxy_mode TEXT,site TEXT);
      INSERT INTO proxies VALUES ('p','http','local.invalid',123,'secret','secret',1,'static','doubao',10);
      INSERT INTO account_proxy VALUES ('a','p');
      INSERT INTO accounts_meta VALUES ('a',1);
      INSERT INTO account_login_environment VALUES ('a','p',2,8,'static','doubao');
    """)
    return conn


def test_throttled_probe_and_rebind(monkeypatch):
    conn = proxy_db()
    watch = monitor.UploadMonitor()
    route = watch.for_account(conn, "a")
    assert route and not watch.for_account(conn, "missing")
    route.failed(time.time()-10)
    calls = []
    def probe(row, target):
        calls.append(target)
        return dict(stage="response", status=403, issue="", elapsed_ms=3)
    monkeypatch.setattr(monitor.upload_probe, "probe", probe)
    result = asyncio.run(watch.check(conn, "p"))
    assert not result["ok"] and route.state == "cooldown" and "secret" not in json.dumps(result)
    with pytest.raises(RuntimeError):
        asyncio.run(watch.check(conn, "p"))
    assert len(calls) == 1
    conn.execute("UPDATE proxies SET host='new.invalid'")
    new = watch.for_account(conn, "a")
    assert new is not route and new.state == "idle"
    conn.execute("UPDATE account_login_environment SET login_proxy_id='moved'")
    with pytest.raises(ValueError):
        asyncio.run(watch.check(conn, "p"))
    assert not watch.routes and len(calls) == 1
    conn.close()


def test_rebinding_during_probe_discards_result(monkeypatch):
    conn = proxy_db()
    watch = monitor.UploadMonitor()
    async def change(*args):
        conn.execute("UPDATE proxies SET enabled=0")
        return dict(stage="response", status=204, issue="", elapsed_ms=1)
    monkeypatch.setattr(monitor.asyncio, "to_thread", change)
    route = watch.for_account(conn, "a")
    with pytest.raises(ValueError):
        asyncio.run(watch.check(conn, "p"))
    assert route.history == [] and not route.running
    conn.close()


def make_pool(tmp_path, monkeypatch):
    _, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=("db1", "db2", "db3"))
    bindings = {"db1": ("p", 1), "db2": ("p", 1), "db3": ("other", 1)}
    monkeypatch.setattr(monitor, "static_routes", lambda conn, **k: (bindings, {"p": "t", "other": "u"}))
    pool.upload_monitor = monitor.UploadMonitor()
    return pool, pool.upload_monitor.for_account(pool._conn, "db1")


async def submit(pool, **options):
    return await pool.generate_video("分镜", "9:16", 5, FAST, reference_image_paths=["a"], **options)


def test_live_eof_defers_other_accounts_on_same_proxy(tmp_path, monkeypatch):
    pool, route = make_pool(tmp_path, monkeypatch)
    calls = []
    async def generate(account, *args, **opts):
        calls.append(account)
        if len(calls) == 1:
            raise DoubaoTransferEOF(TRANSFER)
        return dict(local_path="demo.mp4", account=account)
    pool._generate_effective = generate
    assert asyncio.run(submit(pool, max_attempts=2))["account"] == "db3"
    assert calls == ["db1", "db3"] and route.state == "watch"
    assert pool.used_today("db1") == 0 and pool.used_today("db3") == 1


def test_trial_slot_is_single_and_released_on_interrupt(tmp_path, monkeypatch):
    pool, route = make_pool(tmp_path, monkeypatch)
    pool.set_max_concurrency(2)
    now = time.time()
    route.failed(now-90)
    route.failed(now-80)
    record(route, now-50)
    record(route, now-20)
    assert route.state == "trial"
    calls = []
    def cancel(*args):
        assert route.trial
        raise asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(submit(pool, on_account_try=cancel))
    assert not route.trial and pool.used_today("db1") == 0
    async def race():
        entered, release = asyncio.Event(), asyncio.Event()
        async def generate(account, *args, **opts):
            calls.append(account)
            if len(calls) == 1:
                entered.set()
                await release.wait()
            return dict(local_path="demo.mp4", account=account)
        pool._generate_effective = generate
        job = asyncio.create_task(submit(pool, fast_routes={"db1": {"last_upload_failure": now-80}}))
        await asyncio.wait_for(entered.wait(), 3)
        assert route.trial
        second = await asyncio.wait_for(submit(pool), 3)
        release.set()
        await job
        assert second["account"] == "db3"
    asyncio.run(race())
    assert calls == ["db1", "db3"] and route.state == "healthy" and not route.trial


def test_status_rechecked_after_login_and_text_jobs_unchanged(tmp_path, monkeypatch):
    pool, route = make_pool(tmp_path, monkeypatch)
    seen = []
    async def login(name, **kwargs):
        if name == "db1":
            route.failed(time.time()-1)
            route.failed(time.time())
        return dict(ok=True, status="ok", probed=False)
    async def generate(name, *args, **opts):
        return dict(local_path="demo.mp4", account=name)
    pool.probe_hello_async = login
    pool._generate_effective = generate
    asyncio.run(submit(pool, max_attempts=1, on_account_try=lambda *args: seen.append(args)))
    assert seen == [("db3", 1)] and route.state == "cooldown"
    assert pool.used_today("db1") == 0
    assert asyncio.run(pool.generate_video("分镜", "9:16", 5, FAST))["account"] == "db1"


def test_failed_manual_recheck_before_trial_restarts_cooldown():
    route = monitor.Route("t")
    route.failed(10)
    record(route, 40)
    record(route, 70)
    assert route.state == "trial"
    record(route, 100, False)
    assert route.paused(101) and route.next_check == 130


def test_upload_ack_releases_only_own_ticket_before_video_finishes(tmp_path, monkeypatch):
    pool, route = make_pool(tmp_path, monkeypatch)
    route.failed(time.time()-10)
    async def generate(account, *args, **opts):
        assert route.trial
        opts["on_conversation_id"](account, "conversation", 100)
        await asyncio.sleep(0)
        assert not route.trial and route.state == "healthy"
        route.failed(time.time())
        assert route.claim() and route.trial
        return dict(local_path="ok.mp4", account=account)
    pool._generate_effective = generate
    pool._conn.execute("UPDATE accounts_meta SET preferred=1 WHERE name='db1'")
    asyncio.run(submit(pool))
    assert route.trial and route.state == "watch"


def test_background_probe_starts_with_failed_host_then_validates_distinct_host(monkeypatch):
    from types import SimpleNamespace

    conn = proxy_db()
    watch = monitor.UploadMonitor()
    route = watch.for_account(conn, "a")
    route.failed(100, "tos-d-x-lq")
    route.failed(102, "tos-d-x-lq")
    clock, seen = [102], []
    monkeypatch.setattr(monitor, "time", SimpleNamespace(time=lambda: clock[0]))
    async def advance(seconds):
        assert seconds == 10
        clock[0] += seconds
        if clock[0] > 220:
            raise asyncio.CancelledError
    def check(row, target):
        seen.append((clock[0], target))
        return dict(stage="response", status=204, issue="", elapsed_ms=1)
    monkeypatch.setattr(monitor.upload_probe, "probe", check)
    monkeypatch.setattr(monitor.asyncio, "sleep", advance)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(watch.run(conn))
    assert seen == [(132, monitor.upload_probe.STORAGE[2]), (162, monitor.upload_probe.STORAGE[3])]
    assert route.state == "trial" and not route.running and not route.next_check
    conn.close()


def test_new_failure_after_old_incident_expires_keeps_new_cooldown():
    route = monitor.Route("t")
    route.failed(100)
    route.failed(101)
    assert not route.paused(86501) and route.state == "trial"
    record(route, 86531, False)
    due = route.next_check
    assert route.paused(86532) and due == route.next_check > 86532
    record(route, due)
    record(route, due+30)
    assert not route.paused(due+31) and route.state == "trial"
