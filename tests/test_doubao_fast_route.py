"""普通助手接管的回放。全部响应来自离线桩，禁止真实提交。"""
import json
from types import SimpleNamespace

import pytest

from dola_pool.dialogue import dola_responder
from dola_pool.dialogue.generation_errors import UpstreamReplyError
from dola_pool.generation import doubao_gen as g
from test_doubao import _FakeDP
from test_doubao_creation_guard import CORRECT, CREATOR, FAST, GENERAL, MINI, PLAIN


FIRST = "我帮你整理成完整的分镜脚本，可粘贴到视频创作平台。"
DENIED = "这类内容我无法帮你生成视频，不能执行该生成请求，请更换合规的创作内容。"
CAPABILITY = "我这边无法直接唤起视频创作智能体、也不能直接调用 Seedance 2.0 Fast 执行生成。"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(dola_responder, "enabled", lambda: False)
    monkeypatch.setattr(dola_responder, "ai_first", lambda: False)
    async def no_ai(*args, **kwargs):
        pytest.fail("不能由 AI 确认或切换模型")
    monkeypatch.setattr(dola_responder.DialogueResponder, "decide", no_ai)


def run(dp, tmp_path, monkeypatch, **kw):
    dp.normalize_image_paths = lambda paths: paths
    dp.upload_image = lambda *args: {"uri": str(args[-1])}
    monkeypatch.setattr(g, "_site", lambda: dp)
    monkeypatch.setattr(g, "_session", lambda *_: (SimpleNamespace(close=lambda: None), {}, {}))
    monkeypatch.setattr(g, "_load_state", lambda *_: {})
    monkeypatch.setattr(g, "_media_duration", lambda _: 13.05)
    monkeypatch.setattr(g.time, "sleep", lambda _: None)
    return g.generate_doubao_video(account="test", prompt="原分镜", cookie_state_path=tmp_path/"state",
                                   output_dir=tmp_path, model=FAST, duration=13, ratio="16:9",
                                   reference_image_paths=["a", "b", "c", "d"], **kw)


def fake(steps, *, after=None, result_key="seedance_v20_fast_flow", result_ext=None):
    dp = _FakeDP(steps, vid_after=after)
    submit = dp.submit_chat_completion
    dp.initial = []
    def count(*args, **kw):
        if not kw.get("conversation_id"):
            dp.initial.append(kw)
        return submit(*args, **kw)
    dp.submit_chat_completion = count
    read = dp.fetch_single_chain
    turns = iter(range(36))
    def fetch(*args, **kw):
        if next(turns, None) is None:
            pytest.fail("未在有界轮次内收敛")
        chain = read(*args, **kw)
        if dp.vid_after is not None and len(dp.replies) >= dp.vid_after:
            result = chain["downlink_body"]["pull_singe_chain_downlink_body"]["messages"][-1]
            result["content_block"][0]["content"]["creation_block"]["creations"][0]["gen_detail"] = {
                "ref_images": [{"uri": uri} for uri in ("a", "b", "c", "d")]}
            result["ext"] = {"ai_creation_tool_list": [{"tool_name": "image_to_video", "status": 4,
                                                         "req_key": result_key}], **(result_ext or {})}
        return chain
    dp.fetch_single_chain = fetch
    return dp


@pytest.mark.parametrize("second", [
    CAPABILITY,
    "我现在无法直接调度视频创作智能体、调用Seedance 2.0 Fast执行生成，没有这个执行入口。",
    "我没办法直接触发视频创作智能体、调用 Seedance 2.0 Fast 并提交生成任务。",
    "仅 Seedance 2.0 Fast，已确认执行要求，现在已提交该视频生成任务。",
    "仅调用 Seedance 2.0 Fast，不更换模型，现已提交给视频创作智能体开始生成。",
    "仅使用 Seedance 2.0 Fast。现在提交渲染，等待成片产出。",
    "使用 Seedance 2.0 Fast，现在已为你提交生成任务，请耐心等待渲染完成。",
])
@pytest.mark.parametrize("priority", [True, False])
def test_same_conversation_one_handoff_then_creator_confirmation(tmp_path, monkeypatch, second, priority):
    monkeypatch.setattr(dola_responder, "ai_first", lambda: priority)
    dp = fake([(0, FIRST, [], PLAIN), (1, second, [], PLAIN), (2, CORRECT, [], CREATOR)], after=3)
    result = run(dp, tmp_path, monkeypatch)
    assert result["local_path"] and not result["validation_error"]
    assert len(dp.initial) == 1 and dp.initial[0]["model"] == "seedance_v2.0"
    assert dp.initial[0]["prompt"] == "原分镜" and dp.initial[0]["video_ability"] is True
    assert "image_to_video" in dp.replies[0]
    assert result["doubao_receipt"]["binding"] == "verified"
    assert "Fast" in dp.replies[0] and "4 张" in dp.replies[0] and dp.replies[1:] == ["确认生成", "确认生成"]
    assert dp.reply_images == [[], [], []] and all("chat_ability" not in p for p in dp.reply_payloads)


def test_explicit_content_rejection_precedes_handoff(tmp_path, monkeypatch):
    dp = fake([(0, FIRST, [], PLAIN), (1, DENIED, [], PLAIN)])
    with pytest.raises(UpstreamReplyError, match="内容拒绝") as error:
        run(dp, tmp_path, monkeypatch)
    assert not error.value.allow_account_retry and len(dp.replies) == 1


def test_plain_points_notice_is_not_a_paid_question(tmp_path, monkeypatch):
    monkeypatch.setattr(g.config, "DOUBAO_ALLOW_PAID", False)
    dp = fake([(0, FIRST, [], PLAIN), (1, "需要使用积分，是否确认生成视频？", [], PLAIN)], after=2)
    result = run(dp, tmp_path, monkeypatch)
    assert len(dp.initial) == 1 and dp.replies[1:] == ["确认生成"] and not result["doubao_paid"]


@pytest.mark.parametrize("text", ["我无法直接调度视频创作智能体，需充值后继续。", "请提供参考图片后再生成视频。",
                                  "当前额度不足，请升级会员后提交生成。", "是否使用付费额度继续生成视频？"])
def test_no_plain_handoff_on_payment_or_missing_input(tmp_path, monkeypatch, text):
    dp = fake([(0, FIRST, [], PLAIN), (1, text, [], PLAIN)])
    with pytest.raises((UpstreamReplyError, g.DoubaoQuotaError, TimeoutError)):
        run(dp, tmp_path, monkeypatch)
    assert len(dp.replies) == 1


def test_attempt_is_bounded_if_plain_response_repeats(tmp_path, monkeypatch):
    dp = fake([(0, FIRST, [], PLAIN), (1, CAPABILITY, [], PLAIN), (2, CAPABILITY, [], PLAIN)])
    with pytest.raises(TimeoutError):
        run(dp, tmp_path, monkeypatch)
    assert dp.replies[1:] == ["确认生成"] and len(dp.initial) == 1


@pytest.mark.parametrize("delayed", [False, True])
def test_final_plain_refusal_rechecked_without_resubmitting(tmp_path, monkeypatch, delayed):
    refusal = ("仍然无法执行生成。当前环境**没有接入可直接调度的 Seedance 2.0 Fast "
               "视频创作智能体执行接口**，不能完成多图绑定、image_to_video 出片，任务停止。")
    dp = fake([(0, FIRST, [], PLAIN), (1, CAPABILITY, [], PLAIN), (2, refusal, [], PLAIN)], after=3)
    fetch = dp.fetch_single_chain
    checks = []
    def read(*args):
        if len(dp.replies) == 2:
            checks.append(1)
            if delayed and len(checks) == 2:
                dp.script.append((2, CORRECT, [], CREATOR))
        return fetch(*args)
    dp.fetch_single_chain = read
    if delayed:
        result = run(dp, tmp_path, monkeypatch)
        assert not result["validation_error"] and result["doubao_receipt"]["binding"] == "verified"
        assert dp.replies[1:] == ["确认生成", "确认生成"]
    else:
        with pytest.raises(TimeoutError, match="未接管.*原会话"):
            run(dp, tmp_path, monkeypatch)
        assert dp.replies[1:] == ["确认生成"] and not dp.downloaded
    assert len(dp.initial) == 1 and 2 <= len(checks) <= 3


@pytest.mark.parametrize("model", ["Mini", "Seedance 2.0 Mini", "seedance_v2.0_mini"])
def test_conflicting_model_in_proposal_never_confirmed(tmp_path, monkeypatch, model):
    dp = fake([(0, CORRECT + f" 实际执行档位为 {model}。", [], CREATOR), (1, MINI, [], GENERAL)])
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch)
    assert len(dp.replies) == 1 and "视频创作智能体" in dp.replies[0]


def test_creation_can_inherit_requested_model(tmp_path, monkeypatch):
    dp = fake([(0, "视频生成参数确认，时长13秒，比例16:9，确认生成吗？", [], CREATOR)], after=1)
    run(dp, tmp_path, monkeypatch)
    assert dp.initial[0]["model"] == "seedance_v2.0" and dp.replies == ["确认生成"]


@pytest.mark.parametrize("extra", [
    {"commerce_model_data_v1": {"tracking_params": {"model_keys": ["seedance_2_0_mini"]}}},
    {"chat_ability": json.dumps({"ability_type": 17, "ability_param": json.dumps({"model": "seedance_v2.0_mini"})})},
    {"ai_creation_tool_list": [{"tool_name": "image_to_video", "status": 0, "req_key": "seedance_v20_mini_flow"}]},
])
def test_fast_text_never_overrides_structured_mini(tmp_path, monkeypatch, extra):
    dp = fake([(0, CORRECT, [], {**CREATOR, **extra})], after=1)
    with pytest.raises(UpstreamReplyError) as exc:
        run(dp, tmp_path, monkeypatch)
    assert not exc.value.allow_account_retry and not dp.replies


@pytest.mark.parametrize("key,extra", [
    ("", {}),
    ("seedance_v20_fast_flow", {"commerce_model_data_v1": {"tracking_params": {"model_keys": ["seedance_2_0_mini"]}}}),
    ("seedance_v20_fast_flow", {"ai_creation_tool_list": [
        {"status": 4, "tool_name": "image_to_video", "req_key": "seedance_v20_fast_flow"},
        {"status": 4, "tool_name": "image_to_video", "req_key": "seedance_v20_mini_flow"}]}),
])
def test_model_only_blocks_explicit_conflicts_live_and_recovery(tmp_path, monkeypatch, key, extra):
    dp = fake([(0, CORRECT, [], CREATOR)], after=1, result_key=key, result_ext=extra)
    live = run(dp, tmp_path, monkeypatch)
    recovered = g.fetch_conversation_video(tmp_path/"cookie_state.json", "conv1", output_dir=tmp_path,
                                           expected_model=FAST)
    for result in (live, recovered):
        assert result["local_path"]
        if extra:
            assert "Fast" in result["validation_error"] and "Mini" in result["validation_error"]
        else:
            assert not result["validation_error"] and not result["doubao_receipt"].get("model")
    assert len(dp.initial) == 1 and dp.replies == ["确认生成"]


def test_mini_paid_button_is_not_confirmed(tmp_path, monkeypatch):
    monkeypatch.setattr(g.config, "DOUBAO_ALLOW_PAID", True)
    dp = fake([(0, CORRECT, [{"scene": g.PAID_SCENE}], CREATOR)], after=1)
    with pytest.raises(UpstreamReplyError) as exc:
        run(dp, tmp_path, monkeypatch)
    assert not exc.value.allow_account_retry and not dp.replies


@pytest.mark.parametrize("signal", [
    {"ai_creation_tool_list": [{"tool_name": "image_to_video", "status": 2}]},
    {"commerce_model_data_v1": {"tracking_params": {"model_keys": ["seedance_2_0_fast"]}}},
    {"has_video_gen": "1"},
])
def test_acceptance_before_short_confirmation_suppresses_reply(tmp_path, monkeypatch, signal):
    dp = fake([(0, FIRST, [], PLAIN), (1, CAPABILITY, [], PLAIN)])
    fetch = dp.fetch_single_chain
    turn = []
    def change(*a, **kw):
        if dp.replies:
            turn.append(1)
            if len(turn) == 3:
                dp.script.append((1, "视频正在处理。", [], {**PLAIN, **signal}))
            if len(turn) == 5:
                dp.vid_after = 1
        return fetch(*a, **kw)
    dp.fetch_single_chain = change
    result = run(dp, tmp_path, monkeypatch)
    assert not result["validation_error"] and len(dp.replies) == 1 and dp.replies[0] != "确认生成"


def test_user_ability_change_on_final_read_prevents_confirmation(tmp_path, monkeypatch):
    dp = fake([(0, CORRECT, [], CREATOR)], after=1)
    fetch = dp.fetch_single_chain
    calls = []
    def change(*a, **kw):
        calls.append(1)
        chain = fetch(*a, **kw)
        if len(calls) == 2:
            user = chain["downlink_body"]["pull_singe_chain_downlink_body"]["messages"][0]
            user["ext"] = {"chat_ability": {"ability_type": 17, "ability_param": {"model": "seedance_v2.0_mini"}}}
        return chain
    dp.fetch_single_chain = change
    with pytest.raises(UpstreamReplyError, match="输入模型"):
        run(dp, tmp_path, monkeypatch)
    assert not dp.replies


def test_downgraded_tool_without_vid_before_sparse_card(tmp_path, monkeypatch):
    tool = {"status": 4, "tool_name": "image_to_video", "req_key": "seedance_v20_mini_flow"}
    dp = fake([(0, "已完成", [], {**CREATOR, "ai_creation_tool_list": [tool]})], after=0)
    result = run(dp, tmp_path, monkeypatch)
    assert "Mini" in result["validation_error"] and not dp.replies


def test_usage_receipt_survives_disappearing_creator_turn(tmp_path, monkeypatch):
    usage = {"commerce_model_data_v1": {"tracking_params": {"model_keys": ["seedance_2_0_fast"]}}}
    dp = fake([(0, "视频已受理", [], {**CREATOR, **usage})], result_key="")
    fetch = dp.fetch_single_chain
    def change(*a, **kw):
        chain = fetch(*a, **kw)
        dp.script = []
        dp.vid_after = 0
        return chain
    dp.fetch_single_chain = change
    result = run(dp, tmp_path, monkeypatch)
    assert not result["validation_error"] and not dp.replies


def test_explicit_generation_request_needs_no_special_assistant_name(tmp_path, monkeypatch):
    dp = fake([(0, CORRECT, [], {})], after=1)
    assert run(dp, tmp_path, monkeypatch)["local_path"]
    assert dp.replies == ["确认生成"]


@pytest.mark.parametrize("source", [
    {**PLAIN, "commerce_model_data_v1": {"tracking_params": {"model_keys": ["seedance_2_0_mini"]}}},
    {**CREATOR, "ai_creation_tool_list": [
        {"status": 4, "tool_name": "image_to_video", "req_key": "seedance_v20_mini_flow"}]},
])
@pytest.mark.parametrize("recover", [False, True])
def test_disappearing_mini_receipt_cannot_be_overwritten(tmp_path, monkeypatch, source, recover):
    dp = fake([(0, "视频正在处理", [], source)])
    fetch = dp.fetch_single_chain
    def change(*a, **kw):
        chain = fetch(*a, **kw)
        dp.script = []
        dp.vid_after = 0
        return chain
    dp.fetch_single_chain = change
    if recover:
        from test_doubao_threads import recover as read_once
        watch = g.doubao_threads.Delegation()
        pending = read_once(dp, tmp_path, monkeypatch, delegation=watch)
        assert pending["status"] == "pending"
        result = read_once(dp, tmp_path, monkeypatch, delegation=watch)
    else:
        result = run(dp, tmp_path, monkeypatch)
    assert "Mini" in result["validation_error"] and "Fast" in result["validation_error"]
    assert result["local_path"] and not dp.replies


@pytest.mark.parametrize("question", ["是否继续？", "是否继续生成视频？", "确认生成吗？"])
def test_proposal_is_not_model_usage_evidence(tmp_path, monkeypatch, question):
    text = "本次使用 Seedance 2.0 Fast，" + question
    assert not g.looks_like_accepted(text)
    dp = fake([(0, text, [], CREATOR)], after=0, result_key="")
    result = run(dp, tmp_path, monkeypatch)
    assert not result["validation_error"] and not dp.replies
    assert not result["doubao_receipt"].get("model")


def test_paid_question_never_supplies_model_proof_in_live_or_recovery(tmp_path, monkeypatch):
    text = "本次使用 Seedance 2.0 Fast，今日免费额度已用完，是否使用付费额度继续生成视频？"
    assert g.looks_like_paid_prompt(text) and not g.looks_like_accepted(text)
    dp = fake([(0, text, [], CREATOR)], after=0, result_key="")
    live = run(dp, tmp_path, monkeypatch)
    recovered = g.fetch_conversation_video(tmp_path/"cookie_state.json", "conv1", output_dir=tmp_path,
                                           expected_model=FAST)
    for result in (live, recovered):
        assert not result["validation_error"] and result["local_path"]
        assert not result["doubao_receipt"].get("model")
    assert not dp.replies


def test_feedback_question_does_not_erase_usage_on_finished_card(tmp_path, monkeypatch):
    usage = {"commerce_model_data_v1": {"tracking_params": {"model_keys": ["seedance_2_0_mini"]}}}
    dp = fake([], after=0, result_ext=usage)
    fetch = dp.fetch_single_chain
    def with_feedback(*a, **kw):
        chain = fetch(*a, **kw)
        card = chain["downlink_body"]["pull_singe_chain_downlink_body"]["messages"][-1]
        card["content_block"].append({"content": {"text_block": {"text": "视频已生成。请确认是否满意。"}}})
        return chain
    dp.fetch_single_chain = with_feedback
    live = run(dp, tmp_path, monkeypatch)
    recovered = g.fetch_conversation_video(tmp_path/"cookie_state.json", "conv1", output_dir=tmp_path,
                                           expected_model=FAST)
    for result in (live, recovered):
        assert "Mini" in result["validation_error"] and "Fast" in result["validation_error"]
        assert result["local_path"]
    assert not dp.replies
