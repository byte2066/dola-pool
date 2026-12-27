"""Fast 默认直提和 D+ 的历史反例。仅本地桩，不调用上传或生成服务。"""
import pytest
import requests

from dola_pool.dialogue import doubao_video as video
from dola_pool.dialogue.generation_errors import UpstreamReplyError
from dola_pool.generation import doubao_gen as g, doubao_receipts as receipts
from dola_pool.scheduling import video_quality as quality
from test_doubao_general_confirmation import Flow, OFFER, bound_video, offline, run
from test_doubao_receipts import attached
from test_doubao_reliability import creator_and_chat
from test_doubao_threads import FAST, bot, chain, parent


def transfer_error():
    req = requests.Request("POST", "https://files.invalid/upload/v1/private?token=secret").prepare()
    return requests.exceptions.SSLError("SSLEOFError(8, secret)", request=req)


def test_transfer_aborts_before_submit_without_reposting(tmp_path, monkeypatch):
    dp = Flow([], [])
    dp.normalize_image_paths = lambda paths: paths
    calls = []

    def upload(*args):
        calls.append(args[-1])
        if len(calls) == 2:
            raise transfer_error()
        return {"uri": "uri0"}

    dp.upload_image = upload
    monkeypatch.setattr(g, "_site", lambda: dp)
    with pytest.raises(g.DoubaoTransferEOF) as failed:
        g.generate_doubao_video(
            account="db", prompt="原分镜", ratio="9:16", duration=11, model=FAST,
            cookie_state_path=tmp_path / "state", output_dir=tmp_path,
            reference_image_paths=["a", "private", "c"])
    assert calls == ["a", "private"] and not dp.submits and not dp.replies
    assert str(failed.value) == "参考图上传失败（第2张）: transfer SSLError(SSLEOFError)"
    attempt = dict(error=str(failed.value), outcome="failed")
    assert quality.transfer_eof(attempt)
    assert not quality.transfer_eof(dict(attempt, submit_intent_at=1))
    assert not quality.transfer_eof(dict(attempt, conversation_id="unknown"))


@pytest.mark.parametrize("method,url,stage", [
    ("POST", "/alice/resource/prepare_upload", "prepare"),
    ("GET", "/?Action=ApplyImageUpload", "apply"),
    ("POST", "/?Action=CommitImageUpload", "commit"),
    ("GET", "/upload/v1/secret", "unknown"),
])
def test_transfer_eof_never_inferred_for_other_stages(method, url, stage):
    req = requests.Request(method, "https://files.invalid" + url).prepare()
    err = g._upload_error(requests.exceptions.SSLError("SSLEOFError(8, secret)", request=req), 1)
    assert not isinstance(err, g.DoubaoTransferEOF) and stage in str(err) and "secret" not in str(err)
    assert not quality.transfer_eof(dict(error=str(err), outcome="failed"))
    cert = g._upload_error(requests.exceptions.SSLError("certificate verify failed", request=transfer_error().request), 1)
    assert not isinstance(cert, g.DoubaoTransferEOF)


@pytest.mark.parametrize("promise", [
    "不会更换其他模型。", "不切换模型。", "不使用其他模型。", "全程不切换模型。", "我不更换其他模型。",
    "不会更换其他模型。额外消耗1次生成次数。", "确认后将自动扣一次。", "不会更换其他模型，但另需支付。",
    "本次生成将消耗1次生成次数。", "Seedance 2.0 Fast，不更换模型\n", "不降级。", "图1不使用转场。", "图1未使用特效。", "不按倒序使用全部4张原图。",
])
def test_model_preservation_only_confirms_once(tmp_path, monkeypatch, promise):
    monkeypatch.setattr(g.config, "DOUBAO_ALLOW_PAID", False)
    offer = chain(bot(3, promise + OFFER))
    dp = Flow([offer, offer, chain(parent())], [chain(bound_video())])
    output = run(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and dp.replies == ["确认生成"] and not output["validation_error"]
    assert not output["doubao_paid"]


@pytest.mark.parametrize("change", [
    "不会更换其他模型。但需要你签署协议。", "不会更换其他模型。请先确认服务协议。", "请确认协议后生成。",
    "不会更换其他模型。需自动续费。", "不会更换其他模型。同意隐私政策后提交。",
    "不会更换其他模型。请同意扣减一次生成次数。", "不会更换其他模型。若失败将自动降级。",
    "不会更换其他模型，必须改用另一个模型。", "图2弃用。", "图2删除。", "图4不用。",
    "按相反顺序使用全部4张原图。",
    "不得不更换其他模型。", "不会更换其他模型，但需切换模型。", "不能\n不更换其他模型。",
    "图3不使用。", "参考图5：其他场景。", "图4未绑定。",
    "按倒序使用全部4张原图。", "参考图绑定顺序颠倒。", "\n| 图2 | 道具 | 弃用 |\n",
])
def test_offer_stops_on_real_conflicts(tmp_path, monkeypatch, change):
    dp = Flow([chain(bot(4, change + OFFER))], [])
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and not dp.replies


@pytest.mark.parametrize("change", ["图2至图8", "图1至图7", "图8至图1", "图1至图8、图4", "图1至图8跳过图3"])
def test_full_range_requires_independent_complete_declaration(change):
    complete = "按上传顺序使用全部8张参考图。\n- 参考图使用顺序：图1至图8逐图对应原分镜"
    assert video._reference_sections_match(complete, 8)
    assert not video._reference_sections_match(complete.replace("图1至图8", change), 8)
    assert not video._reference_sections_match(complete.splitlines()[-1], 8)


@pytest.mark.parametrize("refs", [
    ["ref0", "ref1", "ref2", "ref3", ""], ["", "", "", ""],
    ["ref1", "ref0", "ref2", "ref3"], ["ref0", "ref1", "ref2", "ref3", "ref3"],
])
def test_second_read_detects_reordered_or_duplicate_user_attachments(tmp_path, monkeypatch, refs):
    offer = bot(3, OFFER)
    first = chain(attached("ref0", "ref1", "ref2", "ref3"), offer)
    dp = Flow([first, chain(attached(*refs), offer)], [])
    with pytest.raises(UpstreamReplyError, match="参考图不可用"):
        run(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and not dp.replies


@pytest.mark.parametrize("delegated", [False, True])
def test_late_video_is_delivered_on_read_only_recheck(tmp_path, monkeypatch, delegated):
    offer, chat = creator_and_chat("收到，马上按确认好的规格生成。")
    last = chain(parent()) if delegated else chain(*chat["messages"], bound_video())
    dp = Flow([offer, offer, chat, last], [chain(bound_video())])
    result = run(dp, tmp_path, monkeypatch)
    assert dp.reads == 4 and dp.submits == 1 and dp.replies == ["确认生成"]
    assert len(dp.downloaded) == 1 and not result["validation_error"]
    assert result["doubao_receipt"]["binding"] == "verified"


@pytest.mark.parametrize("next_turn", [OFFER, "需要额外付款，是否同意？", "请确认素材授权并开始生成视频。"])
def test_recheck_never_sends_again(tmp_path, monkeypatch, next_turn):
    offer, chat = creator_and_chat("收到，马上按确认好的规格生成。")
    dp = Flow([offer, offer, chat, chain(bot(9, next_turn, agent="Agent-Creation"))], [])
    with pytest.raises(g.DoubaoHandoffTimeout):
        run(dp, tmp_path, monkeypatch)
    assert dp.reads == 4 and dp.submits == 1 and dp.replies == ["确认生成"]


def test_creator_handoff_miss_only_with_confirmation_and_no_execution_evidence():
    attempt = {"error": "确认回复被普通对话接走，保留原会话核对，未重复提交"}
    receipt = {"agent": "Agent-Creation", "confirmed": True, "expected": 2}
    assert receipts._handoff_miss(attempt, receipt)
    for field in (dict(confirmed=False), dict(tool="image_to_video"), dict(model=video.FAST),
                  dict(has_video=True), dict(delegated=True), dict(agent="Agent-GeneralTask")):
        assert not receipts._handoff_miss(attempt, {**receipt, **field})
    assert not receipts._handoff_miss(dict(error="审核拒绝"), receipt)


def test_protocol_error_never_includes_raw_reply_or_local_path():
    for exc in (RuntimeError('TOS upload HTTP 403: {"StoreUri":"secret","token":"secret"}'),
                FileNotFoundError("/private/secret.png")):
        error = g._upload_error(exc, 1)
        assert "secret" not in str(error)
        assert not isinstance(error, g.DoubaoTransferEOF)
