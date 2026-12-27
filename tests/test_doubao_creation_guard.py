"""豆包多轮视频创作的离线会话回放，不访问真实账号。"""
import json
from types import SimpleNamespace

import pytest

from dola_pool.dialogue import dola_responder, upstream_error
from dola_pool.dialogue.generation_errors import UpstreamReplyError, UpstreamGenerationFailed
from dola_pool.generation import doubao_gen as g
from test_doubao import _FakeDP, _gen

FAST = "doubao-seedance-2.0-fast"
GENERAL = {"agent_name": "Agent-GeneralTask", "agent_intention": "multi_agent"}
CREATOR = {"agent_name": "Agent-Creation", "use_creation": "1"}
PLAIN = {"agent_name": "豆包", "agent_intention": "seed_main"}
MINI = """将使用 4 张参考图锁定角色和场景。
- **模型**：seedance 2.0 mini
- **时长**：13 秒
- **比例**：16:9
视频生成消耗较高，确认后将按以上方案开始后台生成。是否按以上参数开始生成视频？"""
CORRECT = MINI.replace("2.0 mini", "2.0 Fast")
REFUSED = "生成的视频可能涉及版权限制，请更换输入内容后重试"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(g.config, "DOUBAO_ALLOW_PAID", False)
    monkeypatch.setattr(dola_responder, "enabled", lambda: False)

    async def unexpected(*args, **kwargs):
        pytest.fail("参数确认、拒稿与纠偏不能交给 AI")
    monkeypatch.setattr(dola_responder.DialogueResponder, "decide", unexpected)


def run(tmp_path, monkeypatch, dp, **kwargs):
    # Limit polling without patching the process clock used by heartbeat workers.
    read = dp.fetch_single_chain
    budget = iter(range(25))
    def bounded(*args, **kw):
        if next(budget, None) is None:
            pytest.fail("超过模拟会话轮询上限")
        return read(*args, **kw)
    dp.fetch_single_chain = bounded
    return _gen(monkeypatch, tmp_path, dp, model=FAST, duration=13, **kwargs)


@pytest.mark.parametrize("agent", [GENERAL, CREATOR, PLAIN])
@pytest.mark.parametrize("ai", [False, True])
def test_fast_only_confirmed_after_corrected_creation(tmp_path, monkeypatch, agent, ai):
    monkeypatch.setattr(dola_responder, "ai_first", lambda: ai)
    dp = _FakeDP([(0, MINI, [], agent), (1, CORRECT, [], CREATOR)], vid_after=2)
    progress = []
    result = run(tmp_path, monkeypatch, dp, on_poll=lambda now, **kw: progress.append(kw.get("progress", "")))
    assert result["local_path"] and len(dp.replies) == 2
    correction, confirm = dp.replies
    assert all(x in correction for x in ("视频创作", "Seedance 2.0 Fast", "13", "16:9"))
    assert correction != "确认生成" and confirm == "确认生成"
    assert all("chat_ability" not in p for p in dp.reply_payloads)
    assert any("Mini" in s and "Fast" in s for s in progress)


@pytest.mark.parametrize("next_text,agent", [(MINI, GENERAL), (CORRECT, GENERAL),
                                             ("确认后我再开始生成视频。", CREATOR),
                                             ("我没有能力生成视频。", PLAIN)])
def test_unresolved_handoff_never_confirms_or_moves_to_another_account(tmp_path, monkeypatch, next_text, agent):
    dp = _FakeDP([(0, MINI, [], GENERAL), (1, next_text, [], agent)])
    with pytest.raises(UpstreamReplyError) as err:
        run(tmp_path, monkeypatch, dp)
    assert not err.value.allow_account_retry and len(dp.replies) == 1
    assert "确认生成" not in dp.replies and "Fast" in dp.replies[0]


def test_plain_to_general_to_creator_only_one_correction(tmp_path, monkeypatch):
    dp = _FakeDP([(0, "是否需要我直接生成视频？", [], PLAIN),
                  (1, MINI, [], GENERAL), (2, CORRECT, [], CREATOR)], vid_after=3)
    assert run(tmp_path, monkeypatch, dp)["local_path"]
    assert len(dp.replies) == 3 and "Fast" in dp.replies[1] and dp.replies[2] == "确认生成"


@pytest.mark.parametrize("text", ["按以上参数开始生成视频吗？", "是否按上述方案开始生成视频？",
                                  "确认后将按以上方案开始后台生成。", "是否按以上参数开始生成视频？"])
def test_parameter_questions(text):
    assert g.looks_like_confirm_request(text)


@pytest.mark.parametrize("text", ["模型：Seedance2.0-Mini", "模型：Mini", "本次使用 Seedance 2.0 Mini",
                                  "模型为 Seedance 2.0 Mini", "模型：Seedance 2.0 Fast，改用 Seedance 2.0 Mini"])
def test_model_variants(text):
    assert "模型" in g.confirm_mismatch(text, duration=13, model_display="Seedance 2.0 Fast")


def test_correct_general_model_does_not_require_creator(tmp_path, monkeypatch):
    dp = _FakeDP([(0, CORRECT, [], GENERAL)], vid_after=1)
    run(tmp_path, monkeypatch, dp)
    assert dp.replies == ["确认生成"]


def test_denial_beats_correction(tmp_path, monkeypatch):
    dp = _FakeDP([(0, "内容审核不通过，无法生成视频。" + MINI, [], GENERAL)])
    with pytest.raises(UpstreamReplyError, match="内容拒绝"):
        run(tmp_path, monkeypatch, dp)
    assert not dp.replies


def test_paid_downgrade_never_confirmed(tmp_path, monkeypatch):
    monkeypatch.setattr(g.config, "DOUBAO_ALLOW_PAID", True)
    dp = _FakeDP([(0, MINI + "将消耗付费额度。是否继续？", [], CREATOR)])
    with pytest.raises(UpstreamReplyError):
        run(tmp_path, monkeypatch, dp)
    assert not dp.replies


@pytest.mark.parametrize("code", ["710022004", "710022002", "429"])
def test_confirmation_rejection_retains_safe_code(tmp_path, monkeypatch, code):
    dp = _FakeDP([(0, CORRECT, [], CREATOR)])
    submit = dp.submit_chat_completion
    def limited(*a, **kw):
        result = submit(*a, **kw)
        if kw.get("conversation_id"):
            return SimpleNamespace(error="rate limited cookie=secret", error_code=code)
        return result
    dp.submit_chat_completion = limited
    with pytest.raises(UpstreamReplyError) as err:
        run(tmp_path, monkeypatch, dp)
    fields = upstream_error.failure_fields(err.value)
    assert fields["failure_code"] == code and not err.value.allow_account_retry
    assert "secret" not in str(err.value) + str(fields)
    assert json.loads(fields["upstream_error"])["reply_error_code"] == code
    assert dp.replies == ["确认生成"]


def test_output_review_keeps_tool_and_code(tmp_path, monkeypatch):
    tool = dict(tool_name="image_to_video", status="5", fail_code="710092006")
    dp = _FakeDP([(0, "本次使用 Seedance 2.0 Fast 生成，视频生成好后通知你。", [], CREATOR),
                  (0, REFUSED, [], {**CREATOR, "ai_creation_tool_list": [tool]})])
    with pytest.raises(UpstreamGenerationFailed) as err:
        run(tmp_path, monkeypatch, dp)
    assert "生成结果审核" in str(err.value) and not err.value.allow_account_retry
    assert upstream_error.failure_fields(err.value)["failure_code"] == "710092006"
    assert not dp.replies


def test_delivered_mini_fails_validation_in_live_and_recovery(tmp_path, monkeypatch):
    dp = _FakeDP([], vid_after=0)
    real = dp.fetch_single_chain
    def delivered(*args):
        chain = real(*args)
        msg = chain["downlink_body"]["pull_singe_chain_downlink_body"]["messages"][-1]
        msg["ext"] = {"ai_creation_tool_list": [{"tool_name": "image_to_video", "status": 4,
                                                "req_key": "seedance_v20_mini_flow"}]}
        return chain
    dp.fetch_single_chain = delivered
    first = run(tmp_path, monkeypatch, dp)
    second = g.fetch_conversation_video(tmp_path/"cookie_state.json", "conv1", output_dir=tmp_path, expected_model=FAST)
    for result in (first, second):
        assert result["local_path"] and "Mini" in result["validation_error"] and "Fast" in result["validation_error"]
    assert not dp.replies


def test_portrait_four_reference_handoff_no_resubmit(tmp_path, monkeypatch):
    proposal = MINI.replace("16:9", "9:16")
    dp = _FakeDP([(0, "要我直接发起视频生成吗？", [], PLAIN),
                  (1, proposal, [], GENERAL),
                  (2, proposal.replace("mini", "Fast"), [], CREATOR)], vid_after=3)
    dp.normalize_image_paths = lambda paths: paths
    dp.upload_image = lambda *args: {"uri": str(args[-1])}
    initial = []
    submit = dp.submit_chat_completion

    def observe(*args, **kwargs):
        if not kwargs.get("conversation_id"):
            initial.append(kwargs)
        return submit(*args, **kwargs)

    dp.submit_chat_completion = observe
    run(tmp_path, monkeypatch, dp, ratio="9:16", reference_image_paths=["a", "b", "c", "d"])
    assert len(initial) == 1 and initial[0]["model"] == "seedance_v2.0"
    assert initial[0]["prompt"] == "x" and initial[0]["video_ability"] is True
    assert [image["uri"] for image in initial[0]["images"]] == ["a", "b", "c", "d"]
    assert "4 张参考图" in dp.replies[1] and "9:16" in dp.replies[1]
    assert dp.reply_images == [[], [], []] and dp.replies[-1] == "确认生成"


@pytest.mark.parametrize("proposal", ["本次使用 Seedance 2.0 Mini，是否按以上参数开始生成视频？",
                                      "将由 Seedance 2.0 Mini 生成，是否按上述方案开始生成视频？"])
def test_model_proposal_is_not_acceptance(tmp_path, monkeypatch, proposal):
    dp = _FakeDP([(0, proposal, [], GENERAL), (1, CORRECT, [], CREATOR)], vid_after=2)
    run(tmp_path, monkeypatch, dp)
    assert "Fast" in dp.replies[0] and dp.replies[1] == "确认生成"


@pytest.mark.parametrize("bad", [CORRECT.replace("16:9", "9:16"), CORRECT.replace("13 秒", "5 秒"),
                                 CORRECT.replace("13 秒", ""), CORRECT.replace("16:9", "")])
def test_incomplete_or_changed_correction_stops(tmp_path, monkeypatch, bad):
    dp = _FakeDP([(0, MINI, [], GENERAL), (1, bad, [], CREATOR)])
    with pytest.raises(UpstreamReplyError, match="创作参数未确认"):
        run(tmp_path, monkeypatch, dp)
    assert len(dp.replies) == 1


def test_newer_input_refusal_cancels_pending_confirmation(tmp_path, monkeypatch):
    dp = _FakeDP([(0, CORRECT, [], CREATOR)])
    read = dp.fetch_single_chain
    calls = []
    def change(*args):
        calls.append(1)
        if len(calls) == 2:
            dp.script.append((0, "输入图片可能涉及版权限制，请更换输入内容后重试", [], CREATOR))
        return read(*args)
    dp.fetch_single_chain = change
    with pytest.raises(UpstreamReplyError, match="输入审核未通过") as err:
        run(tmp_path, monkeypatch, dp)
    assert not dp.replies and not err.value.allow_account_retry
    recovered = g.fetch_conversation_video(tmp_path/"cookie_state.json", "conv1", expected_model=FAST)
    assert recovered["final"] and "输入审核未通过" in recovered["detail"]


def test_unknown_reply_code_preserves_original_conversation(tmp_path, monkeypatch):
    dp = _FakeDP([(0, CORRECT, [], CREATOR)])
    submit = dp.submit_chat_completion
    def unknown(*args, **kw):
        result = submit(*args, **kw)
        if kw.get("conversation_id"):
            return SimpleNamespace(error="cookie=secret", error_code="713456789")
        return result
    dp.submit_chat_completion = unknown
    with pytest.raises(TimeoutError, match="原会话") as err:
        run(tmp_path, monkeypatch, dp)
    assert upstream_error.failure_fields(err.value)["failure_code"] == "713456789"
    assert "secret" not in str(err.value) and dp.replies == ["确认生成"]


@pytest.mark.parametrize("fixed", [True, False])
def test_reply_throttle_pauses_without_switch(tmp_path, monkeypatch, fixed):
    from test_doubao import _pool, _run
    _, pool = _pool(tmp_path, monkeypatch)
    monkeypatch.setattr(g.config, "EGRESS_THROTTLE_MIN_ACCOUNTS", 1)
    monkeypatch.setattr(g.config, "EGRESS_THROTTLE_SECONDS", 60)
    calls = []
    async def reject(account, *args, **kwargs):
        calls.append(account)
        raise g._reply_failure("710022004")
    pool._generate_effective = reject
    if fixed:
        result = _run(pool.test_generate("db1", "x", "9:16", 13, FAST))
        assert not result["ok"] and result["failure_code"] == "710022004"
    else:
        with pytest.raises(UpstreamReplyError, match="710022004"):
            _run(pool.generate_video("x", "9:16", 13, FAST, max_attempts=3))
    assert calls == ["db1"] and pool.used_today("db1") == 0
    assert pool._meta("db1")["throttle_streak"] == 1 and pool.egress_throttle_remaining("db1") > 0


def test_general_paid_without_creator_is_not_authorized(tmp_path, monkeypatch):
    monkeypatch.setattr(g.config, "DOUBAO_ALLOW_PAID", True)
    dp = _FakeDP([(0, "将消耗付费额度。是否继续？", [], GENERAL)])
    with pytest.raises(UpstreamReplyError, match="不确认授权或付费"):
        run(tmp_path, monkeypatch, dp)
    assert not dp.replies


@pytest.mark.parametrize("model", ["Mini", "Fast"])
def test_receipt_before_result_is_read_only(tmp_path, monkeypatch, model):
    accepted = f"本次使用 Seedance 2.0 {model}，将按以上方案开始生成视频。视频生成好后通知你。"
    dp = _FakeDP([(0, accepted, [], CREATOR), (0, CORRECT, [], CREATOR)])
    read = dp.fetch_single_chain
    def wait(*args):
        chain = read(*args)
        dp.vid_after = 0
        return chain
    dp.fetch_single_chain = wait
    result = run(tmp_path, monkeypatch, dp)
    assert not dp.replies and ("Mini" in result["validation_error"]) == (model == "Mini")


@pytest.mark.parametrize("text,buttons,expected", [
    ("将消耗付费额度。是否继续生成？", [], True),
    ("是否按所选参数使用**付费 额度**？", [], True),
    ("是否继续生成？", [None, {"scene": "gen_video_by_downgraded_model"}], True),
    ("是否继续生成？", [{"scene": "other"}], False),
    ("将消耗付费额度。请确认生成视频。", [], False),
    ("本次将消耗付费额度，继续吗？", [], False),
    ("将消耗付费额度，并使用优先生成通道。是否接收提醒？", [], False),
    ("将消耗付费额度，并使用优先生成通道。是否接收提醒？",
     [{"scene": "gen_video_by_downgraded_model"}], True),
])
def test_paid_prompt_matches_upstream_v2121(text, buttons, expected):
    assert g.looks_like_paid_prompt(text, buttons) is expected


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("suffix,paid", [
    ("将消耗付费额度。是否继续生成视频？", True),
    ("是否使用现有订阅额度开始生成视频？", False),
    ("是否使用当前订阅中的付费额度继续生成视频？", True),
    ("请确认使用现有订阅额度生成视频。", False),
    ("将消耗付费额度。请确认生成视频。", False),
    ("车费八十元，房租￥2800，账单显示余额与扣费记录。请确认生成视频。", False),
])
def test_fast_paid_prompt_uses_original_switch(tmp_path, monkeypatch, enabled, suffix, paid):
    monkeypatch.setattr(g.config, "DOUBAO_ALLOW_PAID", enabled)
    text = "模型：Seedance 2.0 Fast，时长：13秒，比例：16:9。" + suffix
    dp = _FakeDP([(0, text, [], CREATOR)], vid_after=1)
    if paid and not enabled:
        with pytest.raises(g.DoubaoQuotaError):
            run(tmp_path, monkeypatch, dp)
        assert not dp.replies
    else:
        assert run(tmp_path, monkeypatch, dp)["doubao_paid"] is paid
        assert dp.replies == ["确认生成"]


def test_paid_switch_never_authorizes_a_combined_purchase(tmp_path, monkeypatch):
    monkeypatch.setattr(g.config, "DOUBAO_ALLOW_PAID", True)
    question = "Seedance 2.0 Fast，请先购买年度会员，是否使用付费额度继续生成视频？"
    dp = _FakeDP([(0, question, [], CREATOR)], vid_after=1)
    with pytest.raises(UpstreamReplyError, match="独立交易"):
        run(tmp_path, monkeypatch, dp)
    assert not dp.replies


def test_submitted_notification_never_reconfirmed(tmp_path, monkeypatch):
    dp = _FakeDP([(0, "视频生成已提交，请确认接收提醒。", [], CREATOR)])
    read = dp.fetch_single_chain
    reads = []
    def delayed(*args):
        # 第二次读链仍只有提醒，不能靠刚好出片避开重复确认。
        reads.append(1)
        if len(reads) == 3:
            dp.vid_after = 0
        return read(*args)
    dp.fetch_single_chain = delayed
    run(tmp_path, monkeypatch, dp)
    assert not dp.replies


def test_changed_turn_must_verify_creator_parameters_again(tmp_path, monkeypatch):
    dp = _FakeDP([(0, MINI, [], GENERAL), (1, CORRECT, [], CREATOR)], vid_after=2)
    read = dp.fetch_single_chain
    reads = []
    def change(*args):
        reads.append(1)
        if len(reads) == 4:
            dp.script.append((1, "请确认生成视频。", [], CREATOR))
        return read(*args)
    dp.fetch_single_chain = change
    with pytest.raises(UpstreamReplyError, match="创作参数未确认"):
        run(tmp_path, monkeypatch, dp)
    assert len(dp.replies) == 1 and "切换到视频创作智能体" in dp.replies[0]
