"""真实生成路径的离线桩。只记阻断类型，不保存第二份提案文本。"""
import pytest

from dola_pool.dialogue.generation_errors import UpstreamReplyError
from dola_pool.generation import request_audit as audit
from test_doubao_general_confirmation import Flow, offline, run, bound_video
from test_doubao_threads import bot, chain, parent


@pytest.fixture
def attempt(monkeypatch):
    row = {"account": "db", "outcome": "running"}
    monkeypatch.setattr(audit, "_current", type(audit._current)("guard_test", default=row))
    return row


@pytest.mark.parametrize("action,reason", [
    ("是否同意开启自动扣款？", "transaction"),
    ("请提前为账户充值。", "transaction"),
    ("请启用代扣。", "transaction"),
    ("确认后将启用免密支付。", "transaction"),
    ("充值后才能继续。", "transaction"),
    ("充值 10 元后继续生成视频。", "transaction"),
    ("开通会员并确认。", "transaction"),
    ("无需充值。确认即支付10元。", "transaction"),
    ("请先进行身份核验。", "identity"),
    ("请提供验证码。", "identity"),
    ("请确认你已拥有使用权。", "consent"),
    ("请同意隐私条款。", "consent"),
    ("请重新上传。", "other_action"),
    ("请扫码。", "other_action"),
])
def test_separate_action_not_confirmed(action, reason, attempt, tmp_path, monkeypatch):
    offer = chain(bot(3, f"剧情：角色给父亲十万元。{action}是否按上述配置开始生成视频？", agent="Agent-Creation"))
    dp = Flow([offer, offer], [])
    with pytest.raises(UpstreamReplyError, match="创作权限未确认") as caught:
        run(dp, tmp_path, monkeypatch)
    assert not caught.value.allow_account_retry and not caught.value.generation_started
    assert dp.submits == 1 and not dp.replies and attempt["confirmation_guard"] == reason
    assert action not in str(attempt)


@pytest.mark.parametrize("card", ["payment", "consent"])
def test_card_cannot_be_answered_by_direct_confirmation(card, attempt, tmp_path, monkeypatch):
    offer = chain(bot(3, "是否开始生成视频？", blocks=[{card+"_block": {"cost": 3}}]))
    dp = Flow([offer, offer], [])
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch)
    assert attempt["confirmation_guard"] == card+"_card"
    assert dp.submits == 1 and not dp.replies


def test_story_prop_not_authorization(attempt, tmp_path, monkeypatch):
    offer = chain(bot(3, "道具：收费立牌、银行卡。剧情：儿子向父亲要十万元。无需充值即可生成。是否按上述配置开始生成视频？"))
    dp = Flow([offer, offer, chain(parent())], [chain(bound_video())])
    result = run(dp, tmp_path, monkeypatch)
    assert result["local_path"] and dp.submits == 1 and dp.replies == ["确认生成"]
    assert not result["doubao_paid"] and "confirmation_guard" not in attempt


def test_no_unrecognized_or_late_diagnostics(attempt):
    audit.note_confirmation_guard("other private text")
    attempt["outcome"] = "failed"
    audit.note_confirmation_guard("identity")
    assert "confirmation_guard" not in attempt


@pytest.mark.parametrize("action", ["请先确认用户协议。", "请完成实名认证。", "请先购买年度会员。"])
def test_paid_switch_only_recognizes_usage(action, tmp_path, monkeypatch):
    from test_doubao_creation_guard import CREATOR, _FakeDP, g, run as create

    monkeypatch.setattr(g.config, "DOUBAO_ALLOW_PAID", True)
    question = f"Seedance 2.0 Fast，{action}是否使用付费额度继续生成视频？"
    dp = _FakeDP([(0, question, [], CREATOR)], vid_after=1)
    with pytest.raises(UpstreamReplyError, match="创作权限未确认"):
        create(tmp_path, monkeypatch, dp)
    assert not dp.replies


@pytest.mark.parametrize("prefix", ["请扫码登录。", "请同意隐私声明。", "请先完成实名认证。"])
def test_material_switch_not_valid_for_extra_action(tmp_path, monkeypatch, prefix, attempt):
    from test_doubao_final_failure import (
        AUTH_TEXT, AUTH_EXT, CARD_BUTTON, CONFIRM, FREE_ACCEPTED, _FakeDP,
        _gen, doubao_gen, no_ai, with_raw_request,
    )

    from dola_pool.dialogue import dola_responder

    no_ai(monkeypatch)
    monkeypatch.setattr(dola_responder, "ai_first", lambda: False)
    monkeypatch.setattr(doubao_gen.config, "DOUBAO_CONFIRM_MATERIAL_AUTH", True)
    dp = with_raw_request(_FakeDP([(0, CONFIRM, []), (1, prefix+AUTH_TEXT, [CARD_BUTTON], AUTH_EXT),
                                   (2, FREE_ACCEPTED, [])], vid_after=2))
    with pytest.raises(UpstreamReplyError, match="创作权限未确认"):
        _gen(monkeypatch, tmp_path, dp)
    assert dp.replies == ["确认生成"] and attempt["confirmation_guard"] in ("identity", "other_action", "consent")
