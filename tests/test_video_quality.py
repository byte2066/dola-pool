"""Fast 上传阶段的真实错误形态，使用离线库和本地生成桩。"""
import json
import sqlite3
import time

import pytest

from dola_pool.generation.doubao_receipts import FAST_ID
from dola_pool.scheduling.video_quality import select_upload_rows, upload_failure, upload_health, upload_priority
from dola_pool.tasks.store import TaskStore
from test_doubao import _pool, _run

NOW = 1800000000
PREFIX = "参考图上传失败（ref.png）: HTTPSConnectionPool(host='files.invalid', port=443): "
TLS = PREFIX + "Max retries exceeded with url: /test (Caused by SSLError(SSLEOFError(8,"
TIMEOUT = PREFIX + "Read timed out. (read timeout=120)"


def failed(at, name="db1"):
    return dict(account=name, finished_at=at, error=TLS, outcome="failed")


def delivered(at, name="db2"):
    return dict(account=name, finished_at=at, outcome="completed", conversation_id="ok",
                doubao_receipt=dict(expected=3, has_video=True, binding="verified"))


def job(key, *attempts):
    last = attempts[-1]
    return dict(id="video_" + key, model=FAST_ID, task_type="video", execution_mode="chat",
                reference_count=3, status=last["outcome"], finished_at=last["finished_at"],
                created_at=attempts[0]["finished_at"] - 1, account=last["account"],
                conversation_id=last.get("conversation_id"), attempt_history=json.dumps(attempts))


@pytest.mark.parametrize("fields", [
    dict(conversation_id="active"), dict(submit_intent_at=NOW), dict(doubao_receipt={"expected": 3}),
    dict(outcome="running"), dict(error="【上游拒绝生成】" + TLS), dict(error=PREFIX + "权限问题"),
    dict(error="参考图上传失败（ref）: 400 不支持的图片"), dict(error="上游确认超时"),
    dict(error="参考图上传失败（SSLError）: 未知错误"), dict(error=None),
])
def test_upload_evidence_does_not_include_content_or_unknown_acceptance(fields):
    assert not upload_failure(dict(failed(NOW), **fields))
    assert upload_failure(failed(NOW))
    assert upload_failure(dict(failed(NOW), error=TIMEOUT))


def test_multiple_attempts_count_once_and_recover_by_original_account():
    first = job("a", failed(NOW - 800), failed(NOW - 790), delivered(NOW - 700))
    second = job("b", failed(NOW - 300))
    rows = [second, first, first]
    assert upload_health(rows, NOW) == {
        "db1": dict(upload_failures=2, last_upload_failure=NOW - 300, previous_upload_failure=NOW - 790, upload_penalty=2)}
    assert upload_health(rows, NOW + 6900)["db1"]["upload_penalty"] == 1
    assert upload_health(rows, NOW + 21600) == {}
    assert upload_health([first], NOW)["db1"]["upload_penalty"] == 1
    assert upload_health([first], NOW + 110)["db1"]["upload_penalty"] == 0
    recovered = job("c", delivered(NOW - 100, "db1"))
    assert upload_health([recovered, *rows], NOW) == {}
    assert upload_health([dict(recovered, account="different"), *rows], NOW) == upload_health(rows, NOW)


def test_no_penalty_from_unconfirmed_or_nonproduction_history():
    example = job("a", failed(NOW))
    assert not upload_health([dict(example, **change) for change in (
        dict(id="test_video_123"), dict(task_type="image"), dict(status="processing"),
        dict(recover_state="watching"), dict(status="completed", recover_state="recovered"),
        dict(model="doubao-seedance-2.0-mini"), dict(execution_mode="work"),
        dict(account="different"), dict(conversation_id="new"), dict(finished_at=NOW + 1),
        dict(attempt_history="invalid"), dict(reference_count=0),
    )], NOW)


def save(store, row):
    fields = ",".join(row)
    with store._conn:
        store._conn.execute(f"INSERT INTO tasks ({fields}) VALUES ({','.join(['?'] * len(row))})",
                            tuple(row.values()))


def test_db_and_attached_history_share_the_same_sample(tmp_path):
    store = TaskStore(str(tmp_path / "local.db"))
    now = time.time()
    save(store, job("a", failed(now - 600), delivered(now - 10)))
    save(store, dict(job("b", failed(now - 400)), id="test_1"))
    save(store, dict(job("c", failed(now - 300)), recover_state="watching"))
    conn = sqlite3.connect(":memory:", uri=True)
    conn.execute("ATTACH DATABASE ? AS jobs", ((tmp_path / "local.db").as_uri() + "?mode=ro",))
    selected = select_upload_rows(conn, "jobs")
    assert [r["id"] for r in selected] == ["video_a"]
    stats = store.fast_route_stats()
    assert stats["db1"] == upload_health(selected, now)["db1"]
    assert stats["db2"]["recent_delivered"] == 1
    assert "upload_penalty" not in stats["db2"]


def test_dispatch_respects_manual_order_admission_and_fallback(tmp_path, monkeypatch):
    _, pool = _pool(tmp_path, monkeypatch, dola=())
    store = TaskStore(str(tmp_path / "jobs.db"))
    now = time.time()
    # 测试账号创建后发生的连续异常。同名账号重建前的旧错误单独检查。
    pool._conn.execute("UPDATE accounts_meta SET created_at=?", (now - 3600,))
    pool._conn.commit()
    save(store, job("a", failed(now - 200)))
    save(store, job("b", failed(now - 100)))
    calls = []

    async def generate(name, *args, **kwargs):
        calls.append(name)
        return {"account": name, "local_path": "video.mp4"}

    pool._generate_effective = generate

    def dispatch():
        _run(pool.generate_video("分镜", "9:16", 5, FAST_ID, max_attempts=1,
                                 reference_image_paths=["a", "b", "c"], fast_routes=store.fast_route_stats))

    dispatch()
    assert calls == ["db2"]
    pool.set_preferred("db1")
    dispatch()
    assert calls[-1] == "db1"
    pool.set_preferred(None)
    pool.set_weight("db1", 2)
    dispatch()
    assert calls[-1] == "db1"
    pool.set_weight("db1", 1)
    pool._claim("db2", 2)
    pool.set_preferred("db2")
    dispatch()
    assert calls == ["db2", "db1", "db1", "db1"]
    assert pool.used_today("db2") == pool.used_today("db1") == 3
    with pytest.raises(RuntimeError, match="豆包.*上限"):
        dispatch()
    assert len(calls) == 4


def test_recreated_account_does_not_inherit_predecessor_upload_faults(tmp_path, monkeypatch):
    _, pool = _pool(tmp_path, monkeypatch, dola=())
    at = time.time() - 1000
    stats = upload_health([job("before", failed(at))], at)
    assert stats["db1"]["upload_penalty"] == 1
    rows = pool._doubao_candidates(FAST_ID, "chat", False, time.time(), stats, True)
    assert [row["name"] for row in rows] == ["db1", "db2"]


def test_created_at_and_queue_age_rechecked_for_both_distinct_events(tmp_path, monkeypatch):
    _, pool = _pool(tmp_path, monkeypatch, dola=())
    now = time.time()
    stats = upload_health([job("old", failed(now - 3600)), job("new", failed(now - 1200))], now)
    assert stats["db1"]["upload_penalty"] == 2
    assert upload_priority(stats["db1"], now, now - 2400) == 0
    # 重建后只有一笔，而且已过 15 分钟。此时不得让旧号的一笔把新号降为重复异常。
    pool._conn.execute("UPDATE accounts_meta SET created_at=?", (now - 2400,))
    pool._conn.commit()
    rows = pool._doubao_candidates(FAST_ID, "chat", False, now, stats, True)
    assert [row["name"] for row in rows] == ["db1", "db2"]
    # 任务仍在等可用账号，原快照必须随时钟衰减，不等新任务入队。
    assert upload_priority(stats["db1"], now + 6000) == 1
    assert upload_priority(stats["db1"], now + 18000) == 0
    fresh = upload_health([job("a", failed(now - 3600)), job("b", failed(now - 10))], now)
    assert upload_priority(fresh["db1"], now, now - 3000) == 1
    assert upload_priority(fresh["db1"], now + 900, now - 3000) == 0


TRANSFER = "参考图上传失败（第1张）: transfer SSLError(SSLEOFError)"


def test_only_proven_transfer_failures_affect_static_group():
    from dola_pool.scheduling import video_quality as q

    old = TLS.replace("/test", "/upload/v1/redacted")
    assert q.transfer_eof(dict(failed(NOW), error=old))
    assert not q.transfer_eof(failed(NOW))
    assert not q.transfer_eof(dict(failed(NOW), error=TRANSFER, requests=[dict(stage="视频提交")]))
    bindings = {"a": ("s", 1), "b": ("s", 1), "c": ("s", 1), "d": ("t", 1), "new": ("s", NOW)}
    stats = {"a": dict(last_transfer_eof=NOW - 1100)}
    assert not q.shared_upload_priority(stats, bindings, NOW)
    current = q.with_live_transfers(stats, {"b": ("last_transfer_eof", NOW - 10)}, NOW)
    assert "b" not in stats
    assert q.shared_upload_priority(current, bindings, NOW) == {"a": 2, "b": 2, "c": 2}
    assert not q.shared_upload_priority(current, bindings, NOW + 7200)
    assert not q.shared_upload_priority({**current, "c": {"last_upload_ok": NOW}}, bindings, NOW)
    assert q.with_live_transfers(stats, {"b": ("last_transfer_eof", NOW - 900)}, NOW) == stats
    assert not q.shared_upload_priority(current, {**bindings, "b": ("t", NOW)}, NOW)


def test_slow_delivery_does_not_hide_newer_group_failure():
    from dola_pool.scheduling import video_quality as q

    bindings = {"db1": ("s", 1), "db2": ("s", 1)}
    failed_job = job("a", dict(failed(NOW - 100), error=TRANSFER))
    for sent, expected in ((NOW - 200, {"db1": 1, "db2": 1}), (NOW - 50, {})):
        success = job("b", dict(delivered(NOW), started_at=NOW - 300,
                                requests=[dict(stage="视频提交", started_at=sent)]))
        stats = q.upload_health([failed_job, success], NOW, transport=True)
        assert q.shared_upload_priority(stats, bindings, NOW) == expected


def test_bindings_exclude_unsuitable_routes_and_changed_accounts():
    from dola_pool.scheduling import video_quality as q

    conn = sqlite3.connect(":memory:")
    assert not q.static_bindings(conn)
    conn.executescript("""
        CREATE TABLE proxies(id,enabled,mode,created_at);
        CREATE TABLE account_proxy(account,proxy_id);
        CREATE TABLE account_login_environment(account,site,login_proxy_id,login_proxy_mode,logged_in_at,current_proxy_changed_at);
        CREATE TABLE accounts_meta(name,created_at);
        INSERT INTO proxies VALUES ('s',1,'static',10),('x',1,'extract',10),('off',0,'static',10);
    """)
    for account, proxy, login in [("a", "s", "s"), ("b", "s", "other"), ("c", "x", "x"), ("d", "off", "off")]:
        conn.execute("INSERT INTO accounts_meta VALUES (?,100)", (account,))
        conn.execute("INSERT INTO account_proxy VALUES (?,?)", (account, proxy))
        conn.execute("INSERT INTO account_login_environment VALUES (?,'doubao',?,'static',50,150)", (account, login))
    assert q.static_bindings(conn) == {"a": ("s", 150)}
    conn.close()


@pytest.mark.parametrize("pinned,expected", [(False, "db3"), (True, "db2")])
def test_dispatch_reorders_remaining_accounts_without_new_budget(tmp_path, monkeypatch, pinned, expected):
    from dola_pool.generation.doubao_gen import DoubaoTransferEOF
    from dola_pool.scheduling import video_quality as q

    _, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=("db1", "db2", "db3"))
    monkeypatch.setattr(q, "static_bindings", lambda _: {"db1": ("s", 1), "db2": ("s", 1), "db3": ("t", 1)})
    calls = []
    if pinned:
        pool.set_weight("db1", 3)
        pool.set_weight("db2", 2)

    async def generate(name, *args, **kwargs):
        calls.append(name)
        if name == "db1":
            raise DoubaoTransferEOF(TRANSFER)
        return {"account": name, "local_path": "video.mp4"}

    pool._generate_effective = generate
    _run(pool.generate_video("分镜", "9:16", 5, FAST_ID, max_attempts=2,
                             reference_image_paths=["a", "b"], fast_routes={}))
    assert calls == ["db1", expected]
    assert not pool.used_today("db1") and pool.used_today(expected) == 1


def test_walk_forward_only_uses_earlier_upload_failures():
    from scripts.replay_upload_routes import replay

    overlap = job("overlap", dict(failed(NOW - 100, "db1"), error=TRANSFER), delivered(NOW, "db3"))
    current = job("current", dict(failed(NOW - 20, "db2"), error=TRANSFER))
    groups = {"db1": ("s", 1), "db2": ("s", 1)}
    counts = replay([overlap, current], groups, NOW)["counts"]
    assert counts["combined_eof"] == 0 and counts["concurrent_eof"] == 1
    current["created_at"] = NOW - 110
    assert not replay([overlap, current], groups, NOW)["counts"]["concurrent_eof"]


def test_history_cutoff_excludes_later_rows(tmp_path):
    store = TaskStore(str(tmp_path / "asof.db"))
    save(store, job("prior", failed(NOW - 5)))
    save(store, job("future", failed(NOW + 5)))
    assert [row["id"] for row in select_upload_rows(store._conn, through=NOW)] == ["video_prior"]
