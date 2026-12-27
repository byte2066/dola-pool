"""验证名额与真实上传分开取证。所有账号、传输、派发均使用离线桩。"""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from dola_pool.core import video_build
from dola_pool.generation import request_audit as audit
from dola_pool.network.upload_probe import transport_tag
from dola_pool.scheduling import upload_monitor as monitor
from dola_pool.scheduling.delivery_metrics import evaluate
from test_delivery_metrics import add, attempt, db, DAY, NOW, PRIVATE, TRANSFER
from test_upload_monitor import make_pool, record, submit


def test_fingerprint_stable_and_source_sensitive(tmp_path):
    for name in video_build.FILES:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(name)
    original = video_build.fingerprint(tmp_path)
    (tmp_path / "tasks.db").write_text("ignored")
    assert len(original) == 64 and original == video_build.fingerprint(tmp_path)
    (tmp_path / "server.py").write_text("change")
    assert video_build.fingerprint(tmp_path) != original


def test_full_order_must_belong_to_current_build_even_when_no_upload(db):
    old = attempt(video_build="past", upload_transport=dict(at=NOW-1, phase="uploaded"))
    current = attempt(video_build="new", upload_transport=dict(at=NOW-1, phase="uploaded"))
    add(db, 1, current, created_at=NOW-4)
    add(db, 2, old, current, created_at=NOW-4)
    add(db, 3, attempt(video_build="new"), created_at=NOW-4, status="failed")
    add(db, 4, current, account="different", created_at=NOW-4)
    add(db, 5, current, created_at=NOW-DAY-4)
    add(db, 6, current, created_at=NOW-4, recover_state="watching")
    out = evaluate(db, NOW, build="new", comparison_at=NOW-DAY)
    c = out["comparison"]
    assert out["watching"] == 1 and c["after"]["success_rate"] == 1
    assert c["current_build"]["terminal"] == 2 and c["current_build"]["success_rate"] == .5
    assert "new" not in json.dumps(out)


def test_scheduler_marks_actual_trial_on_bound_attempt(tmp_path, monkeypatch):
    pool, route = make_pool(tmp_path, monkeypatch)
    now = time.time()
    url = "http://example.invalid:9000"
    # 用同一脱敏标记贯穿静态线路选择、尝试绑定与实际上传。
    tag = transport_tag(url)
    route.tag = tag
    monkeypatch.setattr(monitor, "static_routes", lambda *a, **k: ({"db1": ("p", 1)}, {"p": tag}))
    route.failed(now-90)
    route.failed(now-80)
    record(route, now-50)
    record(route, now-20)
    row = {}
    def begin(account, number):
        row.update(account=account, started_at=now, outcome="running")
        audit.bind(row)
    async def generate(account, *args, **kwargs):
        audit.upload_transport(SimpleNamespace(proxies={"https": url}))
        return dict(local_path="demo.mp4", account=account)
    pool._generate_effective = generate
    async def exercise():
        async with audit.task_scope():
            await submit(pool, on_account_try=begin, excluded_accounts={"db2", "db3"})
    asyncio.run(exercise())
    assert route.state == "healthy" and row["upload_trial"] == dict(reason="probed", tag=tag)
    assert row["upload_transport"]["tag"] == tag and url not in str(row)


@pytest.mark.parametrize("reason", ["probed", "watch", "expired"])
def test_trial_requires_actual_matching_transfer(reason):
    def order(phase, *, tag="t", at=NOW-2, error=""):
        info = dict(tag=tag, at=at, phase=phase)
        item = dict(account=PRIVATE, outcome="failed", upload_trial=dict(reason=reason, tag="t"), started_at=NOW-5,
                       upload_transport=info, finished_at=NOW-1, error=error)
        return dict(attempt_history=[item], status="failed", finished_at=NOW)
    rows = [order("uploaded"), order("write", error=TRANSFER), order("response"),
            order("uploaded", tag="old"), order("uploaded", at=NOW-15)]
    line = monitor.summarize(rows, {PRIVATE: ("p", 1)}, {"p": "t"}, NOW)["p"]
    assert line["validation"][reason] == dict(uploaded=1, eof=1, other=1)


def test_watch_expiry_does_not_count_as_probe_success():
    route = monitor.Route("test")
    route.failed(100)
    assert route.trial_reason() == "watch"
    route.expire(100 + monitor.MAX_AGE)
    assert route.state == "trial" and route.trial_reason() == "expired"


def test_idle_trial_needs_fresh_evidence():
    route = monitor.Route("test")
    route.failed(100)
    record(route, 130)
    record(route, 160)
    assert route.trial_reason() == "probed"
    route.expire(160 + 2*monitor.MAX_AGE)
    assert route.state == "trial" and route.trial_reason() == "expired"


def test_rebound_requires_new_transport_and_never_creates_an_active_route(tmp_path):
    from test_upload_monitor import proxy_db
    from dola_pool.tasks.store import TaskStore

    conn = proxy_db()
    conn.execute("UPDATE account_login_environment SET login_proxy_id='old', current_proxy_changed_at=?", (NOW-100,))
    pool = SimpleNamespace(upload_monitor=monitor.UploadMonitor(), _conn=conn)
    rebound = monitor.rebound_routes(conn)
    assert rebound["a"][:2] == ("p", NOW-100)
    assert not pool.upload_monitor.for_account(conn, "a")
    path = tmp_path / "temp.db"
    jobs = TaskStore(str(path))._conn
    tag = transport_tag("http://local.invalid:123")
    for i, (age, key, phase) in enumerate([
        (200, tag, "uploaded"), (50, "stale", "uploaded"), (40, tag, "uploaded"),
        (30, tag, "write"), (20, tag, "unknown"), (10, tag, None),
    ]):
        a = dict(account="a", outcome="failed", started_at=NOW-age, finished_at=NOW-1,
                 error=TRANSFER if phase == "write" else "")
        if phase:
            a["upload_transport"] = dict(at=NOW-age+1, tag=key, phase=phase)
        add(jobs, i, a, account="a", conversation_id="", status="failed", created_at=NOW-300)
    jobs.commit()
    jobs.close()
    out = monitor.read_snapshot(path, NOW, {}, {}, build="current", rebound=rebound)
    assert out["orders"]["comparison"]["rebound"] == dict(
        accounts=1, routes=1, outcomes=dict(uploaded=1, eof=1, other=1))
    assert tag not in json.dumps(out) and not out["groups"]
    conn.execute("UPDATE proxies SET enabled=0")
    assert not monitor.rebound_routes(conn)
    conn.close()
