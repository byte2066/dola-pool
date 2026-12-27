"""管理员的账号生成历史。仅使用临时账号、临时库和本地任务。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import time

import httpx

from dola_pool.tasks.store import TaskStore


def identity(name):
    if name in ("A", "B"):
        return {"account_no": 1 if name == "A" else 2, "created_at": 10}


def create(store, task_id, **fields):
    image = task_id.startswith("img_")
    store.create(task_id, "demo", "private prompt", "16:9", 0 if image else 10,
                 task_type="image" if image else "video", execution_mode="chat")
    store.update(task_id, **fields)


def page(store, number=1, *, status=None, task_type=None, offset=0, limit=10):
    return store.generation_page(number, status=status, task_type=task_type, limit=limit, offset=offset)


def test_backfill_retries_recovery_and_legacy_images_survive_cleanup(tmp_path):
    path = str(tmp_path / "tasks.db")
    store = TaskStore(path)
    attempts = [dict(account="A", outcome="failed", started_at=20, error="上传失败"),
                dict(account="A", outcome="failed", started_at=25, error="token=private"),
                dict(account="B", outcome="failed", started_at=30, error="超时")]
    create(store, "recovered", status="completed", recover_state="recovered", account="B",
           attempt_history=json.dumps(attempts), finished_at=40)
    create(store, "img_old", account="A", attempted_accounts='["B","A"]', status="completed",
           started_at=50, finished_at=60)
    create(store, "very_old", account="B", started_at=1, status="completed", finished_at=2)
    create(store, "broken", account="B", status="failed", attempt_history="invalid json",
           error="https://example.test/private", finished_at=80)
    create(store, "no_account", status="failed", finished_at=90)
    create(store, "gone", status="failed", account="deleted", finished_at=95)
    store.enable_account_generations(identity)
    assert store.generation_totals() == {
        1: dict(completed=1, failed=2, success_rate=33.33, total=3),
        2: dict(completed=1, failed=1, success_rate=50, total=2)}
    assert [(r["id"], r["attempt"]) for r in page(store)["records"]] == [
        ("img_old", 2), ("recovered", 2), ("recovered", 1)]
    assert page(store, 2, status="completed")["records"][0]["recovered"] == 1
    assert "private" not in str(page(store)) + str(page(store, 2))
    assert page(store, status="failed")["records"][1]["error"] == "上传失败"
    assert store.delete_task("img_old")
    assert len(store.prune_finished(14)) == 5
    store._conn.close()
    st = TaskStore(path)
    st.enable_account_generations(identity)
    assert st.generation_totals()[1]["total"] == 3
    assert len(page(st, 2)["records"]) == 2


def test_running_watching_late_success_and_validation_do_not_double_count(tmp_path):
    st = TaskStore(str(tmp_path / "t.db"))
    st.enable_account_generations(identity)
    history = json.dumps([dict(account="A", outcome="running", started_at=80)])
    create(st, "one", status="processing", account="A", attempt_history=history)
    assert not page(st)["records"]
    st.update_chat_attempt("one", "A", None, history, status="failed", error="超时", recover_state="watching")
    assert not page(st)["records"]
    st.update("one", recover_state="gave_up")
    assert st.generation_totals()[1]["success_rate"] == 0
    for _ in range(2):
        st.update("one", status="completed", recover_state="recovered")
    assert st.generation_totals()[1] == dict(total=1, completed=1, failed=0, success_rate=100)
    assert page(st)["records"][0]["error"] == ""
    create(st, "test_rejected", status="failed", account="A", error="时长不符",
           attempt_history=json.dumps([dict(account="A", outcome="completed")]))
    assert page(st, status="failed")["records"][0]["error"] == "时长不符"
    assert st.generation_totals()[1]["success_rate"] == 50
    create(st, "img_interrupted", status="processing", account="B")
    st.recover_runtime_jobs()
    assert st.generation_totals()[2]["failed"] == 1


def test_truncated_attempts_and_paired_work_generations(tmp_path):
    st = TaskStore(str(tmp_path / "t.db"))
    st.enable_account_generations(identity)
    first = dict(account="A", outcome="failed", started_at=100, error="超时")
    second = dict(account="B", outcome="completed", started_at=200)
    create(st, "video", status="processing", account="A", attempt_history=json.dumps([first]))
    st.update("video", status="processing", account="B", attempted_accounts='["A","B"]',
              attempt_history=json.dumps([first, second]))
    st.update("video", status="completed", attempt_history=json.dumps([second]))
    assert page(st)["records"][0]["status"] == "failed"
    assert page(st, 2)["records"][0]["attempt"] == 2
    create(st, "pair", status="completed", account="B", recover_state="watching",
           work_pair_state=json.dumps({"pending": [{"account": "A"}]}),
           attempt_history=json.dumps([first, second]))
    assert st.generation_totals()[1]["total"] == 1
    assert st.generation_totals()[2]["completed"] == 2
    first.update(outcome="completed", recovered=True)
    st.update("pair", attempt_history=json.dumps([first, second]), recover_state="checked")
    assert st.generation_totals()[1]["completed"] == 1
    assert st.generation_totals()[2]["completed"] == 2


def test_concurrent_results_and_idempotent_reopen(tmp_path):
    path = str(tmp_path / "t.db")
    st = TaskStore(path)
    st.enable_account_generations(identity)

    def record(i):
        create(st, f"job-{i}", status="processing", account="A")
        st.update(f"job-{i}", status="failed" if i % 2 else "completed")
        st.update(f"job-{i}", status="completed")

    with ThreadPoolExecutor(max_workers=8) as threads:
        list(threads.map(record, range(60)))
    st._conn.close()
    reader = TaskStore(path)
    reader.enable_account_generations(identity)
    assert reader.generation_totals()[1] == dict(completed=60, failed=0, total=60, success_rate=100)
    assert len({r["id"] for i in range(6) for r in page(reader, offset=i*10)["records"]}) == 60


def test_admin_projection_filters_and_account_lifetime(tmp_path, monkeypatch):
    import server
    from dola_pool.scheduling.browser_pool import BrowserPool
    from dola_pool.network import proxy_store
    from dola_pool.identity import cred_store

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(proxy_store, "DB_PATH", tmp_path / "pool.db")
    monkeypatch.setattr(cred_store, "_CREDFILE", tmp_path / "creds")
    pool = BrowserPool("accounts", str(proxy_store.DB_PATH))
    for name in ["甲", "乙"]:
        (pool.accounts_dir / name).mkdir(parents=True)
        pool.ensure_account(name)
    st = TaskStore(str(tmp_path / "t.db"))
    st.enable_account_generations(pool.generation_identity)
    monkeypatch.setattr(server, "store", st)
    monkeypatch.setattr(server, "pool", pool)
    def session(token):
        if not token:
            raise server.HTTPException(401, "请先登录")
        return {"role": token}

    monkeypatch.setattr(server, "_session_user", session)

    for i in range(3):
        create(st, "img_" + str(i), status="failed", account="甲", error="失败",
               started_at=time.time(), video_link="private-signed-url")
    create(st, "test_video", account="甲", status="completed")
    create(st, "other", status="processing", account="乙")
    pool.rename_account("甲", "新名")

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                     base_url="http://test/api/admin/") as client:
            path = "accounts/新名/generations"
            assert (await client.get(path)).status_code == 401
            client.headers["X-Admin-Key"] = "employee"
            assert (await client.get(path)).status_code == 403
            client.headers["X-Admin-Key"] = "admin"
            assert (await client.get("accounts/甲/generations")).status_code == 404
            for invalid in ("limit=0", "limit=101", "offset=-1", "status=queued", "task_type=anything"):
                assert (await client.get(path + "?" + invalid)).status_code == 422
            rows = (await client.get("accounts")).json()["accounts"]
            by_name = {r["name"]: r["generation_stats"] for r in rows}
            assert by_name["新名"] == dict(total=4, failed=3, completed=1, success_rate=25)
            assert by_name["乙"] == dict(total=0, failed=0, completed=0, success_rate=None)
            first = await client.get(path + "?limit=2&task_type=image&status=failed")
            assert first.json()["has_more"] and "no-store" in first.headers["cache-control"]
            assert "private" not in first.text
            assert [r["id"] for r in first.json()["records"]] == ["img_2", "img_1"]
            second = await client.get(path + "?limit=2&offset=2&task_type=image")
            assert not second.json()["has_more"]
            assert [r["id"] for r in second.json()["records"]] == ["img_0"]
            st.update("img_0", status="completed", recover_state="recovered")
            assert (await client.get(path + "?status=completed&task_type=image")).json()["records"][0]["id"] == "img_0"
            pool.delete_account("新名")
            (pool.accounts_dir / "新名").mkdir()
            pool.ensure_account("新名")
            assert not (await client.get(path)).json()["records"]
    asyncio.run(check())


def test_pair_preserves_completed_first_segment_when_no_second_dispatch(tmp_path):
    st = TaskStore(str(tmp_path / "t.db"))
    st.enable_account_generations(identity)
    first = dict(account="A", conversation_id="first", started_at=100, outcome="completed")
    state = {"first": {"account": "A", "conversation_id": "first", "local_path": "first.mp4"}}
    create(st, "frame_error", status="failed", account="A", duration=30, error="获取尾帧失败",
           work_pair_state=json.dumps(state), attempt_history=json.dumps([first]))
    assert st.generation_totals()[1] == dict(total=1, completed=1, failed=0, success_rate=100)

    create(st, "late_first", status="failed", account="A", duration=30, recover_state="watching",
           work_pair_state=json.dumps({"pending": [{"account": "A", "conversation_id": "first"}]}),
           attempt_history=json.dumps([{**first, "outcome": "failed", "error": "超时"}]))
    assert st.generation_totals()[1]["total"] == 1
    st.update("late_first", attempt_history=json.dumps([{**first, "recovered": True}]),
              work_pair_state=json.dumps({**state, "pending": [], "segment": 2, "continuation_started": True}))
    st.update("late_first", status="failed", recover_state="gave_up", error="第二段无可用账号")
    assert st.generation_totals()[1] == dict(total=2, completed=2, failed=0, success_rate=100)
    assert sum(r["recovered"] for r in page(st)["records"]) == 1
    assert not any(r["error"] for r in page(st)["records"])
