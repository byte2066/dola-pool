"""原会话交接失败的离线回放。所有写入均指向临时任务库。"""
import asyncio
import json
import os
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from dola_pool.generation import video_trace as trace
from test_doubao_handoff import approved, replay, semantic
from test_doubao_public_dplus import admin, api, finish, offline, upstream, wait_recovery
from test_doubao_reliability import creator_and_chat, g
from test_task_ui_regressions import _run_list_script


def test_plain_after_creator_has_distinct_failure_and_read_only_evidence(api, monkeypatch, tmp_path):
    api.pool.set_source("db1", "cookie")
    api.pool.set_source("db2", "cookie")
    captures = {}
    monkeypatch.setattr(trace, "_enqueue", lambda path, rows: captures.update({path: rows}))
    monkeypatch.setattr(g.config, "DOUBAO_FAST_DPLUS", False)
    monkeypatch.setattr(g.config, "RECOVER_TIMEOUT_SECONDS", 60)
    monkeypatch.setattr(g.config, "RECOVER_INTERVAL_SECONDS", 1)  # 在 5 秒测试上限内走完一次延迟复查
    monkeypatch.setattr(g.config, "DOUBAO_HANDOFF_SECONDS", 90)
    dp = upstream(monkeypatch, direct=True)
    offer, chat = creator_and_chat("收到，现在按照确认好的设定开始生成。私人台词 https://private.invalid")
    chat["messages"][-2]["create_time"] = str(int(time.time()) - 100)
    dp.mains = [offer, offer, chat]
    row = asyncio.run(wait_recovery(api))
    assert row["recover_state"] == "gave_up" and row["status"] == "failed"
    assert dp.submits == 1 and dp.replies == ["确认生成"] and not dp.downloaded
    attempt, = json.loads(row["attempt_history"])
    events = trace.path(api.store, attempt, "events")
    assert tmp_path in events.parents and events.stat().st_mode & 0o077 == 0
    raw = events.read_text()
    assert not any(s in raw for s in ["私人台词", "private.invalid", "湖面与帆船", "护士", "conv1", "db1", "ref0"])
    rows = json.loads(raw)["events"]
    assert [r["ability"] for r in rows if r["stage"] == "请求构造"] == [17, None]
    assert [r["ack"] for r in rows if r["stage"] == "请求返回"][-1]
    assert any(r.get("status") == "plain_after_creator" for r in rows)
    assert any(r.get("expired") for r in rows)
    assert len(captures) == 2
    for kind, status in (("failure", "failed"), ("recovery", "acceptance_unconfirmed")):
        snapshot = captures[trace.path(api.store, attempt, kind)]
        assert snapshot[-1]["status"] == status
        turns = next(r["turns"] for r in reversed(snapshot) if r.get("turns"))
        assert turns[-3]["role"] == "Agent-Creation" and turns[-2]["short_confirm"]
        assert turns[-1]["seed_main"] and not turns[-1]["tools"] and not turns[-1]["videos"]
        assert "seed_main" in trace._page(snapshot, "test")
    result = asyncio.run(api.admin_video_diagnostics(row["id"], 0, "events", "admin"))
    assert result.path == events and "no-store" in result.headers["cache-control"]
    for index, kind in ((-1, "events"), (1, "events"), (0, "../events")):
        with pytest.raises(HTTPException) as err:
            asyncio.run(api.admin_video_diagnostics(row["id"], index, kind, "admin"))
        assert err.value.status_code == 404
    monkeypatch.setattr(api, "_admin_auth", lambda _: (_ for _ in ()).throw(HTTPException(403)))
    with pytest.raises(HTTPException) as err:
        asyncio.run(api.admin_video_diagnostics(row["id"], 0, "events", "employee"))
    assert err.value.status_code == 403
    assert "video_trace" not in asyncio.run(api.get_video(row["id"], None)).model_dump_json()


@pytest.mark.parametrize("broken", [True, False])
def test_trace_cannot_change_request_or_result(api, monkeypatch, broken):
    if broken:
        def fail(*args):
            raise OSError("disk offline")
        monkeypatch.setattr(trace, "_write", fail)
    dp = upstream(monkeypatch)
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and dp.submits == len(dp.replies) == 1
    assert dp.reply_payloads[0]["chat_ability"]["ability_type"] == 3
    assert "video_trace" not in public.model_dump_json()
    attempt, = json.loads(row["attempt_history"])
    path = trace.path(api.store, attempt, "events")
    events = json.loads(path.read_bytes())["events"]
    if broken:
        assert events == []  # 初始化建立空文件，异常时不覆盖已有内容
    else:
        assert events[-1]["status"] == "completed"
    trace.remove(api.store, [attempt])
    assert not path.exists()


def test_trace_isolation_limit_and_expiry(tmp_path):
    store = SimpleNamespace(db_path=tmp_path / "tasks.db")
    attempts = [{}, {}]

    async def submit(index):
        with trace.scope():
            trace.begin(store, attempts[index])
            for seq in range(90):
                await asyncio.to_thread(trace.record, "poll", index=index, seq=seq)

    async def run():
        await asyncio.gather(submit(0), submit(1))
    asyncio.run(run())
    paths = [trace.path(store, a, "events") for a in attempts]
    for index, path in enumerate(paths):
        doc = json.loads(path.read_bytes())
        assert doc["omitted"] == 10
        assert {item["index"] for item in doc["events"]} == {index}
        assert [doc["events"][i]["seq"] for i in (0, -1)] == [0, 89]
    os.utime(paths[0], (1, 1))
    trace.prune(store)
    assert not paths[0].exists() and paths[1].exists()
    assert not trace.path(store, {"video_trace": "../tasks"}, "events")


def test_admin_downloads_only_for_attempts_with_diagnostics():
    _run_list_script(r"""
const t={id:'video_x',status:'failed',recover_state:'gave_up',attempt_history:JSON.stringify([
  {outcome:'completed'}, {outcome:'failed',video_trace:'internal'}])};
const detail=taskDetailContent(t);
for (const kind of ['failure','events','recovery'])
  assert.ok(detail.includes("viewVideoTrace(1,'"+kind+"')"));
assert.doesNotMatch(detail,/internal|viewVideoTrace\(0/);
assert.doesNotMatch(taskRow(t),/viewVideoTrace/);
""")


def test_late_worker_cannot_reopen_deleted_or_closed_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(trace, "_enqueue", lambda *_: None)
    store = SimpleNamespace(db_path=tmp_path / "tasks.db")
    attempt = {"outcome": "running"}
    with trace.scope():
        trace.begin(store, attempt)
        path = trace.path(store, attempt, "events")
        trace.record("轮询")
        attempt["outcome"] = "failed"
        trace.finish(store, attempt, "failed")
        trace.record("迟到")
        with trace.scope(store, attempt):
            trace.record("后台")
            assert [r["stage"] for r in json.loads(path.read_bytes())["events"]] == ["轮询", "生成尝试结束", "后台"]
            trace.remove(store, [attempt])
            trace.record("迟到")
            assert not path.exists()


def test_low_disk_drops_screenshot_before_logs(tmp_path, monkeypatch):
    store = SimpleNamespace(db_path=tmp_path / "tasks.db")
    attempt = {}
    free = SimpleNamespace(free=trace._SCREEN_RESERVE - 1)
    monkeypatch.setattr(trace.shutil, "disk_usage", lambda _: free)
    monkeypatch.setattr(trace._renderer, "submit", lambda *_: pytest.fail("低磁盘不得启动浏览器"))
    with trace.scope():
        trace.begin(store, attempt)
        trace.finish(store, attempt, "failed")
        path = trace.path(store, attempt, "events")
        assert json.loads(path.read_bytes())["events"][-1]["status"] == "low_disk"
        before = path.read_bytes()
        free.free = trace._LOG_RESERVE - 1
        trace.record("poll")
        other = {}
        trace.begin(store, other)
        assert not other and path.read_bytes() == before


def test_followup_observed_once_without_rewriting_payload(api, monkeypatch, approved):
    dp = replay(monkeypatch)
    row, public = asyncio.run(finish(api))
    attempt, = json.loads(row["attempt_history"])
    events = json.loads(trace.path(api.store, attempt, "events").read_bytes())["events"]
    assert public.status == "completed" and dp.submits == 1 and len(dp.replies) == 2
    assert [e["request"] for e in events if e["stage"] == "请求返回"] == ["视频提交", "视频确认", "补充确认"]
    assert [e["ability"] for e in events if e["stage"] == "请求构造"] == [3, 3, 3]


def test_invalid_ratio_and_session_error_never_recorded_as_text(tmp_path, monkeypatch):
    store = SimpleNamespace(db_path=tmp_path / "tasks.db")
    attempt = {}
    with trace.scope():
        trace.begin(store, attempt)
        def fail(*args):
            raise ValueError("secret cookie")
        monkeypatch.setattr(g, "_session", fail)
        with pytest.raises(ValueError):
            g.generate_doubao_video(account="private", prompt="private", cookie_state_path="private",
                                    ratio="https://private", duration=6, model="doubao-seedance-2.0-fast")
        raw = trace.path(store, attempt, "events").read_text()
        assert "secret" not in raw and "private" not in raw and "ValueError" in raw
