"""Offline regressions for video capacity and live dispatch checks."""
import asyncio
import datetime
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import config
from dola_pool.tasks.store import PendingTaskLimitExceeded, TaskQuotaExceeded, TaskStore


def run_isolated(coro):
    # Do not reset the process default loop used by legacy sync callers.
    with asyncio.Runner(loop_factory=asyncio.new_event_loop) as runner:
        return runner.run(coro)


def test_queue_statistics_are_indexed_and_only_eta_can_lag(tmp_path, monkeypatch):
    db = tmp_path / "tasks.db"
    store = TaskStore(str(db))
    now = time.time()
    for i in range(3):
        store.create(str(i), "m", "p", "16:9", 10)
        store.update(str(i), status="completed", started_at=now-300, finished_at=now)
    store._conn.close()
    store = TaskStore(str(db))
    store.create("new", "m", "p", "16:9", 10)
    clock = [100.]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    queries = []
    store._conn.set_trace_callback(queries.append)

    def sample():
        return store.queue_progress(created_at=now+1, duration=10)

    assert sample() == dict(ahead=1, running=0, typical_seconds=300)
    store.update("new", status="processing")
    assert sample() == dict(ahead=0, running=1, typical_seconds=300)
    store.update("new", status="completed", started_at=now-100, finished_at=now)
    assert sample()["running"] == 0
    assert sum("SELECT AVG(" in q for q in queries) == 1
    clock[0] += 6
    assert sample()["typical_seconds"] == 250
    assert store.auto_upscale_pending() == []
    store._conn.set_trace_callback(None)
    for sql in queries:
        if sql.startswith(("SELECT COUNT", "SELECT AVG")):
            plan = [r[3] for r in store._conn.execute("EXPLAIN QUERY PLAN " + sql)]
            assert any("SEARCH tasks" in step for step in plan), plan
        elif "upscale_auto=1" in sql:
            plan = [r[3] for r in store._conn.execute("EXPLAIN QUERY PLAN " + sql)]
            assert any("tasks_auto_upscale" in step for step in plan), plan
    store._conn.close()


def test_key_day_boundary_images_and_parallel_last_slot(tmp_path):
    store = TaskStore(str(tmp_path / "tasks.db"))
    opts = dict(api_key_hash="customer", daily_limit=2, max_pending=1)
    midnight = datetime.datetime.combine(datetime.date.today(), datetime.time.min).timestamp()
    for key, created in [("yesterday", midnight-1), ("today", midnight)]:
        store.create(key, "m", "p", "16:9", 10, api_key_hash="customer")
        store.update(key, status="completed", created_at=created)
    store.create("image", "m", "p", "16:9", 10, api_key_hash="customer", task_type="image")

    def submit(i):
        try:
            store.create(str(i), "m", "p", "16:9", 10, video_request=(str(i), "hash"), **opts)
        except PendingTaskLimitExceeded:
            return None
        return str(i)

    with ThreadPoolExecutor(10) as executor:
        winner, = [key for key in executor.map(submit, range(20)) if key is not None]
    assert store.pending_task_count() == 1
    assert store._conn.execute("SELECT COUNT(*) FROM video_requests").fetchone()[0] == 1
    store.update(winner, status="completed")
    assert store.create("copy", "m", "p", "16:9", 10, video_request=(winner, "hash"), **opts) == winner
    with pytest.raises(TaskQuotaExceeded):
        store.create("third", "m", "p", "16:9", 10, video_request=("third", "hash"), **opts)
    assert store.video_request("customer", "third") is None
    store._conn.close()


def test_automatic_executor_grows_without_interrupting_work(monkeypatch):
    import server
    from types import SimpleNamespace

    class Pool:
        max_concurrency = 5
        semaphore = SimpleNamespace(active=1, waiting=0)

        def set_max_concurrency(self, n):
            self.max_concurrency = n

    monkeypatch.setattr(server, "pool", Pool())
    monkeypatch.setattr(server, "_admin_auth", lambda _: None)
    monkeypatch.setattr(server, "store", SimpleNamespace(set_global_concurrency=lambda n: None))
    monkeypatch.setattr(server, "_THREAD_POOL", None)
    monkeypatch.setattr(server, "_THREAD_CAPACITY", 0)
    monkeypatch.setattr(server.os, "cpu_count", lambda: 4)
    monkeypatch.setattr(config, "THREAD_POOL_MAX", 0)

    async def run():
        assert server.open_thread_pool() == 64
        started, release = threading.Event(), threading.Event()

        def long_work():
            started.set()
            return release.wait(5)

        old = asyncio.create_task(asyncio.to_thread(long_work))
        try:
            while not started.is_set():
                await asyncio.sleep(.001)
            await server.admin_set_concurrency(server.ConcurrencySettings(max_concurrency=500), "admin")
            assert server._THREAD_CAPACITY > 500
            assert await asyncio.to_thread(lambda: True)
        finally:
            release.set()
        assert await old
        monkeypatch.setattr(config, "THREAD_POOL_MAX", 17)
        assert server.open_thread_pool() == 17

    run_isolated(run())


@pytest.mark.parametrize("during_probe", ["claim", "disable", "risk", "same_user", "replaced"])
def test_large_pool_rechecks_current_account_and_shared_quota(tmp_path, monkeypatch, during_probe):
    from test_doubao import _pool, _doubao_login
    from dola_pool.network import proxy_store

    monkeypatch.setattr(config, "DOUBAO_DAILY_LIMIT", 3)
    monkeypatch.setattr(proxy_store, "DB_PATH", tmp_path / "pool.db")
    _, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=[f"d{i:03d}" for i in range(110)])
    _doubao_login(pool, "d000", "12345678901", "a" * 32)
    _doubao_login(pool, "d001", "12345678901", "b" * 32)
    probes, calls, scans = [], [], []
    scan = pool._scheduling_rows

    def read():
        scans.append(1)
        return scan()

    async def probe(name, **kw):
        probes.append(name)
        if name == "d000":
            if during_probe == "claim":
                pool._claim("d001", 3)
            elif during_probe == "disable":
                pool.set_scheduling(name, False)
            elif during_probe == "risk":
                pool._set_risk(name, "blocked")
            elif during_probe == "replaced":
                _doubao_login(pool, name, "81234567890", "c" * 32)
            else:
                pool._mark_daily_limit("d001", "quota")
        return dict(ok=True, probed=False)

    async def generate(name, *args, **kwargs):
        calls.append(name)
        return dict(account=name, delivery="link", video_url="https://offline.invalid/video")

    monkeypatch.setattr(pool, "_scheduling_rows", read)
    monkeypatch.setattr(pool, "probe_hello_async", probe)
    monkeypatch.setattr(pool, "_generate_effective", generate)
    monkeypatch.setattr(pool, "_sync_engine", lambda: pytest.fail("resolved all proxies for one job"))
    run_isolated(pool.generate_video("p", "16:9", 10, "doubao-seedance-2.0-fast", execution_mode="chat"))
    assert probes[0] == "d000" and calls == [probes[-1]]
    if during_probe not in ("disable", "replaced"):
        assert calls == ["d002"] and len(scans) == 1
    else:
        assert "d000" not in calls
    pool._conn.close()


def test_health_does_not_resolve_any_proxy_or_rebuild_shared_engine(tmp_path, monkeypatch):
    from test_doubao import _pool
    from dola_pool.network import proxy_store
    monkeypatch.setattr(proxy_store, "DB_PATH", tmp_path / "pool.db")
    _, pool = _pool(tmp_path, monkeypatch)
    pool._claim("db1", 1)
    expected = pool.engine_snapshot()
    engine = pool._engine
    for method in ("_proxy_url_for", "_egress_for"):
        monkeypatch.setattr(pool, method, lambda _: pytest.fail("health opened a route"))
    assert pool.health_counts() == {k: v for k, v in expected.items() if k not in ("accounts", "isolation")}
    assert pool._engine is engine
    pool._conn.close()


@pytest.mark.parametrize("change", ["record", "claim", "daily", "blocked", "balance"])
def test_last_shared_quota_blocks_same_turn_admission(tmp_path, monkeypatch, change):
    import server
    from test_doubao import _pool, _doubao_login
    from dola_pool.scheduling.quota import usage_day

    monkeypatch.setattr(config, "DOUBAO_DAILY_LIMIT", 3)
    names = [f"d{i:03d}" for i in range(100)]
    _, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=names)
    _doubao_login(pool, names[0], "12345678901", "a" * 32)
    _doubao_login(pool, names[1], "12345678901", "b" * 32)
    pool._conn.executemany("INSERT INTO usage(account,day,used) VALUES (?,?,?)",
                           [(n, usage_day(), 1 if i < 2 else 3) for i, n in enumerate(names)])
    pool._conn.commit()
    store = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "pool", pool)
    client = dict(api_key_hash="customer", api_key_name="test", daily_limit=1,
                  allowed_durations=[10], concurrency_limit=1)

    async def inline(func, *args, **kwargs):
        # Resume just before the gate without letting call_soon expire the snapshot.
        return func(*args, **kwargs)

    async def no_generation(*args, **kwargs):
        return None

    monkeypatch.setattr(asyncio, "to_thread", inline)
    monkeypatch.setattr(server, "_run_task", no_generation)

    async def submit():
        assert pool.available
        snapshot = pool._dispatch_snapshot
        if change == "record":
            assert pool._record_claim(names[1], 1, "last") == 1
        elif change == "claim":
            pool._claim(names[1])
        elif change == "daily":
            pool._mark_daily_limit(names[1], "limit")
        elif change == "blocked":
            pool._mark_quota_blocked(names[1], "quota")
        else:
            pool._set_credit_balance(names[1], 0)
        assert pool.same_login(names[0]) == [names[1]]
        assert snapshot is not None and pool._dispatch_snapshot is snapshot
        with pytest.raises(server.HTTPException) as exc:
            await server._submit_task(client, "doubao-seedance-2.0-fast", "p", "16:9", 10, [],
                                      execution_mode="chat", video_request=("reject", "hash"))
        assert exc.value.status_code == 429
        assert not pool.available
        assert pool.all_accounts_limited == (change in ("record", "claim", "daily"))
        assert pool.all_accounts_quota_blocked == (change in ("blocked", "balance"))
        assert not store.video_request("customer", "reject") and not store.pending_task_count()
        store.create("valid", "m", "p", "16:9", 10, api_key_hash="customer", daily_limit=1)
        if change in ("daily", "blocked", "balance"):
            pool.reset_daily_quotas()
            assert pool.available

    run_isolated(submit())
    pool._conn.close()
    store._conn.close()
