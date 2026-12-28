"""带图直提原会话回放。所有生成、确认、取回均走离线协议桩。"""
import copy
import json
from types import SimpleNamespace

import pytest

from dola_pool.dialogue.generation_errors import UpstreamReplyError
from dola_pool.generation import doubao_gen as g, doubao_receipts as receipts, video_trace
from test_doubao import assert_web_followup
from test_doubao_general_confirmation import Flow, offline, run
from test_doubao_receipts import attached, card
from test_doubao_threads import bot, chain, recover


def first_turn(n=2, duration=6, question="确认后我再开始生成视频。"):
    refs = attached(*(f"ref{i}" for i in range(n)))
    refs["content_block"][0]["is_finish"] = True
    prompt = dict(bot(2, "原分镜", agent=""), user_type=1)
    offer = bot(4, f"视频生成参数确认：Seedance 2.0 Fast，时长 {duration} 秒，比例 9:16。" + question,
                agent="Agent-Creation", ai_creation_res_code="710082041", is_creation_clarifying="1")
    for row in (refs, prompt, offer):
        row.update(section_id="s1", conversation_id="conv1")
        row.setdefault("ext", {}).update(input_skill='{"skill_type":17}', chat_ability={
            "ability_type": 17, "ability_param": json.dumps(dict(model="seedance_v2.0", duration=duration,
                                                               ratio="9:16", resolution="720p"))})
    return chain(refs, prompt, offer)


def expected(n=2, duration=6):
    return (f"确认生成视频。请由视频创作智能体按刚才的方案调用视频生成工具，"
            f"按原顺序沿用首轮上传的全部 {n} 张参考图和原分镜，"
            f"仅生成 1 条视频。模型 Seedance 2.0 Fast，比例 9:16，时长 {duration} 秒，720p。")


def after(first, answer, text=None):
    echo = dict(bot(7, text or expected(), agent="", input_skill='{"skill_type":0}'),
                user_type=1, create_time="1798316332", section_id="s1", conversation_id="conv1")
    answer.update(section_id="s1", conversation_id="conv1")
    return chain(*first["messages"], echo, answer)


def flow(*snapshots):
    dp = Flow(snapshots, [])
    dp.find_latest_message_index = dp._real.find_latest_message_index
    dp.find_latest_section_id = dp._real.find_latest_section_id
    return dp


@pytest.mark.parametrize("count,seconds,description", [
    (7, 7, "图1为甲，图2为乙。场景锁定：图3三洋巷尾。道具锁定：图4纸袋、图5饼、图6餐车、图7价牌。"),
    (9, 7, "图1甲与图2乙。道具锁定：价牌、餐车、煎锅、锅铲、饼、双拐。场景锁定：图3三洋巷尾。"),
    (9, 8, "图2三洋巷尾，手机悬浮面板显示“10:00”“考验首日剩余72小时0/10”，手机跳至“10:00”。"),
])
def test_numbered_scene_in_creator_offer(tmp_path, monkeypatch, count, seconds, description):
    # 保留真实方案结构，附件、角色和结果使用离线桩。原会话确认前还会二读方案。
    original = first_turn(count, seconds, description + "确认后我再开始生成视频。")
    result = card(*(f"ref{i}" for i in range(count)))
    final = after(original, result, expected(count, seconds))
    dp = flow(original, original, final)
    response = run(dp, tmp_path, monkeypatch, duration=seconds, count=count)
    assert dp.submits == 1 and dp.replies == [expected(count, seconds)]
    assert response["doubao_receipt"]["binding"] == "verified"
    assert response["doubao_receipt"]["matched"] == count


@pytest.mark.parametrize("conflict", ["改为16:9", "比例为“10:00”", "比例0/10", "画幅4:5", "比例改为16:09"])
def test_clock_in_numbered_scene_does_not_mask_ratio_change(tmp_path, monkeypatch, conflict):
    dp = flow(first_turn(9, 8, f"图2三洋巷尾，手机显示“10:00”“剩余72小时0/10”。{conflict}。确认后我再开始生成视频。"))
    with pytest.raises(UpstreamReplyError, match="参数不符"):
        run(dp, tmp_path, monkeypatch, duration=8, count=9)
    assert dp.submits == 1 and not dp.replies


@pytest.mark.parametrize("conflict", [
    "图10另一场景。", "仅使用前两张参考图。", "图4不使用。", "替换图3。", "将联网搜图。",
    "改用文生视频。", "按倒序使用全部9张原图。", "\n| 图2 | 人物 | 弃用 |\n",
])
def test_numbered_scene_cannot_mask_a_real_conflict(tmp_path, monkeypatch, conflict):
    original = first_turn(9, 7, "图3三洋巷尾。" + conflict + "确认后我再开始生成视频。")
    dp = flow(original)
    with pytest.raises(UpstreamReplyError) as caught:
        run(dp, tmp_path, monkeypatch, duration=7, count=9)
    assert not caught.value.allow_account_retry and caught.value.generation_started is False
    assert dp.submits == 1 and not dp.replies and not dp.downloaded


@pytest.mark.parametrize("count,seconds", [(1, 4), (2, 6), (2, 12)])
def test_creator_matches_original_and_reuses_web_reply(tmp_path, monkeypatch, count, seconds):
    original = first_turn(count, seconds)
    result = card(*(f"ref{i}" for i in range(count)))
    result["ext"].update(agent_name="Agent-Creation", agent_intention="multi_agent")
    final = after(original, result, expected(count, seconds))
    dp = flow(original, original, final)
    response = run(dp, tmp_path, monkeypatch, duration=seconds, count=count)
    assert response["local_path"] and response["doubao_receipt"]["binding"] == "verified"
    assert dp.submits == 1 and dp.replies == [expected(count, seconds)]
    assert_web_followup(dp)
    assert video_trace._turn(g._messages(final)[-1], "s1", None)["multi_agent"]


@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("partial", [False, True])
def test_same_section_plain_is_not_execution_and_recovery_never_resends(tmp_path, monkeypatch, old, partial):
    original = first_turn()
    plain = bot(8, "好的，收到，马上按原方案生成。", agent="豆包", agent_intention="seed_main")
    chat = after(original, plain, "确认生成" if old else expected())
    if partial:
        del plain["section_id"]
    dp = flow(original, original, chat)
    monkeypatch.setattr(g.config, "DOUBAO_HANDOFF_SECONDS", 90)
    now = [1798316350.]
    monkeypatch.setattr(g, "time", SimpleNamespace(time=lambda: now[0], sleep=lambda _: None))
    if not old:
        store = SimpleNamespace(db_path=str(tmp_path/"tasks.db"))
        attempt = {}
        with video_trace.scope():
            video_trace.begin(store, attempt)
            with pytest.raises(g.DoubaoHandoffTimeout, match="被普通对话接走"):
                run(dp, tmp_path, monkeypatch, duration=6, count=2)
        events = json.loads(video_trace.path(store, attempt, "events").read_text())["events"]
        assert any(r.get("status") == "creator_specs" for r in events)
        turns = next(r["turns"] for r in reversed(events) if r.get("turns"))
        assert turns[-2]["creator_confirm"] and turns[-1]["seed_main"]
        assert turns[-3]["input_skill"] == 17 and turns[-2]["input_skill"] == 0
        assert "creator_confirm" in video_trace._page(events, "demo")
    dp.mains = [chat]
    params = dict(duration=6, ratio="9:16", reference_count=2)
    result = recover(dp, tmp_path, monkeypatch, **params)
    assert not result["final"] and result["status"] == "pending"
    now[0] += 100
    assert recover(dp, tmp_path, monkeypatch, **params)["status"] == "acceptance_unconfirmed"
    dp.mains = [chain(*chat["messages"], card("ref0", "ref1"))]
    assert recover(dp, tmp_path, monkeypatch, **params)["local_path"]
    assert dp.submits == len(dp.replies) == int(not old)


@pytest.mark.parametrize("change", ["refs", "section", "text", "index", "accepted"])
def test_drift_on_final_read_never_sends_stale_confirmation(tmp_path, monkeypatch, change):
    original = first_turn()
    reread = copy.deepcopy(original)
    first, prompt, offer = reread["messages"]
    if change == "refs":
        first["content_block"][0]["content"]["attachment_block"]["attachments"].reverse()
    elif change == "section":
        prompt["section_id"] = "other"
    elif change == "text":
        prompt["content_block"][0]["content"]["text_block"]["text"] = "新分镜"
    elif change == "index":
        reread["last"] = {"index_in_conv": 10}
    elif change == "accepted":
        reread["messages"].append(card("ref0", "ref1"))
    dp = flow(original, reread)
    if change == "accepted":
        assert run(dp, tmp_path, monkeypatch, duration=6, count=2)["local_path"]
    else:
        with pytest.raises(TimeoutError, match="取消原方案确认"):
            run(dp, tmp_path, monkeypatch, duration=6, count=2)
    assert dp.submits == 1 and not dp.replies


def test_repeat_offer_is_not_a_second_submission(tmp_path, monkeypatch):
    original = first_turn()
    repeated = dict(original["messages"][-1], index_in_conv=9, message_id="new")
    dp = flow(original, original, after(original, repeated))
    with pytest.raises(TimeoutError, match="反复要求确认"):
        run(dp, tmp_path, monkeypatch, duration=6, count=2)
    assert dp.submits == 1 and dp.replies == [expected()]


def test_general_assistant_after_creator_cannot_trigger_correction(tmp_path, monkeypatch):
    original = first_turn()
    followup = after(original, bot(8, "我可以整理一份分镜清单。"))
    dp = flow(original, original, followup, chain(*followup["messages"], card("ref0", "ref1")))
    assert run(dp, tmp_path, monkeypatch, duration=6, count=2)["local_path"]
    assert dp.submits == 1 and dp.replies == [expected()]


def test_literal_instruction_preserved(tmp_path, monkeypatch):
    original = first_turn(question="请回复「确认生成」。")
    dp = flow(original, original, after(original, card("ref0", "ref1"), "确认生成"))
    assert run(dp, tmp_path, monkeypatch, duration=6, count=2)["local_path"]
    assert dp.replies == ["确认生成"]


@pytest.mark.parametrize("question", ["是否改为 15 秒并开始生成视频？", "请转账后确认生成视频。"])
def test_no_confirmation_of_conflicts(tmp_path, monkeypatch, question):
    original = first_turn(question=question)
    dp = flow(original)
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch, duration=6, count=2)
    assert not dp.replies


@pytest.mark.parametrize("multi", [True, False])
@pytest.mark.parametrize("count", [1, 2])
def test_creator_miss_moves_behind_healthy_and_recovers(multi, count):
    receipt = dict(agent="Agent-Creation", expected=count, confirmed=True)
    miss = dict(status="failed", attempt_history=[dict(account="a", doubao_receipt=receipt,
                                                       error="确认回复被普通对话接走")])
    ok = dict(status="completed", attempt_history=[dict(account="a", doubao_receipt=dict(
        receipt, has_video=True, tool="image_to_video", binding="verified", model="Seedance 2.0 Fast"))])
    def rank(rows):
        return receipts.route_rank(receipts.route_stats(rows)["a"], 0, multi=multi)
    healthy = receipts.route_rank({}, 1, multi=multi)
    assert rank([miss, ok]) > healthy > rank([ok, miss])
    receipt["confirmed"] = False
    assert rank([miss]) < healthy


@pytest.mark.parametrize("no_data", [True, False])
def test_disappearing_tool_at_confirmation_locks_out_all_further_sends(tmp_path, monkeypatch, no_data):
    original = first_turn()
    started = bot(9, "正在生成", agent="Agent-Creation", tools=[
        dict(status=2, tool_name="image_to_video", req_key="seedance_v20_fast_flow")])
    accepted = chain(*original["messages"], started)
    finished = card("ref0", "ref1")
    finished["ext"]["agent_name"] = "Agent-Creation"
    dp = flow(original, accepted, original, original, chain(finished))
    if no_data:
        dp.mains.insert(2, dp.DolaNoDataError("no data"))
    result = run(dp, tmp_path, monkeypatch, duration=6, count=2)
    assert dp.submits == 1 and not dp.replies and result["local_path"]
    assert not result["doubao_receipt"].get("delegated") and not result["doubao_receipt"].get("confirmed")


@pytest.mark.parametrize("key,value", [("duration", 15), ("ratio", "16:9"), ("resolution", "1080p")])
def test_first_input_conflict_cannot_fall_back_to_short_confirmation(tmp_path, monkeypatch, key, value):
    original = first_turn()
    ability = original["messages"][1]["ext"]["chat_ability"]
    ability["ability_param"] = json.dumps({**json.loads(ability["ability_param"]), key: value})
    dp = flow(original)
    with pytest.raises(UpstreamReplyError, match="首轮输入规格"):
        run(dp, tmp_path, monkeypatch, duration=6, count=2)
    assert not dp.replies


def test_plain_model_change_cannot_trigger_correction_after_confirmation(tmp_path, monkeypatch):
    original = first_turn()
    reply = bot(9, "只能用 Seedance 2.0 Mini。是否按照原图开始生成视频？",
                agent="豆包", agent_intention="seed_main")
    dp = flow(original, original, after(original, reply))
    with pytest.raises(g.DoubaoHandoffTimeout):
        run(dp, tmp_path, monkeypatch, duration=6, count=2)
    assert dp.replies == [expected()]


@pytest.mark.parametrize("text", ["确认生成", expected()])
def test_prior_tool_keeps_recovery_open_past_handoff_window(tmp_path, monkeypatch, text):
    chat = after(first_turn(), bot(8, "好的，收到，马上按原方案生成。", agent="豆包",
                                   agent_intention="seed_main"), text)
    watch = g.doubao_threads.Delegation()
    watch.receipt.restore(dict(tool="image_to_video", expected=2))
    monkeypatch.setattr(g.config, "DOUBAO_HANDOFF_SECONDS", 90)
    monkeypatch.setattr(g, "time", SimpleNamespace(time=lambda: 1798316532., sleep=lambda _: None))
    dp = flow(chat)
    result = recover(dp, tmp_path, monkeypatch, duration=6, ratio="9:16", reference_count=2, delegation=watch)
    assert not result["final"] and result["status"] == "pending" and not dp.replies and not dp.submits
