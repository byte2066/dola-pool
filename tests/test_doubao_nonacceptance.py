"""带图直提、未受理与迟到成片。用临时库及协议桩，不请求真实生成。"""
import asyncio
import copy
import json

import pytest

from dola_pool.dialogue import upstream_error
from dola_pool.generation import content_guard, doubao_gen as gen, doubao_receipts as receipts
from test_doubao_creator_route import after, expected, first_turn, flow
from test_doubao_general_confirmation import offline, run
from test_doubao_public_dplus import admin, api, finish, upstream, wait_recovery
from test_doubao_receipts import card
from test_doubao_threads import bot, chain, recover

DECLINED = "很抱歉，我当前**无法直接调用 Seedance 2.0 Fast 视频生成工具**。需要我帮你准备提示词吗？"
UNAVAILABLE = "很抱歉，当前环境暂不支持直接调用Seedance 2.0 Fast视频生成工具完成该条视频的渲染输出。"


def decline(first, text=DECLINED, reply=None):
    message = bot(8, text, agent="豆包", finish_reason_chat="succeed:completion",
                  commerce_model_data_v1=json.dumps(dict(items=[dict(label="调用", value="豆包大模型")],
                                                         tracking_params=dict(model_keys=["seed_default"]))),
                  commerce_usage_data_v1=json.dumps(dict(items=[dict(label="本轮免费", value="")])))
    message["content_block"][0]["block_type"] = 10000
    return after(first, message, reply)


@pytest.mark.parametrize("wrong_duration", [True, False])
def test_local_rejection_before_confirmation_is_final(api, monkeypatch, wrong_duration):
    monkeypatch.setattr(gen.config, "DOUBAO_FAST_DPLUS", False)
    dp = upstream(monkeypatch, direct=True)
    offer = first_turn(4, 11)
    text = offer["messages"][-1]["content_block"][0]["content"]["text_block"]
    text["text"] = text["text"].replace("11 秒", "7 秒") if wrong_duration else "替换图3。" + text["text"]
    dp.mains = [offer]
    row, public = asyncio.run(finish(api, execution_mode="chat"))
    assert receipts.failure_stage(row) == "plan_blocked", (row["error"], receipts.latest(row))
    assert public.failure_stage == "generation_failed" and not public.failure_code
    assert not content_guard.confirmed(row) and not row["quota_claimed"]
    assert dp.submits == 1 and not dp.replies and not dp.downloaded
    # 删除结构化阻断记录，旧错误文字和普通方案码不能触发退款。
    history = receipts.history(row["attempt_history"])
    del history[0]["doubao_receipt"]["direct_stop"]
    assert receipts.failure_stage(dict(row, attempt_history=history)) not in upstream_error.TERMINAL_STAGES


def test_scene_change_preserves_binding(tmp_path, monkeypatch):
    first = first_turn(4, 11, "图1为主环境，远处森林替换为图4式黑雾缭绕状态。确认后我再开始生成视频。")
    result = after(first, card("ref0", "ref1", "ref2", "ref3"), expected(4, 11))
    dp = flow(first, first, result)
    response = run(dp, tmp_path, monkeypatch, count=4, duration=11)
    assert response["doubao_receipt"]["binding"] == "verified"
    assert dp.replies == [expected(4, 11)] and dp.submits == 1


@pytest.mark.parametrize("change", [
    "将图1替换为图4式画面", "替换为图4", "参考素材替换为图4式画面", "将远处森林替换为图5式黑雾",
    "远处森林替换为图4式黑雾并替换原图", "画面替换为图4式背景，改用图3", "画面替换为图4式背景，删除图2",
    "远处森林替换为图4式黑雾，随后联网搜图", "将第2张换成图4", "将参考图替换为图4式素材",
])
def test_style_change_does_not_allow_material_changes(change):
    assert receipts._offer_conflict(change, 4)


def test_refusal_requires_observation_and_audited_confirmation(api, monkeypatch):
    api.pool.set_source("db1", "cookie")
    api.pool.set_source("db2", "cookie")
    monkeypatch.setattr(gen.config, "DOUBAO_FAST_DPLUS", False)
    monkeypatch.setattr(gen.config, "RECOVER_TIMEOUT_SECONDS", 10800)
    monkeypatch.setattr(gen.config, "RECOVER_INTERVAL_SECONDS", 1)
    monkeypatch.setattr(gen.config, "DOUBAO_HANDOFF_SECONDS", 90)
    dp = upstream(monkeypatch, direct=True)
    dp.find_latest_message_index = dp._real.find_latest_message_index
    dp.find_latest_section_id = dp._real.find_latest_section_id
    first = first_turn(4, 11)
    end = decline(first, UNAVAILABLE, expected(4, 11))
    end["messages"][-1]["content_block"].insert(0, dict(
        block_type=10008, is_finish=True, content=dict(code_block=dict(tool_name="", type=1, code="参数建议"))))
    dp.mains = [first, first, end]
    # 只有时钟和回包是模拟的。走调度、取回、存库和公开查单。
    monkeypatch.setattr(gen.doubao_handoff, "DECLINE_WATCH_SECONDS", 1)
    row = asyncio.run(wait_recovery(api))
    assert dp.submits == len(dp.replies) == 1 and not dp.downloaded
    assert row["status"] == "failed" and not row["quota_claimed"]
    assert receipts.failure_stage(row) == "upstream_refused", (row["error"], receipts.latest(row))
    public = asyncio.run(api.get_video(row["id"], None))
    assert public.failure_stage == "generation_failed" and not public.failure_code
    assert not content_guard.confirmed(row)
    for changes in (dict(status="completed"), dict(status="processing"), dict(recover_state="watching"),
                    dict(account="other"), dict(conversation_id="other"), dict(quota_claimed=1),
                    dict(quota_claim_state="pending_reconcile"), dict(video_link="url"), dict(video_url="url"),
                    dict(doubao_download_vid="vid"), dict(storage_url="stored"), dict(attempt=2),
                    dict(upstream_error='{"ai_creation_tool_list":[{"status":2}]}')):
        assert receipts.failure_stage({**row, **changes}) not in upstream_error.TERMINAL_STAGES
    for changes in (dict(confirmed=False), dict(tool="image_to_video"), dict(model="Fast"), dict(has_video=True),
                    dict(delegated=True), dict(direct_activity=True), dict(direct_accepted=True),
                    dict(video_identity="seen"), dict(trial={"execution_at": 1})):
        history = receipts.history(row["attempt_history"])
        history[0]["doubao_receipt"].update(changes)
        assert receipts.failure_stage(dict(row, attempt_history=history)) not in upstream_error.TERMINAL_STAGES
    for requests in ([], [dict(stage="视频提交")], [dict(stage="视频确认", pending=True)]):
        history = receipts.history(row["attempt_history"])
        history[0]["requests"] = requests
        assert receipts.failure_stage(dict(row, attempt_history=history)) not in upstream_error.TERMINAL_STAGES


@pytest.mark.parametrize("late", [False, True])
def test_decline_watch_uses_fresh_reads_and_late_video_wins(tmp_path, monkeypatch, late):
    chat = decline(first_turn())
    dp = flow(chat)
    watch = gen.doubao_threads.Delegation()
    now = [100.]
    monkeypatch.setattr(gen, "monotonic", lambda: now[0])
    monkeypatch.setattr(gen.config, "DOUBAO_HANDOFF_SECONDS", 90)

    def read():
        dp.reads = 0
        result = recover(dp, tmp_path, monkeypatch, duration=6, ratio="9:16", reference_count=2, delegation=watch)
        assert dp.reads == 2
        return result

    for offset in (*range(0, 3600, 240), 3599):
        now[0] = 100 + offset
        assert read()["status"] == "pending"
        assert "direct_stop" not in watch.receipt.report
    now[0] += 2
    if late:
        dp.mains = [chat, chain(*chat["messages"], card("ref0", "ref1"))]
        assert read()["local_path"] and "direct_stop" not in watch.receipt.report
    else:
        assert read()["status"] == "tool_unavailable"
    assert not dp.submits and not dp.replies


@pytest.mark.parametrize("case", ["promise", "execution", "split", "short", "tool", "model", "missing", "newer",
                                  "restart", "gap"])
def test_conflicting_or_incomplete_handoff_never_releases(tmp_path, monkeypatch, case):
    first = first_turn()
    chat = decline(first)
    watch = gen.doubao_threads.Delegation()
    dp = flow(chat)
    now = [1.]
    monkeypatch.setattr(gen, "monotonic", lambda: now[0])

    def read():
        return recover(dp, tmp_path, monkeypatch, duration=6, ratio="9:16", reference_count=2, delegation=watch)

    assert not read()["final"]
    drift = copy.deepcopy(chat)
    last = drift["messages"][-1]
    if case == "promise":
        drift = decline(first, "好的，现在按确认好的方案生成。")
    elif case == "execution":
        drift = decline(first, UNAVAILABLE + "但视频已提交，正在后台生成。")
    elif case == "split":
        last["section_id"] = "other"
    elif case == "short":
        drift = decline(first, reply="确认生成")
    elif case == "tool":
        last["ext"]["ai_creation_tool_list"] = json.dumps([dict(status=2, tool_name="image_to_video")])
    elif case == "model":
        last["ext"]["commerce_model_data_v1"] = '{"tracking_params":{"model_keys":["seedance_2_0_fast"]}}'
    elif case == "missing":
        del last["ext"]["commerce_usage_data_v1"]
    elif case == "newer":
        last["message_id"] = "new"
    elif case == "restart":
        restored = gen.doubao_threads.Delegation()
        restored.receipt.restore(watch.receipt.report)
        watch = restored
    monkeypatch.setattr(gen.doubao_handoff, "DECLINE_WATCH_SECONDS", 120)
    now[0] += 3700 if case == "gap" else 121
    dp.mains = [drift, chat]
    assert read()["status"] != "tool_unavailable"
    assert not watch.receipt.report.get("direct_stop")
    assert not dp.submits and not dp.replies


@pytest.mark.parametrize("observed", [dict(has_video=True), dict(direct_activity=True), dict(tool="image_to_video")])
def test_stale_background_read_cannot_erase_manual_recovery_evidence(api, observed):
    api.store.create("job", receipts.FAST_ID, "湖面", "9:16", 11)
    original = dict(account="acc", conversation_id="conv", doubao_receipt=observed)
    api.store.update("job", status="failed", account="acc", conversation_id="conv",
                     execution_mode="chat", attempt_history=json.dumps([original]))
    api.store.record_doubao_receipt("job", "acc", "conv", dict(direct_stop="tool_unavailable", has_video=False))
    receipt = receipts.latest(api.store.get("job"))
    assert receipt.get("has_video") or receipt.get("direct_activity")
