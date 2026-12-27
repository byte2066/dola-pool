"""创作确认后只读取回。短暂受理提示不能被后来的普通对话抹掉。"""
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from dola_pool.generation import doubao_gen as g
from dola_pool.generation.doubao_threads import Delegation
from test_doubao_creator_route import after, expected, first_turn, flow
from test_doubao_receipts import card
from test_doubao_threads import bot, failure, recover


@pytest.fixture
def read(tmp_path, monkeypatch):
    monkeypatch.setattr(g.config, "DOUBAO_HANDOFF_SECONDS", 90)
    monkeypatch.setattr(g, "_media_duration", lambda _: 6)

    def poll(watch, snapshot, elapsed=200):
        echo_at = int(snapshot["messages"][-2]["create_time"])
        monkeypatch.setattr(g, "time", SimpleNamespace(time=lambda: echo_at + elapsed, sleep=lambda _: None))
        dp = flow(snapshot)
        result = recover(dp, tmp_path, monkeypatch, duration=6, ratio="9:16", reference_count=2, delegation=watch)
        assert dp.submits == 0 and not dp.replies
        assert len(dp.downloaded) == int(bool(result["local_path"]))
        return result

    return poll


def confirmed():
    watch = Delegation()
    watch.confirmed = True
    return watch


def promise():
    return bot(9, "好的，收到，马上按原方案生成。", agent="豆包", agent_intention="seed_main")


def observe_submission(read, original, reply):
    watch = confirmed()
    accepted = after(original, bot(8, "视频生成已提交。", agent="Agent-Creation"), reply)
    result = read(watch, accepted, elapsed=18)
    assert result["status"] == "pending" and not result["final"]
    receipt = watch.receipt.report
    assert receipt["confirmed"] and not receipt["delegated"]
    assert not receipt["has_video"] and not receipt["tool"] and not receipt["model"]
    assert receipt["binding"] == "pending"
    return watch


@pytest.mark.parametrize("reply", ["确认生成", expected()], ids=["short", "specs"])
@pytest.mark.parametrize("restart", [False, True], ids=["live", "restored"])
def test_direct_acceptance_survives_missing_notice_until_late_video(read, reply, restart):
    original = first_turn()
    watch = observe_submission(read, original, reply)
    if restart:
        saved = json.loads(json.dumps(watch.receipt.report))
        watch = Delegation()
        watch.receipt.restore(saved)
        watch.confirmed = saved["confirmed"]

    waiting = read(watch, after(original, promise(), reply))
    assert waiting["status"] == "pending" and not waiting["final"]
    assert not waiting["local_path"] and not watch.receipt.report["delegated"]

    video = card("ref0", "ref1")
    video["ext"]["agent_name"] = "Agent-Creation"
    result = read(watch, after(original, video, reply), elapsed=360)
    assert result["status"] == "succeeded" and result["local_path"]
    assert result["doubao_receipt"]["binding"] == "verified" and not result["validation_error"]


@pytest.mark.parametrize("prior_notice", [False, True], ids=["promise-only", "older-section"])
def test_plain_promise_without_current_acceptance_still_expires(read, prior_notice):
    watch = confirmed()
    snapshot = after(first_turn(), promise())
    early = deepcopy(snapshot)
    if prior_notice:
        old = bot(0, "视频生成已提交。", agent="Agent-Creation")
        old.update(section_id="s0", conversation_id="conv1")
        early["messages"].insert(0, old)
    assert read(watch, early, elapsed=18)["status"] == "pending"
    result = read(watch, snapshot)
    assert result["status"] == "acceptance_unconfirmed" and result["final"]
    assert not watch.receipt.report.get("direct_accepted")


def test_explicit_tool_failure_still_ends_accepted_order(read):
    original = first_turn()
    watch = observe_submission(read, original, expected())
    rejected = failure()
    rejected["ext"]["agent_name"] = "Agent-Creation"
    result = read(watch, after(original, rejected))
    assert result["status"] == "failed" and result["final"] and not result["local_path"]
    assert "710092006" in result["detail"]


@pytest.mark.parametrize("text,retained", [
    ("视频生成已提交，请确认接收提醒。", True),
    ("尚未收到“视频生成已提交”的回执。", False),
    ("本次视频生成已提交失败。", False),
    ("视频生成已提交，是否确认同意协议？", False),
])
def test_notice_must_be_affirmative(read, text, retained):
    watch = confirmed()
    read(watch, after(first_turn(), bot(8, text, agent="Agent-Creation")), elapsed=18)
    assert bool(watch.receipt.report.get("direct_accepted")) == retained


@pytest.mark.parametrize("late,expected", [(False, "gave_up"), (True, "recovered")])
def test_one_last_read_for_unconfirmed_order(tmp_path, monkeypatch, late, expected):
    from test_auto_recover import FakePool, _server, _run
    from dola_pool.generation.doubao_receipts import FAST_ID

    empty = dict(status="acceptance_unconfirmed", final=True, conversation_id="conv1")
    ok = dict(status="succeeded", local_path=str(tmp_path / "dl" / "recovered.mp4"), final=False)
    pool = FakePool([empty, ok if late else empty, ok])
    server = _server(tmp_path, monkeypatch, pool)
    server.store.update("video_t1", model=FAST_ID, reference_count=2, execution_mode="chat",
                        recover_state="watching", recover_until=server.time.time()+600,
                        attempt_history=json.dumps([dict(account="acc1", conversation_id="conv1")]))
    _run(server._recover_loop("video_t1", confirmed()))
    assert server.store.get("video_t1")["recover_state"] == expected
    assert pool.calls == 2 and len(pool.claimed) == int(late)


@pytest.mark.parametrize("outcome", ["manual", "late_video", "switched"])
def test_delayed_reply_cannot_overwrite_manual_recovery_or_new_conversation(tmp_path, monkeypatch, outcome):
    from test_auto_recover import FakePool, _server, _run
    from dola_pool.generation.doubao_receipts import FAST_ID
    from unittest.mock import AsyncMock

    pool = FakePool([])
    server = _server(tmp_path, monkeypatch, pool)
    server.store.update("video_t1", model=FAST_ID, reference_count=2, execution_mode="chat",
                        recover_state="watching", recover_until=server.time.time()+600)
    apply = AsyncMock()
    monkeypatch.setattr(server, "_apply_recovered_delivery", apply)
    calls = []

    async def read_once(row, watch):
        calls.append(row["conversation_id"])
        if len(calls) == 2:
            if outcome == "switched":
                server.store.update("video_t1", conversation_id="other", error="changed")
            else:
                server.store.update("video_t1", status="completed", recover_state="recovered",
                                    video_url="local/existing", error="")
            if outcome == "late_video":
                return dict(status="succeeded", local_path="local/late")
        return dict(status="acceptance_unconfirmed", final=True, conversation_id="conv1")

    monkeypatch.setattr(server, "_read_chat_video", read_once)
    _run(server._recover_loop("video_t1", confirmed()))
    row = server.store.get("video_t1")
    assert calls == ["conv1", "conv1"] and not pool.claimed
    apply.assert_not_awaited()
    if outcome == "switched":
        assert (row["conversation_id"], row["recover_state"], row["error"]) == ("other", "watching", "changed")
    else:
        assert (row["status"], row["recover_state"], row["error"]) == ("completed", "recovered", "")
        assert row["video_url"] == "local/existing"
