"""真实追问形状的脱敏回放。协议桩只在内存模拟确认和出片。"""
import asyncio
import json
from copy import deepcopy

import pytest

import config
from dola_pool.dialogue import dola_responder as ai
from dola_pool.generation import doubao_gen as gen, doubao_receipts as receipts
from test_doubao_chat_trial import DIALOGUE, IMAGES, admin, chain, offline, parent
from test_doubao_dplus_v3 import ACK_TEXT, PREFIX, STORYBOARD, checklist, prompt_request
from test_doubao_public_dplus import api, finish, upstream, wait_recovery
from test_doubao_threads import bot
from test_doubao_general_confirmation import approve_first


# 公共 offline 夹具把 enabled 固定为 True。此处还原真实开关，只替换 HTTP 接口。
_responder_enabled = ai.enabled
_responder_ai_first = ai.ai_first


@pytest.fixture
def semantic(monkeypatch):
    """模拟 AI 接口边界，实走结构化解码与发送前二读。默认不放行。"""
    monkeypatch.setattr(ai, "enabled", _responder_enabled)
    monkeypatch.setattr(ai, "ai_first", _responder_ai_first)
    monkeypatch.setattr(ai, "SETTINGS", ai.normalize(dict(enabled=True, base_url="https://invalid.example",
                                                         api_key="offline", model="fixture")))
    state = {"calls": [], "decision": "stop"}

    async def completion(settings, system, data):
        if system == ai.FIRST_OFFER_PROMPT:
            return await approve_first(settings, system, data)
        assert system == ai.FOLLOWUP_PROMPT
        payload = json.loads(data)
        state["calls"].append(payload)
        spec = payload["request"]
        if state["decision"] == "stop":
            return '{"decision":"stop"}', ""
        result = dict(decision="confirm", model=spec["model"], duration=spec["duration"],
                      ratio=spec["ratio"], resolution="720p", image_order=list(range(1, spec["attachments"]+1)),
                      same_bindings=True, single_video=True, awaiting_start=True, no_other_action=True)
        result.update(state.get("override", {}))
        return state.get("raw", json.dumps(result)), state.get("error", "")

    monkeypatch.setattr(ai, "_completion", completion)
    return state


@pytest.fixture
def approved(semantic):
    semantic["decision"] = "confirm"
    return semantic


def clarification(text=PREFIX + STORYBOARD):
    offer = checklist(PREFIX + "确认后我再开始生成视频。", is_creation_clarifying="1")
    echo = dict(bot(14, ACK_TEXT, agent=""), user_type=1)
    last = bot(15, text, agent="Agent-Creation", ai_creation_res_code="710082041",
               is_creation_clarifying="1")
    for m in [*offer["messages"], echo, last]:
        m.update(conversation_id="conv1", section_id="s1")
        m.setdefault("ext", {})["chat_ability"] = DIALOGUE
        m["ext"]["is_finish"] = "1"
    return offer, chain(*offer["messages"], echo, last)


def replay(monkeypatch, text=PREFIX + STORYBOARD):
    dp = upstream(monkeypatch)
    dp.find_latest_message_index = dp._real.find_latest_message_index
    dp.find_latest_section_id = dp._real.find_latest_section_id
    offer, again = clarification(text)
    dp.mains = [offer, offer, again, deepcopy(again), chain(parent())]
    return dp


def test_verified_clarification_persisted_once_before_reply(api, monkeypatch, approved):
    dp = replay(monkeypatch)
    dispatch = dp.submit_chat_completion
    observed = []

    def submit(*args, **kw):
        if dp.replies:
            row = api.store.recent_tasks(1)[0]
            observed.append(receipts.latest(row)["trial"].get("followup_intent_at"))
        return dispatch(*args, **kw)
    dp.submit_chat_completion = submit
    row, public = asyncio.run(finish(api))
    assert public.status == "completed", public.error
    t = receipts.latest(row)["trial"]
    assert observed and observed == [t["followup_intent_at"]]
    assert t["clarification_verdict"] == "confirm" and len(approved["calls"]) == 1
    assert approved["calls"][0]["question"] == PREFIX + STORYBOARD
    assert t["reply_ack_at"] <= observed[0] <= t["followup_ack_at"]
    assert dp.submits == 1 and dp.replies == [ACK_TEXT, gen.CONFIRM_REPLY]
    assert dp.reply_images == [[], []] and len(dp.uploads) == len(IMAGES)
    assert row["attempt"] == 1 and len(dp.downloaded) == 1


@pytest.mark.parametrize("change", ["同意授权", "已开始生成", "增加一条视频", "改成 10 秒",
                                    "使用 Mini", "换用图3", "使用第2张原图代替第一张",
                                    "再生成一条", "生成2个不同版本", "生成10个视频"])
def test_conflict_never_authorizes_extra_message(api, monkeypatch, semantic, change):
    dp = replay(monkeypatch, PREFIX + change + "。\n" + STORYBOARD)
    row, _ = asyncio.run(finish(api))
    assert dp.submits == 1 and dp.replies == [ACK_TEXT]
    assert not receipts.latest(row)["trial"].get("followup_intent_at")


@pytest.mark.parametrize("promise", ["已确认参数，正在启动生成，请稍候等待视频渲染完成。",
                                     "收到，已确认参数，现在提交生成任务。生成完成后会在这里返回成品。"])
def test_plain_promise_releases_front_slot_but_recovers_late_card(api, monkeypatch, promise):
    dp = upstream(monkeypatch)
    dp.mains[2:] = [prompt_request(promise)] * 2 + [chain(parent())]
    monkeypatch.setattr(config, "RECOVER_TIMEOUT_SECONDS", 60)
    row = asyncio.run(wait_recovery(api))
    assert row["status"] == "completed" and row["recover_state"] == "recovered"
    assert dp.submits == len(dp.replies) == len(dp.downloaded) == 1


@pytest.mark.parametrize("change", ["order", "thread", "reply", "identity", "section", "changed", "late",
                                    "intent", "unreadable", "button", "unexpected", "partial", "usage", "cursor", "wrong_author"])
def test_second_snapshot_must_still_match(api, monkeypatch, approved, change):
    dp = replay(monkeypatch)
    frames = dp.mains
    user, first, reply, last = frames[3]["messages"]
    if change == "order":
        user["content_block"][0]["content"]["attachment_block"]["attachments"].reverse()
    elif change == "thread":
        last["thread_id"] = "side"
    elif change == "reply":
        reply["content_block"][0]["content"]["text_block"]["text"] = "另一次确认"
    elif change == "identity":
        last["message_id"] += "other"
    elif change == "section":
        last["section_id"] = "s2"
    elif change == "changed":
        last["content_block"][0]["content"]["text_block"]["text"] += "允许扣费"
    elif change == "late":
        frames[3] = chain(parent())
    elif change == "intent":
        original = api.store.update_chat_attempt
        def write(*args, **kw):
            if 'followup_intent_at' in kw.get('attempt_history', ''):
                raise RuntimeError("模拟持久化失败")
            return original(*args, **kw)
        monkeypatch.setattr(api.store, "update_chat_attempt", write)
    elif change == "unreadable":
        frames.insert(2, TimeoutError())
    elif change == "button":
        last["content_block"].append({"content": {"button_block": {"scene": "pay"}}})
    elif change == "unexpected":
        last["ext"]["ai_creation_tool_list"] = '[{"tool_name":"unknown"}]'
    elif change == "cursor":
        frames[3]["meta"] = {"index_in_conv": 16, "section_id": "other"}
    elif change == "wrong_author":
        reply["user_type"] = "3"
    elif change == "partial":
        last["ext"]["is_finish"] = "0"
    else:
        last["ext"]["commerce_model_data_v1"] = {"tracking_params": {"model_keys": ["seedance_2_0_fast"]}}
    row, _ = asyncio.run(finish(api))
    assert dp.submits == 1 and dp.replies == [ACK_TEXT]
    if change == "late":
        assert row["status"] == "completed"


def test_lost_followup_ack_recovers_without_sending_again(api, monkeypatch, approved):
    dp = replay(monkeypatch)
    send = dp.submit_chat_completion

    def lost(*args, **kw):
        if dp.replies:
            dp.ack = False
        return send(*args, **kw)
    dp.submit_chat_completion = lost
    monkeypatch.setattr(config, "RECOVER_TIMEOUT_SECONDS", 60)
    row = asyncio.run(wait_recovery(api))
    t = receipts.latest(row)["trial"]
    assert t["followup_intent_at"] and not t.get("followup_ack_at")
    assert row["status"] == "completed" and row["recover_state"] == "recovered", row["error"]
    assert dp.submits == len(dp.downloaded) == 1 and len(dp.replies) == 2
    assert row["quota_claimed"] == 1


def test_handoff_timer_preserves_late_video_and_no_bare_failure(api, monkeypatch):
    dp = upstream(monkeypatch)
    frozen = dp.mains[0]
    dp.mains[2:] = [frozen, chain(parent())]
    monkeypatch.setattr(config, "DOUBAO_HANDOFF_SECONDS", .001)
    monkeypatch.setattr(config, "RECOVER_TIMEOUT_SECONDS", 60)
    original = api.store.update_chat_attempt
    transitions = []

    def observe(*args, **kw):
        original(*args, **kw)
        if kw.get("status") == "failed":
            transitions.append(api.store.get(args[0])["recover_state"])
    monkeypatch.setattr(api.store, "update_chat_attempt", observe)
    read = dp.fetch_single_chain
    def fetch(*args, **kw):
        if dp.reads == 2:
            import threading
            threading.Event().wait(.02)
        return read(*args, **kw)
    dp.fetch_single_chain = fetch
    row = asyncio.run(wait_recovery(api))
    assert row["status"] == "completed" and row["recover_state"] == "recovered"
    assert transitions == ["watching"]
    assert dp.submits == len(dp.replies) == len(dp.downloaded) == 1


def test_notice_survives_empty_snapshot_beyond_handoff_timer(api, monkeypatch):
    dp = upstream(monkeypatch)
    dp.mains[2:2] = [chain(bot(15, "本次使用 Seedance 2.0 Fast，预计等待 10 分钟。视频生成好后，我会主动发送给你。",
                                agent="Agent-Creation")), chain(), chain()]
    monkeypatch.setattr(config, "DOUBAO_HANDOFF_SECONDS", .000001)
    monkeypatch.setattr(config, "RECOVER_TIMEOUT_SECONDS", 60)
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and not row["recover_state"]
    assert dp.submits == len(dp.replies) == len(dp.downloaded) == 1


@pytest.mark.parametrize("form", ["锁定图号", "道具"])
def test_history_word_order_matches_only_original_locked_images(api, monkeypatch, approved, form):
    import re
    text = (re.sub(r"图(\d+)锁定", r"锁定图\1", PREFIX) if form == "锁定图号"
            else PREFIX.replace("；图4锁定手机。", "\n- **道具：** 图4锁定医用纱布，仅作为道具纱布"))
    dp = replay(monkeypatch, text + STORYBOARD)
    row, _ = asyncio.run(finish(api))
    assert row["status"] == "completed", row["error"]
    assert dp.replies == [ACK_TEXT, gen.CONFIRM_REPLY] and dp.submits == row["quota_claimed"] == 1


def test_no_third_confirmation_on_new_question_or_restart(api, monkeypatch, approved):
    import time
    dp = replay(monkeypatch)
    next_turn = deepcopy(dp.mains[3])
    next_turn["messages"][-1].update(message_id="another", index_in_conv=19)
    dp.mains[4:] = [next_turn]
    monkeypatch.setattr(config, "RECOVER_TIMEOUT_SECONDS", 60)
    seen = []

    async def watch(task_id, delegation=None):
        seen.append(task_id)

    async def simulate():
        monkeypatch.setattr(api, "_recover_loop", watch)
        row, public = await finish(api)
        assert row["recover_state"] == "watching"
        assert public.failure_stage == "recovering" and public.progress["state"] == "running"
        assert api._retry_block(row)
        t = receipts.latest(row)["trial"]
        assert t.get("followup_ack_at") and t.get("clarification_blocked_at")
        # 重启后即使重新读到同一个追问，仍只执行一次查询，不能取得新的补发资格。
        api.store.update(row["id"], status="processing", recover_state="", finished_at=None,
                         deadline_at=time.time() + 600)
        monkeypatch.setattr(config, "DOUBAO_HANDOFF_SECONDS", .000001)
        before = dp.reads
        await asyncio.wait_for(api._resume_pure_conversation(api.store.get(row["id"])), 2)
        await asyncio.sleep(0)
        assert dp.reads == before + 1
        assert seen == [row["id"], row["id"]]
        assert api.store.get(row["id"])["recover_state"] == "watching"
    asyncio.run(simulate())
    assert dp.replies == [ACK_TEXT, gen.CONFIRM_REPLY] and dp.submits == 1 and not dp.downloaded


def test_only_one_writer_can_reserve_followup(api, monkeypatch, approved):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    import json
    from dola_pool.dialogue import doubao_plan
    dp = replay(monkeypatch)
    real = api.store.update_chat_attempt
    wins = []

    def competing(task_id, owner, conversation, previous, **fields):
        if 'followup_intent_at' not in fields.get("attempt_history", "") or wins:
            return real(task_id, owner, conversation, previous, **fields)
        barrier = Barrier(2)

        def reserve():
            barrier.wait(timeout=2)
            try:
                real(task_id, owner, conversation, previous, **fields)
            except RuntimeError:
                return False
            return True
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(reserve) for _ in range(2)]
            wins.extend(f.result(timeout=3) for f in futures)
        attempt = json.loads(fields["attempt_history"])[-1]
        with pytest.raises(RuntimeError):
            doubao_plan.check_receipt(attempt, attempt["doubao_receipt"], followup=True)
    monkeypatch.setattr(api.store, "update_chat_attempt", competing)
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and sorted(wins) == [False, True]
    assert dp.submits == row["quota_claimed"] == 1 and dp.replies == [ACK_TEXT, gen.CONFIRM_REPLY]


def test_history_panel_uses_evidence_and_keeps_recovery_distinct():
    import subprocess
    from pathlib import Path
    html = (Path(__file__).parents[1] / "web/index.html").read_text()
    js = html[html.index("function recoverNote("):html.index("function errBlock(")]
    subprocess.run(["node", "-e", js + """
const assert=require('node:assert/strict'),liveSpan=(k,t)=>k+t,fmtHM=String;
const t={status:'processing',execution_stage:'acknowledged',created_at:10,started_at:12,
  progress:{typical_seconds:420},doubao_receipt:{trial:{reply_ack_at:20}}};
assert.equal(videoPhase(t),'等待接管');
assert(!costCell(t).includes('eta'));
assert(costCell(t).includes('run20'));
t.doubao_receipt.trial.clarification_at=28;
assert.equal(videoPhase(t),'复核追问');
t.doubao_receipt.trial.followup_intent_at=40;
assert.equal(videoPhase(t),'核对回执');
t.execution_stage='executing';
t.doubao_receipt.trial.render_started_at=50;
assert.equal(videoPhase(t),'生成中');
assert(costCell(t).includes('eta50'));
t.status='failed';t.recover_state='watching';
assert.equal(videoPhase(t),'后台取回');
assert(recoverNote(t).includes('只读查询原会话'));
assert(costCell(t).includes('含后台取回'));
t.execution_stage='awaiting_confirmation';
assert.equal(videoPhase(t),'等待确认');
assert(costCell(t).includes('含等待确认'));
assert(recoverNote(t).includes('尚未看到视频调用'));
t.status='completed';
assert.equal(videoPhase(t),'');
t.status='failed';t.recover_state='gave_up';
assert.equal(videoPhase(t),'');
"""], check=True)


@pytest.mark.parametrize("change", [
    "全片生成两次。", "本次会生成两个不同的视频。", "原任务已完成。", "时长以五秒为准。",
    "各做一个版本。", "画幅改成横屏。", "另外再做一份。", "再做一条。", "Generate twice.",
])
@pytest.mark.parametrize("position", ["single", "inline", "shot", "opening"])
def test_extra_instructions_in_any_part_block_followup(api, monkeypatch, semantic, change, position):
    text = PREFIX + STORYBOARD
    if position == "single":
        text = PREFIX + change + "\n" + STORYBOARD
    elif position == "inline":
        text = text.replace("锁定手机。", "锁定手机，" + change)
    elif position == "shot":
        text = text.replace("固定机位", "固定机位，" + change)
    else:
        text = text.replace("公园", change.rstrip("。") + "公园")
    dp = replay(monkeypatch, text)
    row, _ = asyncio.run(finish(api))
    assert dp.submits == 1 and dp.replies == [ACK_TEXT]
    assert not receipts.latest(row)["trial"].get("followup_intent_at")


@pytest.mark.parametrize("fields,verdict", [
    ({"raw": "确认生成"}, "invalid"),
    ({"raw": '{"decision":"stop","decision":"confirm"}'}, "invalid"),
    ({"error": "timeout"}, "unavailable"),
    ({"override": {"duration": 11.0}}, "invalid"),
    ({"override": {"image_order": [True, 2, 3, 4]}}, "invalid"),
    ({"override": {"image_order": [2, 1, 3, 4]}}, "mismatch"),
    ({"override": {"image_order": [1, 2, 2, 4]}}, "mismatch"),
    ({"override": {"image_order": [1, 5, 3, 4]}}, "mismatch"),
    ({"override": {"image_order": [1, 2, 4]}}, "mismatch"),
    ({"override": {"same_bindings": False}}, "mismatch"),
    ({"override": {"single_video": False}}, "mismatch"),
    ({"override": {"no_other_action": False}}, "mismatch"),
    ({"override": {"awaiting_start": False}}, "mismatch"),
    ({"override": {"reply": "未经核验的回复"}}, "mismatch"),
    ({"decision": "stop"}, "declined"),
])
def test_no_ai_fallback_or_freeform_reply(api, monkeypatch, approved, fields, verdict):
    approved.update(fields)
    dp = replay(monkeypatch)
    row, _ = asyncio.run(finish(api))
    t = receipts.latest(row)["trial"]
    assert t["clarification_verdict"] == verdict and len(approved["calls"]) == 1
    assert "prompt" not in approved["calls"][0]["request"]
    assert not t.get("followup_intent_at") and dp.replies == [ACK_TEXT] and dp.submits == 1
    assert row["status"] == "completed"  # 原会话迟到的成片仍能交付


@pytest.mark.parametrize("old,new", [
    ("11 秒", "12 秒"), ("9:16", "19:16"), ("720p", "1080p"), ("Fast", "Mini"),
])
def test_bad_parameters_cannot_be_overridden_by_ai(api, monkeypatch, approved, old, new):
    dp = replay(monkeypatch, PREFIX.replace(old, new) + STORYBOARD)
    row, _ = asyncio.run(finish(api))
    assert not approved["calls"] and dp.replies == [ACK_TEXT] and dp.submits == 1
    assert not receipts.latest(row)["trial"].get("followup_intent_at")


@pytest.mark.parametrize("question", [
    "是否使用付费额度继续生成视频？",
    "是否同时购买年度套餐并开始生成视频？",
])
def test_followup_cannot_authorize_paid_quota_or_transaction(api, monkeypatch, approved, question):
    dp = replay(monkeypatch, PREFIX + question + "\n" + STORYBOARD)
    row, _ = asyncio.run(finish(api))
    trial = receipts.latest(row)["trial"]
    assert dp.submits == 1 and dp.replies == [ACK_TEXT]
    assert not approved["calls"] and not trial.get("followup_intent_at")
    assert trial["clarification_blocked_at"]


@pytest.mark.parametrize("note", [
    "严格分别锁定，不互换。母亲为难拒绝。", "不显示字幕、水印、Logo 或额外文字。",
    "本次生成将消耗付费额度。", "画面里的手机显示“今日视频生成免费额度已用完”。",
    "今日视频生成免费额度已用完，本次将消耗付费额度。", "镜头里的人说“已经开始了”。",
])
def test_ai_reviews_narrative_and_same_video_usage(api, monkeypatch, approved, note):
    question = PREFIX + note + "\n" + STORYBOARD
    dp = replay(monkeypatch, question)
    row, _ = asyncio.run(finish(api))
    assert row["status"] == "completed" and dp.replies == [ACK_TEXT, gen.CONFIRM_REPLY]
    assert [c["question"] for c in approved["calls"]] == [question] and dp.submits == 1


@pytest.mark.parametrize("mode", ["disabled", "redacted", "unavailable"])
def test_unreviewable_question_is_not_rendering(api, monkeypatch, approved, mode):
    if mode == "unavailable":
        approved["error"] = "timeout"
    dp = replay(monkeypatch, PREFIX + ("https://example.test/" if mode == "redacted" else "") + STORYBOARD)
    if mode == "disabled":
        fetch = dp.fetch_single_chain

        def after_ack(*args, **kw):
            if dp.replies:
                monkeypatch.setattr(ai, "SETTINGS", ai.normalize({}))
            return fetch(*args, **kw)

        monkeypatch.setattr(dp, "fetch_single_chain", after_ack)
    monkeypatch.setattr(config, "RECOVER_TIMEOUT_SECONDS", 60)

    async def watch(task_id, delegation=None):
        pass

    monkeypatch.setattr(api, "_recover_loop", watch)
    row, public = asyncio.run(finish(api))
    assert dp.replies == [ACK_TEXT] and dp.submits == 1
    assert len(approved["calls"]) == int(mode == "unavailable")
    t = receipts.latest(row)["trial"]
    assert t["clarification_verdict"] == mode and not t.get("followup_intent_at")
    assert api._retry_block(row) and row["recover_state"] == "watching"
    assert public.failure_stage == "recovering" and public.execution_stage == "awaiting_confirmation"
    assert public.progress["state"] == "running" and public.progress["message"] == receipts.clarification_hint(t)


@pytest.mark.parametrize("direct", [False, True])
def test_ordinary_success_never_calls_followup_reviewer(api, monkeypatch, semantic, direct):
    dp = upstream(monkeypatch, direct=direct)
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and not semantic["calls"]
    assert dp.submits == 1 and len(dp.replies) == int(not direct)
    assert not receipts.latest(row)["trial"].get("clarification_at")


@pytest.mark.parametrize("initial", [False, True])
@pytest.mark.parametrize("flagged", [False, True])
def test_upstream_out_of_quota_is_final_even_with_ai_enabled(api, monkeypatch, approved, initial, flagged):
    dp = replay(monkeypatch)
    text = "今日视频生成免费额度已用完。开通订阅畅享更多额度。"
    flags = dict(is_creation_clarifying="1", ai_creation_res_code="710082041") if flagged else {}
    if initial:
        dp.mains[:] = [checklist(text, **flags) if flagged else chain(bot(13, text, agent="Agent-Creation"))]
    elif flagged:
        dp.mains[2:] = [clarification(text)[1]]
    else:
        dp.mains[2:] = [chain(bot(15, text, agent="Agent-Creation"))]
    row, public = asyncio.run(finish(api))
    assert public.failure_stage == "generation_failed" and public.status == "failed"
    trial = receipts.latest(row)["trial"]
    assert trial["terminal_refusal"] == "quota"
    assert trial["review"]["kind"] == ("quota_exhausted" if initial else "generation")
    assert not row["recover_state"] and not approved["calls"]
    assert dp.submits == 1 and dp.replies == ([] if initial else [ACK_TEXT])
