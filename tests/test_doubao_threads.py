"""普通会话委派后台视频任务，按 48c41d157b 的消息形状离线回放。"""
import json
from types import SimpleNamespace

import pytest

from dola_pool.dialogue import dola_responder, upstream_error
from dola_pool.dialogue.generation_errors import UpstreamReplyError, UpstreamGenerationFailed
from dola_pool.generation import doubao_gen as g
from test_doubao import _FakeDP, _gen, _pool, _run

FAST = "doubao-seedance-2.0-fast"
SUBMITTED = "已按确认方案提交生成：Seedance 2.0 Fast，13 秒，9:16，720p。视频正在后台制作。"


def bot(index, text="", *, agent="Agent-GeneralTask", blocks=(), tools=(), **ext):
    return {"message_id": f"m{index}", "index_in_conv": index, "user_type": 2,
            "ext": {"agent_name": agent, "is_finish": "1", "ai_creation_tool_list": json.dumps(tools), **ext},
            "content_block": [{"content": block, "is_finish": True}
                              for block in [*blocks, {"text_block": {"text": text}}]]}


def parent(status=4, thread="thread-A", text=SUBMITTED, **ext):
    return bot(13, text, blocks=[{"complex_task_block": {"thread_id": thread, "status": status}}], **ext)


def video(index=17, vid="v0abc", *, model_only=False, **extra):
    vm = json.dumps({"video_id": vid, "video_duration": 13.057})
    extra.setdefault("req_key", "seedance_v20_fast_flow")
    creation = {"video": {"video_model": vm, **({} if model_only else {"vid": vid})}}
    return bot(index, "视频已生成", blocks=[{"rich_media_layout_block": {"media": [{"creation": creation}]}}],
               tools=[dict(tool_name="image_to_video", status=4, file_type="video", **extra)])


def failure(code="710092006"):
    return bot(17, "生成的视频可能涉及版权限制，请更换输入内容后重试",
               tools=[dict(status=5, tool_name="image_to_video", fail_code=code, file_type="video")])


def chain(*messages):
    return {"status_code": 0, "messages": list(messages)}


def stray():
    return bot(19, "请确认生成视频。模型：Seedance 2.0 Mini，时长 13 秒，比例 9:16", agent="豆包")


class Delegated(_FakeDP):
    def __init__(self, mains, threads):
        super().__init__([])
        self.mains, self.threads = list(mains), list(threads)
        self.reads, self.submits, self.thread_reads = 0, 0, []

    @staticmethod
    def next_response(items):
        item = items.pop(0) if len(items) > 1 else items[0]
        if isinstance(item, Exception):
            raise item
        return item

    def fetch_single_chain(self, *args, **kw):
        self.reads += 1
        if self.reads > 14:
            pytest.fail("不应空等到超时")
        return self.next_response(self.mains)

    def submit_chat_completion(self, *args, **kw):
        self.submits += 1
        assert not kw.get("conversation_id"), "委派后不得回复或再次确认"
        return super().submit_chat_completion(*args, **kw)

    def dola_api_post_json(self, session, ctx, endpoint, body, **kw):
        if endpoint != "/im/chain/thread_message":
            return super().dola_api_post_json(session, ctx, endpoint, body, **kw)
        assert body["cmd"] == 3102 and kw["referer"].endswith("/chat/conv1")
        self.thread_reads.append(body["uplink_body"]["pull_thread_message_chain_uplink_body"]["thread_id"])
        return self.next_response(self.threads)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(g, "_load_state", lambda *_: {})
    monkeypatch.setattr(dola_responder, "ai_first", lambda: True)
    monkeypatch.setattr(dola_responder, "enabled", lambda: True)
    async def no_ai(*a, **kw):
        pytest.fail("已委派不能请求代答")
    monkeypatch.setattr(dola_responder.DialogueResponder, "decide", no_ai)


def generate(dp, tmp_path, monkeypatch, **kw):
    return _gen(monkeypatch, tmp_path, dp, model=FAST, duration=13, ratio="9:16", **kw)


def recover(dp, tmp_path, monkeypatch, **kw):
    monkeypatch.setattr(g, "_site", lambda: dp)
    monkeypatch.setattr(g, "_load_state", lambda *_: {})
    monkeypatch.setattr(g, "_session", lambda *_: (SimpleNamespace(close=lambda: None), {}, {}))
    return g.fetch_conversation_video(tmp_path/"state", "conv1", expected_model=FAST, output_dir=tmp_path, **kw)


def test_delegate_survives_transient_thread_and_parent_gaps(tmp_path, monkeypatch):
    dp = Delegated([chain(parent()), chain(stray()), chain()],
                   [OSError("temporary"), {"status_code": 503}, chain(video(model_only=True))])
    res = generate(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and dp.thread_reads == ["thread-A"] * 3
    assert res["local_path"] and len(dp.downloaded) == 1


def test_new_delegation_between_decision_and_send_is_sticky(tmp_path, monkeypatch):
    asking = bot(3, "请确认生成视频", agent="Agent-Creation")
    dp = Delegated([chain(asking), chain(parent()), chain(stray())], [chain(video())])
    assert generate(dp, tmp_path, monkeypatch)["local_path"]
    assert dp.submits == 1 and dp.thread_reads


def test_main_and_thread_same_video_download_only_once(tmp_path, monkeypatch):
    dp = Delegated([chain(parent(2), stray(), video(23))], [chain(video())])
    result = recover(dp, tmp_path, monkeypatch)
    assert result["status"] == "succeeded" and len(dp.downloaded) == 1 and dp.submits == 0
    assert result["doubao_download_vid"] == "v0abc"


@pytest.mark.parametrize("response", [chain(), TimeoutError(), {"status_code": 401},
                                      chain(dict(video(), thread_id="wrong"))])
def test_pending_delegation_overrides_plain_confirmation(tmp_path, monkeypatch, response):
    dp = Delegated([chain(parent(), stray())], [response])
    result = recover(dp, tmp_path, monkeypatch)
    assert not result["final"] and result["status"] == "pending"
    assert dp.thread_reads == ["thread-A"] and not dp.submits and not dp.downloaded


def test_no_id_never_confirms_and_rich_card_still_delivers(tmp_path, monkeypatch):
    task = parent(thread="", text="")
    dp = Delegated([chain(task, stray()), chain(video(23))], [])
    assert generate(dp, tmp_path, monkeypatch)["local_path"]
    assert dp.submits == 1 and not dp.thread_reads


def test_failed_child_preserves_code_without_switch(tmp_path, monkeypatch):
    dp = Delegated([chain(parent(), stray())], [chain(failure())])
    with pytest.raises(UpstreamGenerationFailed) as err:
        generate(dp, tmp_path, monkeypatch)
    assert not err.value.allow_account_retry and err.value.generation_started and dp.submits == 1
    assert upstream_error.failure_fields(err.value)["failure_code"] == "710092006"
    assert len(dp.thread_reads) == 2
    result = recover(dp, tmp_path, monkeypatch)
    assert result["final"] and result["failure_code"] == "710092006"
    assert "生成结果审核" in result["detail"]


def test_delegated_model_and_reference_still_verified(tmp_path, monkeypatch):
    dp = Delegated([chain(parent())], [chain(video(req_key="", tool_name_list=["image_search"]))])
    dp.mains[0]["messages"][0]["ext"]["commerce_model_data_v1"] = json.dumps({
        "tracking_params": {"model_keys": ["seedance_2_0_mini"]}})
    result = recover(dp, tmp_path, monkeypatch, reference_count=4)
    assert "image_search" in result["validation_error"] and "Mini" in result["validation_error"]


def test_conflicting_results_never_pick_arbitrary_video(tmp_path, monkeypatch):
    dp = Delegated([chain(parent(2), video(23, "another"))], [chain(video())])
    with pytest.raises(UpstreamReplyError) as failure:
        generate(dp, tmp_path, monkeypatch)
    assert not failure.value.allow_account_retry and not dp.downloaded and dp.submits == 1
    result = recover(dp, tmp_path, monkeypatch)
    assert result["final"] and not result["local_path"] and not dp.downloaded
    result = recover(dp, tmp_path, monkeypatch, expected_vid="v0abc")
    assert result["status"] == "succeeded" and len(dp.downloaded) == 1


@pytest.mark.parametrize("resume", [False, True])
def test_poll_after_restart_preserves_delegation_and_claims_once(tmp_path, monkeypatch, resume):
    import asyncio
    import time
    from test_auto_recover import _server
    dp = Delegated([chain(parent()), chain(stray())], [TimeoutError(), chain(video())])
    _, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=("db1",))
    pool.set_source("db1", "cookie")
    server = _server(tmp_path, monkeypatch, pool)
    monkeypatch.setattr(g.config, "PURE_API_ENABLED", True)
    monkeypatch.setattr(g.config, "RESUME_POLL_SECONDS", 1)
    monkeypatch.setattr(g, "_site", lambda: dp)
    monkeypatch.setattr(g, "_session", lambda *_: (SimpleNamespace(close=lambda: None), {}, {}))
    monkeypatch.setattr(g, "_media_duration", lambda _: 13.05)
    monkeypatch.setattr(pool, "_proxy_url_for", lambda _: "")
    server.store.update("video_t1", model=FAST, duration=13, account="db1", execution_mode="chat",
                        queue_note="处理中", recover_state="watching", recover_until=time.time()+15)
    async def run():
        if resume:
            await server._resume_pure_conversation(server.store.get("video_t1"))
        else:
            await asyncio.gather(server._recover_loop("video_t1"), server._recover_loop("video_t1"))
        await server._recover_loop("video_t1")
    _run(asyncio.wait_for(run(), 6))
    row = server.store.get("video_t1")
    assert row["status"] == "completed" and row["recover_state"] == "recovered"
    assert row["validation_status"] == "passed" and not row["error"] and not row["queue_note"]
    assert row["conversation_id"] == "conv1" and row["account"] == "db1"
    assert row["quota_claim_state"] == "completed" and pool.used_today("db1") == pool._duration_cost(FAST, 13)
    assert dp.thread_reads == ["thread-A", "thread-A"] and dp.submits == 0 and len(dp.downloaded) == 1


def test_quota_failure_of_delegated_video_cannot_trigger_another_account(tmp_path, monkeypatch):
    _, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=("db1","db2"))
    for name in pool.accounts:
        pool.set_source(name, "cookie")
    monkeypatch.setattr(g.config, "PURE_API_ENABLED", True)
    monkeypatch.setattr(pool, "_proxy_url_for", lambda _: "")
    dp = Delegated([chain(parent())], [chain(bot(17, "额度不足，是否继续？",
                    tools=[dict(status=5, tool_name="image_to_video", failure_reason="cta_limit")]))])
    monkeypatch.setattr(g, "_site", lambda: dp)
    monkeypatch.setattr(g, "_session", lambda *_: (SimpleNamespace(close=lambda: None), {}, {}))
    with pytest.raises(UpstreamReplyError, match="额度不足") as error:
        _run(pool.generate_video("test", "9:16", 13, FAST, max_attempts=3, execution_mode="chat"))
    assert not error.value.allow_account_retry and dp.submits == 1 and not dp.replies
    assert pool.used_today("db1") == pool.used_today("db2") == 0
    assert pool._meta("db1")["rate_limited_until"] > g.time.time()
    assert not pool._meta("db2")["rate_limited_until"]


@pytest.mark.parametrize("delegated,old,locked", [(True, False, True), (False, False, True), (True, True, False)])
def test_recovered_quota_locks_only_current_period_without_replay(tmp_path, monkeypatch, delegated, old, locked):
    from test_auto_recover import _server
    _, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=("db1",))
    server = _server(tmp_path, monkeypatch, pool)
    pool.set_source("db1", "cookie")
    monkeypatch.setattr(g.config, "PURE_API_ENABLED", True)
    monkeypatch.setattr(pool, "_proxy_url_for", lambda _: "")
    failure = bot(22, "今日视频生成免费额度已用完。开通订阅畅享更多额度。",
                  agent="Agent-GeneralTask" if delegated else "Agent-Creation",
                  tools=[dict(status=5, tool_name="video_generation")] if delegated else [])
    at = g.time.time() - (172800 if old else 0)
    failure["create_time"] = str(int(at * 1000))
    dp = Delegated([chain(parent() if delegated else failure)], [chain(failure)])
    monkeypatch.setattr(g, "_site", lambda: dp)
    monkeypatch.setattr(g, "_session", lambda *_: (SimpleNamespace(close=lambda: None), {}, {}))
    server.store.update("video_t1", model=FAST, duration=13, account="db1", execution_mode="chat",
                        started_at=at, recover_state="watching", recover_until=g.time.time() + 30)
    _run(server._recover_loop("video_t1"))
    assert bool(pool._meta("db1")["rate_limited_until"]) == locked
    assert not pool.used_today("db1") and dp.submits == 0
    assert server.store.get("video_t1")["recover_state"] == "gave_up"


@pytest.mark.parametrize("text", ["视频生成失败：本次生成等待超时，未返回可用视频地址或可消费句柄；按要求不重试。",
                                 "视频生成失败：本次生成等待超时，并非额度不足。",
                                 "本次生成等待超时。如果额度不足，请升级套餐。",
                                 "今日视频生成免费额度已用完，本次将消耗付费额度。是否继续生成？"])
def test_terminal_delegated_timeout_or_paid_offer_is_not_a_quota_lock(tmp_path, monkeypatch, text):
    failed = bot(22, text, blocks=[{"generic_tool_block": {"status": 4, "title": "已生成视频"}}],
                 tools=[dict(status=5, tool_name="video_generation", failure_reason="tool_failed")])
    dp = Delegated([chain(parent())], [chain(failed)])
    result = recover(dp, tmp_path, monkeypatch)
    assert result["final"] and not result.get("doubao_quota_blocked")
    assert not result["local_path"] and not dp.submits


def test_thread_quota_text_without_card_stops_and_locks_but_plain_chat_does_not(tmp_path, monkeypatch):
    _, pool = _pool(tmp_path, monkeypatch, dola=())
    for name in pool.accounts:
        pool.set_source(name, "cookie")
    text = "今日视频生成免费额度已用完。开通订阅畅享更多额度。"
    dp = Delegated([chain(parent(), bot(23, text, agent="豆包"))], [chain(), chain(bot(22, text))])
    monkeypatch.setattr(g.time, "sleep", lambda *_: None)
    monkeypatch.setattr(g.config, "PURE_API_ENABLED", True)
    monkeypatch.setattr(pool, "_proxy_url_for", lambda _: "")
    monkeypatch.setattr(g, "_site", lambda: dp)
    monkeypatch.setattr(g, "_session", lambda *_: (SimpleNamespace(close=lambda: None), {}, {}))
    with pytest.raises(UpstreamReplyError, match="免费额度已用完") as err:
        _run(pool.generate_video("test", "9:16", 13, FAST, max_attempts=3, execution_mode="chat"))
    assert not err.value.allow_account_retry and dp.submits == 1 and not dp.replies
    assert len(dp.thread_reads) == 2 and pool._meta("db1")["rate_limited_until"] > g.time.time()
    result = recover(dp, tmp_path, monkeypatch)
    assert result["final"] and result["doubao_quota_blocked"] and dp.submits == 1


def test_general_task_submitted_before_thread_id_blocks_followups(tmp_path, monkeypatch):
    dp = Delegated([chain(bot(13, SUBMITTED), stray()), chain(parent())], [chain(video())])
    assert generate(dp, tmp_path, monkeypatch)["delegated_video"]
    assert dp.submits == 1 and dp.thread_reads == ["thread-A"]


def test_main_reference_warning_survives_sparse_duplicate(tmp_path, monkeypatch):
    dp = Delegated([chain(parent(), video(23, tool_name_list=["image_search"]))], [chain(video())])
    result = recover(dp, tmp_path, monkeypatch, reference_count=4)
    assert "image_search" in result["validation_error"] and len(dp.downloaded) == 1


def test_timeout_keeps_thread_and_model_for_background_poll(tmp_path, monkeypatch):
    delegated = parent(commerce_model_data_v1={"tracking_params": {"model_keys": ["seedance_2_0_mini"]}})
    dp = Delegated([chain(delegated), chain(stray())], [chain(), chain(video(req_key=""))])
    monkeypatch.setattr(g, "time", SimpleNamespace(time=lambda: 200. if dp.thread_reads else 100., sleep=None))
    with pytest.raises(TimeoutError) as error:
        generate(dp, tmp_path, monkeypatch, timeout=10)
    result = recover(dp, tmp_path, monkeypatch, delegation=error.value.delegation)
    assert "Mini" in result["validation_error"] and dp.submits == 1 and len(dp.thread_reads) == 2


def test_only_returns_requested_video_in_link_only(tmp_path, monkeypatch):
    dp = Delegated([chain(parent(), video(23, "another"))], [chain(video())])
    def link(dp, session, ctx, conv, vid, duration, vm, validation_error, **kw):
        assert vid == json.loads(vm)["video_id"] == "v0abc"
        return {"delivery": "link", "doubao_download_vid": vid}
    monkeypatch.setattr(g, "_deliver_link_only", link)
    result = recover(dp, tmp_path, monkeypatch, expected_vid="v0abc", delivery_policy="link_only")
    assert result["delivery"] == "link" and not dp.downloaded and dp.submits == 0


def test_delegated_video_processing_error_cannot_trigger_another_account(tmp_path, monkeypatch):
    _, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=("db1", "db2"))
    for name in pool.accounts:
        pool.set_source(name, "cookie")
    monkeypatch.setattr(g.config, "PURE_API_ENABLED", True)
    monkeypatch.setattr(pool, "_proxy_url_for", lambda _: "")
    dp = Delegated([chain(parent())], [chain(video())])
    monkeypatch.setattr(g, "_site", lambda: dp)
    monkeypatch.setattr(g, "_session", lambda *_: (SimpleNamespace(close=lambda: None), {}, {}))
    monkeypatch.setattr(g, "_media_duration", lambda _: 13.05)
    monkeypatch.setattr(g.config, "DOWNLOAD_DIR", tmp_path)
    async def bad_media(result):
        raise OSError("transcode")
    monkeypatch.setattr(pool, "_web_playable", bad_media)
    with pytest.raises(UpstreamReplyError, match="原片处理失败") as error:
        _run(pool.generate_video("test", "9:16", 13, FAST, max_attempts=3, execution_mode="chat"))
    assert not error.value.allow_account_retry and dp.submits == 1 and len(dp.downloaded) == 1


def test_same_message_id_in_different_threads_preserves_tool_evidence(tmp_path, monkeypatch):
    dp = Delegated([chain(parent(), video(17, tool_name_list=["image_search"]))], [chain(video(17))])
    result = recover(dp, tmp_path, monkeypatch, reference_count=4)
    assert "image_search" in result["validation_error"] and len(dp.downloaded) == 1


def test_restart_after_live_charge_before_task_update_is_idempotent(tmp_path, monkeypatch):
    import asyncio
    from test_auto_recover import _server
    dp = Delegated([chain(parent())], [chain(video())])
    _, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=("db1",))
    pool.set_source("db1", "cookie")
    server = _server(tmp_path, monkeypatch, pool)
    monkeypatch.setattr(g.config, "PURE_API_ENABLED", True)
    monkeypatch.setattr(g, "_site", lambda: dp)
    monkeypatch.setattr(g, "_session", lambda *_: (SimpleNamespace(close=lambda: None), {}, {}))
    monkeypatch.setattr(g, "_media_duration", lambda _: 13.05)
    monkeypatch.setattr(pool, "_proxy_url_for", lambda _: "")
    server.store.update("video_t1", status="queued", model=FAST, duration=13, execution_mode="chat",
                        requested_mode="chat", account=None, conversation_id=None)
    cost = pool._duration_cost(FAST, 13)
    async def interrupt_after_claim(*a, **kw):
        assert pool.used_today("db1") == cost
        raise asyncio.CancelledError
    async def run():
        with monkeypatch.context() as m:
            m.setattr(server, "_completion_fields", interrupt_after_claim)
            with pytest.raises(asyncio.CancelledError):
                await server._run_task("video_t1", FAST, "p", "9:16", 13, [], {})
        row = server.store.get("video_t1")
        assert row["status"] == "queued" and row["conversation_id"] == "conv1" and not row["quota_claimed"]
        await server._resume_task(row)
    _run(asyncio.wait_for(run(), 8))
    row = server.store.get("video_t1")
    assert row["status"] == "completed" and row["quota_claim_state"] == "completed"
    assert dp.submits == 1 and pool.used_today("db1") == cost
    assert pool._conn.execute("SELECT count(*) FROM quota_claims WHERE task_id='video_t1'").fetchone()[0] == 1
