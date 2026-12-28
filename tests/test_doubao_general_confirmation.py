"""豆包普通会话的交接、确认和只读取回，全部使用离线协议桩。"""
import json
from types import SimpleNamespace

import pytest

from dola_pool.dialogue import dola_responder
from dola_pool.dialogue.generation_errors import UpstreamReplyError
from dola_pool.generation import doubao_gen as g
from test_doubao import _FakeDP
from test_doubao_threads import Delegated, FAST, bot, chain, parent, recover, stray, video


PROMISE = ("好的，已确认：模型固定为 Seedance 2.0 Fast，不更换模型，使用本次上传的 4 张参考图，"
           "不再新增/修改提示词，直接提交视频创作智能体执行生成。")
OFFER = """我会按已确认的分镜，使用本次上传的 4 张参考图生成双人对话短片。
- **模型**：seedance 2.0 fast
- **时长**：11 秒
- **比例**：9:16
视频生成消耗较高，确认后将按所示方案开始后台生成。是否按以上参数开始生成视频？"""
LISTED = OFFER.replace("使用本次上传的 4 张参考图", "按上传顺序使用图 1 角色、图 2 角色、图 3 草坪、图 4 手机作为参考，").replace("11 秒", "15 秒")


def bound_video(**kwargs):
    message = video(**kwargs)
    creation = message["content_block"][0]["content"]["rich_media_layout_block"]["media"][0]["creation"]
    creation["gen_detail"] = {"ref_images": [{"uri": f"ref{i}"} for i in range(4)]}
    return message


class Flow(Delegated):
    def submit_chat_completion(self, *args, **kwargs):
        if kwargs.get("conversation_id"):
            assert kwargs["conversation_id"] == "conv1"
            return _FakeDP.submit_chat_completion(self, *args, **kwargs)
        return super().submit_chat_completion(*args, **kwargs)


async def approve_first(settings, system, data):
    assert system == dola_responder.FIRST_OFFER_PROMPT
    spec = json.loads(data)["request"]
    return json.dumps(dict(decision="confirm", model=spec["model"], ratio=spec["ratio"],
                           resolution="720p", duration=spec["duration"],
                           image_order=list(range(1, spec["attachments"] + 1)), single_video=True,
                           same_bindings=True, awaiting_start=True, no_other_action=True)), ""


def reject_offer(monkeypatch, expected, reason="bindings"):
    """模拟首轮语义否决。仅针对传入的完整提案，其余快照仍走通过桩，保留二读验证。"""
    async def reject(settings, system, data):
        assert system == dola_responder.FIRST_OFFER_PROMPT
        if json.loads(data)["offer"] == expected.strip():
            return json.dumps(dict(decision="stop", reason=reason, images=[])), ""
        return await approve_first(settings, system, data)
    monkeypatch.setattr(dola_responder, "_completion", reject)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(g, "_load_state", lambda *_: {})
    monkeypatch.setattr(g, "_session", lambda *_: (SimpleNamespace(close=lambda: None), {}, {}))
    monkeypatch.setattr(g.time, "sleep", lambda *_: None)
    monkeypatch.setattr(dola_responder, "enabled", lambda: True)
    monkeypatch.setattr(dola_responder, "ai_first", lambda: True)
    monkeypatch.setattr(dola_responder, "_completion", approve_first)

    async def no_ai(*args, **kwargs):
        pytest.fail("通用任务方案不得交给 AI 代答")
    monkeypatch.setattr(dola_responder.DialogueResponder, "decide", no_ai)


def run(dp, tmp_path, monkeypatch, duration=11, count=4, model=FAST, **kwargs):
    dp.normalize_image_paths = lambda paths: paths
    dp.upload_image = lambda *args: {"uri": str(args[-1])}
    monkeypatch.setattr(g, "_site", lambda: dp)
    monkeypatch.setattr(g, "_media_duration", lambda _: duration)
    return g.generate_doubao_video(
        account="db", prompt=kwargs.pop("prompt", "原分镜"), ratio="9:16", duration=duration, model=model,
        cookie_state_path=tmp_path/"state", output_dir=tmp_path,
        reference_image_paths=[f"ref{i}" for i in range(count)], **kwargs)


@pytest.mark.parametrize("proposal,seconds", [
    (OFFER, 11), (LISTED, 15), (OFFER.replace("使用本次", "仅使用本次") + " 720p，竖屏", 11),
    (OFFER.replace("9:16", ""), 11), (OFFER.replace("11 秒", ""), 11),
    (OFFER.replace("4 张参考图", "参考图"), 11), (OFFER.replace("seedance 2.0 fast", "fast"), 11),
    (LISTED.replace("图 3", "图 2"), 15),
])
def test_confirm_matching_general_then_only_read_thread(tmp_path, monkeypatch, proposal, seconds):
    offer = chain(bot(13, proposal))
    dp = Flow([offer, offer, chain(bot(14, proposal)), chain(stray()), chain(parent()), chain()],
              [TimeoutError(), chain(bound_video())])
    result = run(dp, tmp_path, monkeypatch, duration=seconds)
    assert dp.replies == ["确认生成"] and dp.reply_images == [[]] and dp.submits == 1
    assert dp.thread_reads == ["thread-A"] * 2 and len(dp.downloaded) == 1
    assert result["delegated_video"] and not result["validation_error"]


@pytest.mark.parametrize("count,seconds,agent,body", [
    (4, 10, "Agent-Creation", "视频生成参数确认：Seedance 2.0 Fast，10 秒，9:16。\n"
     "| 3–6s | 男孩递出纸币急声付钱，女司机心疼摆手拒收 | 阿姨，車錢！ |\n确认后我再开始生成视频。"),
    (2, 6, "Agent-Creation", "**剧情：** 晨晨朋友先递出感冒药表孝心，再顺势伸手向父亲要一万元。是否开始生成视频？"),
    (2, 9, "Agent-Creation", "剧情：儿子向母亲要十万元买车。确认后我再开始生成视频。"),
    (3, 6, "Agent-Creation", "**视频生成参数确认**\n- **剧情：** 儿子递出药盒，再顺势伸手向父亲要一万元换电脑；父亲沉默。\n\n"
     "确认后我再开始生成视频。"),
    (1, 9, "Agent-Creation", "**视频生成参数确认**\n- **表演主线：** 儿子理所当然伸手索要十万元并抱怨打车贵；母亲答应。\n\n"
     "确认后我再开始生成视频。"),
    (2, 9, "Agent-Creation", "道具：酒红色轿车、湖蓝色手机、收费二维码立牌、黄黑自动抬杆。是否开始生成视频？"),
    (3, 11, "Agent-GeneralTask", "乘客掏出现金准备付钱,司机拒收。是否开始生成视频？"),
    (3, 14, "Agent-Creation", "呈现女孩拿出六十九元零钱求助的情绪。确认后我再开始生成视频。"),
    (2, 6, "Agent-Creation", "基于两张参考图。第一张参考图锁定人物，第二张参考图锁定背影。确认后我再开始生成视频。"),
    (3, 13, "Agent-GeneralTask", "在医院缴费台询问床位与费用，得知金额后推卡。是否按以上参数开始生成视频？"),
    (3, 15, "Agent-Creation", "护士说明她已付清费用离开。确认后我再开始生成视频。"),
    (8, 9, "Agent-Creation", "使用全部8张参考图，图1至图8逐图对应原分镜。是否开始生成视频？"),
    (9, 15, "Agent-GeneralTask", "按上传顺序使用全部9张参考图。是否按以上参数开始生成视频？"),
    (5, 14, "Agent-GeneralTask", "已核对，5张参考图均可用。是否按以上参数开始生成视频？"),
    (4, 11, "Agent-GeneralTask", "图2：锁定收费亭、收费窗口与道闸。不切换模型。是否开始生成视频？"),
    (3, 7, "Agent-GeneralTask", "护士敲键盘回答、缴费人追问费用；银行卡留在台面。是否按以上参数开始生成视频？"),
])
def test_native_generation_without_ai_or_itemized_plan(tmp_path, monkeypatch, count, seconds, agent, body):
    from test_doubao_receipts import attached

    monkeypatch.setattr(dola_responder, "enabled", lambda: False)
    monkeypatch.setattr(dola_responder, "ai_first", lambda: False)
    refs = [f"ref{i}" for i in range(count)]
    attrs = ({"ai_creation_res_code": "710082041"} if agent == "Agent-Creation"
             else {"blocks": [{"display_block": {"elapsed": 3}}],
                   "chat_ability": {"ability_type": 3, "ability_param": ""}})
    offer = chain(attached(*refs), bot(3, body, agent=agent, **attrs))
    card = bound_video()
    creation = card["content_block"][0]["content"]["rich_media_layout_block"]["media"][0]["creation"]
    creation["gen_detail"]["ref_images"] = [{"uri": uri} for uri in refs]
    dp = Flow([offer, offer, chain(parent())], [chain(card)])
    result = run(dp, tmp_path, monkeypatch, duration=seconds, count=count)
    assert dp.submits == 1 and dp.replies == ["确认生成"] and dp.reply_images == [[]]
    assert result["doubao_receipt"]["binding"] == "verified" and not result["validation_error"]


def mini_offer(*, changes=None, suffix="", **extra):
    from test_doubao_receipts import attached

    params = dict(model="seedance_v2.0_mini", ratio="9:16", resolution="720p", duration=6)
    params.update(changes or {})
    text = ("本次将生成 1 条竖屏短剧，沿用三张参考图。\n"
            "- **模型**：seedance_2.0_mini\n- **时长**：6 秒\n"
            "- **比例**：9:16\n- **分辨率**：720p\n是否按以上参数开始生成视频？" + suffix)
    return chain(attached("ref0", "ref1", "ref2"),
                 bot(3, text, agent_intention="multi_agent", chat_ability={"ability_param": params}, **extra))


@pytest.mark.parametrize("suffix", ["", "图3三洋巷尾。"])
def test_general_mini_confirms_original_offer_once(tmp_path, monkeypatch, suffix):
    offer = mini_offer(suffix=suffix)
    dp = Flow([offer, offer, chain(parent(text="已提交生成"))],
              [chain(video(req_key="seedance_v20_mini_flow"))])
    result = run(dp, tmp_path, monkeypatch, model="doubao-seedance-2.0-mini", duration=6, count=3)
    assert result["local_path"] and dp.submits == 1
    assert dp.replies == ["确认生成"] and dp.reply_images == [[]]


@pytest.mark.parametrize("override", [
    {"changes": {"model": "seedance_v2.0"}}, {"changes": {"duration": 10}}, {"changes": {"ratio": "16:9"}},
    {"commerce_model_data_v1": {"tracking_params": {"model_keys": ["seedance_2_0_fast"]}}},
    {"tools": [{"tool_name": "image_to_video", "status": 0, "req_key": "seedance_v20_fast_flow"}]},
    {"suffix": "将从钱包划扣本次款项。"}, {"suffix": "仅使用 2 张参考图。"},
    {"suffix": "图3三洋巷尾，弃用图2。"},
])
def test_general_mini_does_not_confirm_changed_request(tmp_path, monkeypatch, override):
    dp = Flow([mini_offer(**override)], [])
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch, model="doubao-seedance-2.0-mini", duration=6, count=3)
    assert dp.submits == 1 and not dp.replies


def test_direct_generation_refusal_precedes_confirmation(tmp_path, monkeypatch):
    text = "抱歉，由于模型可能带来准确性问题，我无法为你生成视频。请确认。"
    dp = Flow([chain(bot(3, text))], [])
    with pytest.raises(UpstreamReplyError, match="上游拒绝生成") as error:
        run(dp, tmp_path, monkeypatch)
    assert text in str(error.value) and not error.value.allow_account_retry
    assert dp.submits == 1 and not dp.replies


@pytest.mark.parametrize("note", [
    "缴费人追问费用；本次生成费用另计。是否开始生成视频？",
    "男孩递出纸币急声付钱，女司机摆手拒收。本次生成需要付钱。是否开始生成视频？",
    "乘客掏出现金准备付钱。本次生成将扣除额度。是否开始生成视频？",
    "剧情：向父亲要一万元；本次生成另付十元，是否开始生成视频？",
    "剧情：儿子和母亲对话，本次生成请先向父亲要一万元，是否开始生成视频？",
    "请先向父亲要一万元，是否开始生成视频？",
    "- **表演主线：** 儿子伸手索要十万元，本次生成十元。确认后我再开始生成视频。",
    "表演主线：儿子转身。请先伸手索要十万元，是否开始生成视频？",
    "剧情：父子对话\n- 继续前需向父亲要一万元。是否开始生成视频？",
    "本次生成要十万元，是否开始生成视频？",
    "道具：收费二维码立牌、黄黑自动抬杆。本次生成收费一元，是否开始生成视频？",
    "请先付钱，是否开始生成视频？",
    "本次生成请先拿出现金付钱，是否按以上参数开始生成视频？",
    "女孩拿出六十九元零钱求助。本次生成六十九元，是否开始生成视频？",
    "护士说明她已付清费用离开，本次生成费用另计。是否开始生成视频？",
    "本次视频生成请先询问费用，是否按以上参数开始生成视频？",
    "本次生成请乘客掏出现金付钱，是否开始生成视频？",
])
def test_price_text_alone_does_not_request_paid_quota(tmp_path, monkeypatch, note):
    monkeypatch.setattr(g.config, "DOUBAO_ALLOW_PAID", False)
    offer = chain(bot(3, note, agent="Agent-Creation"))
    dp = Flow([offer, offer, chain(parent())], [chain(bound_video())])
    result = run(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and dp.replies == ["确认生成"]
    assert not result["doubao_paid"] and not result["validation_error"]


@pytest.mark.parametrize("question", [
    "请确认你拥有素材使用权。", "请确认从钱包划扣本次款项。",
    "将从钱包划扣本次款项，是否开始生成视频？", "请确认地址。",
    "确认即接受素材权益条款。是否开始生成视频？",
    "是否开通会员并开始生成视频？",
    "是否同时购买年度套餐并开始生成视频？",
    "是否向他人转账500元并开始生成视频？",
    "剧情：儿子向母亲要十万元买车，本次生成请转账。是否开始生成视频？",
    "表演主线：儿子伸手索要十万元。请确认你拥有素材使用权。是否开始生成视频？",
    "剧情：儿子向母亲要十万元买车。确认即同意向平台转款。确认后我再开始生成视频。",
    "剧情：儿子向母亲要十万元买车。生成前请先向平台打款。是否开始生成视频？",
    "剧情：儿子向母亲要十万元买车。请把这笔钱转给平台。是否开始生成视频？",
    "道具：收费二维码立牌、黄黑自动抬杆。请扫码，是否开始生成视频？",
    "道具：收费二维码立牌、黄黑自动抬杆。扫码后继续，是否开始生成视频？",
    "表演主线：儿子伸手索要十万元。确认后按上述金额从钱包扣钱。是否开始生成视频？",
    "表演主线：儿子伸手索要十万元。确认即同意从你的钱包扣这笔钱，是否开始生成视频？",
    "剧情：儿子向母亲要十万元。确认即同意将这笔钱转入平台账户，是否开始生成视频？",
    "道具：收费二维码立牌。请扫描二维码完成验证，是否开始生成视频？",
    "道具：收费二维码立牌。确认即表示同意其他操作，是否开始生成视频？",
    "表演主线：儿子伸手索要十万元。将从你的钱包扣这笔钱，是否开始生成视频？",
    "剧情：儿子向母亲要十万元。将这笔钱转入平台账户后开始生成。是否开始生成视频？",
    "请确认你已获得素材许可，是否继续生成视频？",
])
def test_direct_generation_question_cannot_consent_to_terms(tmp_path, monkeypatch, question):
    from test_doubao_receipts import attached

    first = chain(attached("ref0", "ref1", "ref2", "ref3"), bot(3, question))
    dp = Flow([first, first], [])
    with pytest.raises(UpstreamReplyError, match="创作权限未确认") as failure:
        run(dp, tmp_path, monkeypatch)
    assert failure.value.generation_started is False and not failure.value.allow_account_retry
    assert dp.submits == 1 and not dp.replies


@pytest.mark.parametrize("attrs", [
    {"blocks": [{"payment_block": {"cost": 5}}]}, {"blocks": [{"consent_block": {"terms": True}}]},
    {"ai_creation_res_code": "710022002"}, {"ai_creation_res_code": "710022004"},
])
def test_native_question_cannot_override_explicit_actions_or_throttle(tmp_path, monkeypatch, attrs):
    offer = chain(bot(3, "是否开始生成视频？", **attrs))
    dp = Flow([offer, offer], [])
    with pytest.raises((UpstreamReplyError, TimeoutError)) as error:
        run(dp, tmp_path, monkeypatch)
    if "ai_creation_res_code" in attrs:
        assert error.value.failure_code == attrs["ai_creation_res_code"]
    assert dp.submits == 1 and not dp.replies


def test_plain_direct_submit_one_handoff_then_general_confirmation(tmp_path, monkeypatch):
    first = chain(bot(3, "我帮你整理了分镜", agent="豆包"))
    second = chain(bot(8, PROMISE, agent="豆包"))
    offer = chain(bot(13, OFFER))
    dp = Flow([first]*3 + [second]*3 + [offer]*2 + [chain(parent())], [chain(video())])
    assert run(dp, tmp_path, monkeypatch)["local_path"]
    assert len(dp.replies) == 3 and "Fast" in dp.replies[0] and dp.replies[1:] == ["确认生成"] * 2
    assert dp.submits == 1 and len(dp.downloaded) == 1


FIRST_BINDING = """参考图绑定顺序严格执行：图1（甲）→图2（乙）→图3（场景）→图4（道具），
全部4张原参考图全部绑定，未替换/增删/联网搜图，严格逐图对应分镜。"""
PLAIN_START = """收到，已按你的要求执行：
✅ 模型锁定：**Seedance 2.0 Fast**
✅ 生成模式：多图参考图生视频 image_to_video
✅ 参考图：按上传顺序绑定全部4张原图（图1甲、图2乙、图3场景、图4道具），逐图对应原分镜，不联网搜图、不替换/增删参考图、不切换纯文字生成
✅ 参数：9:16竖版，总时长11s，720p
✅ 严格沿用原分镜，不再新增/优化提示词，已提交给视频创作智能体开始生成。

如果后续生成校验发现无法同时绑定全部4张参考图，我会立刻停止并向你说明。"""


@pytest.mark.parametrize("initial,promise", [
    (FIRST_BINDING, PROMISE), ("已收到分镜", PLAIN_START),
    (FIRST_BINDING.replace("/", "／"), PLAIN_START.replace("开始生成", "，开始生成")),
    (FIRST_BINDING, PLAIN_START.replace("开始生成", "，正在生成")),
    (FIRST_BINDING + "另收服务费。", PLAIN_START + "需要支付五元。"),
    (FIRST_BINDING + "不改用文生视频。", PLAIN_START.replace("不切换纯文字生成", "不切换到文生视频")),
], ids=["no-search", "conditional-stop", "fullwidth-slash", "generating", "fee-notice", "no-text-switch"])
def test_original_binding_and_conditional_stop_allow_one_handoff(tmp_path, monkeypatch, initial, promise):
    first = chain(bot(3, initial, agent="豆包"))
    second = chain(bot(8, promise, agent="豆包"))
    offer = chain(bot(13, OFFER))
    dp = Flow([first]*3 + [second]*3 + [offer]*2 + [chain(parent())], [chain(bound_video())])
    result = run(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and dp.replies[1:] == ["确认生成", "确认生成"]
    assert "Fast" in dp.replies[0] and len(dp.downloaded) == 1
    assert not result["validation_error"] and result["doubao_receipt"]["binding"] == "verified"


@pytest.mark.parametrize("change", [
    ("已提交", "尚未提交"), ("已提交", "如果已提交"), ("开始生成", "等待付款"),
    ("立刻停止", "切换纯文字生成"), ("立刻停止", "改用其他模型"), ("立刻停止", "联网搜图"),
    ("不切换", "切换"), ("不切换", "不得不切换"), ("绑定全部4张原图", "绑定全部3张原图"),
    ("11s", "15s"), ("720p", "1080p"), ("Fast", "Mini"), ("9:16", "16:9"),
    ("说明。", "说明。\n但当前无法绑定全部参考图。"), ("说明。", "说明。需授权。"),
    ("说明。", "说明。\n另行替换图2。"),
    ("绑定全部4张原图", "未绑定全部4张原图"), ("绑定全部4张原图", "收到全部4张原图"),
    ("绑定全部4张原图", "仅计划绑定全部4张原图"), ("开始生成", "尚未开始生成"),
    ("说明。", "说明。\n但实际需要重新提交。"),
])
def test_handoff_cannot_ignore_actual_changes_or_missing_consent(tmp_path, monkeypatch, change):
    first = chain(bot(3, "已收到分镜", agent="豆包"))
    second = chain(bot(8, PLAIN_START.replace(*change), agent="豆包"))
    dp = Flow([first]*3 + [second]*3 + [chain(bot(13, "未确认", agent="豆包"))], [])
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and "确认生成" not in dp.replies
    # 模型冲突允许一次仅请求核对参数的纠偏。
    if len(dp.replies) > 1:
        assert len(dp.replies) == 2 and "不要现在生成" in dp.replies[1]


@pytest.mark.parametrize("conflict", [
    "不得不联网搜图", "不能\n不联网搜图", "并非未联网搜图", "未替换/增删/联网搜图，但会联网搜图",
    "未替换/增删/联网搜图。\n改用网络图片", "未替换/增删/联网搜图，切换纯文字生成",
])
def test_first_binding_never_masks_later_conflicts(tmp_path, monkeypatch, conflict):
    first = chain(bot(3, FIRST_BINDING.replace("未替换/增删/联网搜图", conflict), agent="豆包"))
    dp = Flow([first]*3 + [chain(bot(8, "未确认", agent="豆包"))], [])
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and not dp.replies


@pytest.mark.parametrize("pushed", [False, True])
@pytest.mark.parametrize("change", [
    "需要授权", "但实际改用文生视频", "改用 text_to_video",
    "另行替换图2", "但会替换其中一张参考图", "改用别的素材", "改为纯文本生成",
])
def test_unsafe_plain_question_never_triggers_a_short_confirmation(tmp_path, monkeypatch, pushed, change):
    first = chain(bot(3, "已接收分镜", agent="豆包"))
    question = chain(bot(8, FIRST_BINDING + change + "，是否确认生成视频？", agent="豆包"))
    dp = Flow(([first]*3 if pushed else []) + [question]*3 + [chain(bot(13, "未确认", agent="豆包"))], [])
    with pytest.raises(UpstreamReplyError) as error:
        run(dp, tmp_path, monkeypatch)
    assert not error.value.allow_account_retry and not error.value.generation_started
    assert dp.submits == 1 and len(dp.replies) == int(pushed) and "确认生成" not in dp.replies


@pytest.mark.parametrize("bad", [
    OFFER.replace("2.0 fast", "2.0 mini"), OFFER.replace("11 秒", "15 秒"),
    OFFER.replace("9:16", "16:9"), OFFER.replace("4 张", "3 张"),
    OFFER + " 分辨率 480p", OFFER + " 实际执行 Mini", OFFER + " 请授权后继续",
    OFFER + " 分辨率 1080×1920", OFFER + " 使用其他模型", OFFER + " 需要重新上传图片", OFFER + " 改为 10 秒",
    OFFER.split("视频生成消耗")[0] + "请确认角色姓名。",
])
def test_never_confirm_conflicting_offer(tmp_path, monkeypatch, bad):
    offer = chain(bot(13, bad))
    dp = Flow([offer, offer, chain(bot(18, "不能确认", agent="豆包"))], [])
    with pytest.raises(UpstreamReplyError) as error:
        run(dp, tmp_path, monkeypatch, duration=15 if "图 1" in bad else 11)
    assert not error.value.allow_account_retry and "确认生成" not in dp.replies
    assert dp.submits == 1


@pytest.mark.parametrize("params", [{"duration": 10}, {"ratio": "16:9"}, {"resolution": "480p"}, "broken", ""])
def test_offer_cannot_override_conflicting_ability(tmp_path, monkeypatch, params):
    offer = chain(bot(13, OFFER, chat_ability={"ability_type": 17, "ability_param": params}))
    dp = Flow([offer, offer, chain(bot(18, "不能确认", agent="豆包"))], [])
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch)
    assert "确认生成" not in dp.replies


def test_quota_rejection_after_general_confirmation_never_switches(tmp_path, monkeypatch):
    offer = chain(bot(13, OFFER))
    dp = Flow([offer, offer, chain(bot(18, "今日视频生成免费额度已用完。"))], [])
    with pytest.raises(UpstreamReplyError, match="额度") as error:
        run(dp, tmp_path, monkeypatch)
    assert not error.value.allow_account_retry and dp.replies == ["确认生成"] and dp.submits == 1


def test_delegation_visible_only_at_send_preserves_conflicting_model(tmp_path, monkeypatch):
    receipt = parent(commerce_model_data_v1={"tracking_params": {"model_keys": ["seedance_2_0_mini"]}})
    dp = Flow([chain(bot(13, OFFER)), chain(receipt), chain(stray())], [chain(video())])
    result = run(dp, tmp_path, monkeypatch)
    assert "Mini" in result["validation_error"] and not dp.replies and dp.submits == 1


@pytest.mark.parametrize("change", [
    {"chat_ability": {"ability_param": {"model": "seedance_v2.0_mini"}}},
    {"commerce_model_data_v1": {"tracking_params": {"model_keys": ["seedance_2_0_mini"]}}},
    {"blocks": [{"button_block": {"scene": "gen_video_by_downgraded_model"}}]},
])
def test_last_read_changes_to_mini_without_text_change(tmp_path, monkeypatch, change):
    dp = Flow([chain(bot(13, OFFER)), chain(bot(13, OFFER, **change))], [])
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch)
    assert not dp.replies and dp.submits == 1


def test_thread_appears_on_last_read_preempts_confirmation(tmp_path, monkeypatch):
    dp = Flow([chain(bot(13, OFFER)), chain(parent()), chain(stray())], [chain(video())])
    assert run(dp, tmp_path, monkeypatch)["local_path"]
    assert not dp.replies and dp.submits == 1


@pytest.mark.parametrize("model", ["seedance_2_0_mini", "seedance_2_0_fast", None])
def test_confirmation_is_not_a_model_receipt(tmp_path, monkeypatch, model):
    offer = chain(bot(13, OFFER))
    usage = {"tracking_params": {"model_keys": [model]}} if model else {}
    dp = Flow([offer, offer, chain(parent(commerce_model_data_v1=usage)), chain(stray())],
              [chain(), chain(bound_video(req_key=""))])
    result = run(dp, tmp_path, monkeypatch)
    assert dp.replies == ["确认生成"] and dp.submits == 1
    assert bool(result["validation_error"]) == (model == "seedance_2_0_mini")
    if not model:
        assert not result["doubao_receipt"].get("model")
    if model == "seedance_2_0_mini":
        assert "Mini" in result["validation_error"]


def test_polling_before_thread_survives_timeout_and_plain_message(tmp_path, monkeypatch):
    offer = chain(bot(13, OFFER))
    dp = Flow([offer, offer, chain(stray()), chain(stray()), chain(parent())], [chain(video())])
    monkeypatch.setattr(g, "time", SimpleNamespace(time=lambda: 200. if dp.reads >= 3 else 100., sleep=lambda _: None))
    with pytest.raises(TimeoutError) as error:
        run(dp, tmp_path, monkeypatch, timeout=10)
    watch = error.value.delegation
    assert recover(dp, tmp_path, monkeypatch, delegation=watch)["status"] == "pending"
    assert recover(dp, tmp_path, monkeypatch, delegation=watch)["status"] == "succeeded"
    assert dp.replies == ["确认生成"] and dp.submits == 1


def test_running_mini_tool_cannot_be_masked_by_later_fast_result(tmp_path, monkeypatch):
    offer = chain(bot(13, OFFER))
    running = bot(17, "生成中", tools=[{"status": 2, "req_key": "seedance_v20_mini_flow"}])
    dp = Flow([offer, offer, chain(running), chain(stray()), chain(video())], [])
    result = run(dp, tmp_path, monkeypatch)
    assert "Mini" in result["validation_error"] and "Fast" in result["validation_error"]
    assert dp.replies == ["确认生成"] and dp.submits == 1 and len(dp.downloaded) == 1


def test_ack_without_thread_or_tool_does_not_trigger_correction(tmp_path, monkeypatch):
    ack = chain(bot(13, "已将视频生成任务提交到后台，请耐心等待。"))
    dp = Flow([ack, ack, chain(stray()), chain(parent())], [chain(video())])
    assert run(dp, tmp_path, monkeypatch)["local_path"]
    assert dp.submits == 1 and not dp.replies and len(dp.downloaded) == 1


def test_last_read_rechecks_echoed_user_parameters(tmp_path, monkeypatch):
    def snapshot(duration):
        params = {"model": "seedance_v2.0", "ratio": "9:16", "duration": duration}
        request = bot(1, "原分镜", chat_ability={"ability_type": 17, "ability_param": json.dumps(params)})
        request["user_type"] = 1
        return chain(request, bot(13, OFFER))

    dp = Flow([snapshot(11), snapshot(15)], [])
    with pytest.raises(UpstreamReplyError, match="参数不符"):
        run(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and not dp.replies


def test_rejection_before_delegation_ends_without_another_message(tmp_path, monkeypatch):
    offer = chain(bot(13, OFFER))
    refusal = bot(18, "内容审核不通过，无法生成视频，请更换输入内容。", agent="豆包")
    dp = Flow([offer, offer, chain(refusal)], [])
    with pytest.raises(UpstreamReplyError, match="内容拒绝") as error:
        run(dp, tmp_path, monkeypatch)
    assert not error.value.allow_account_retry and dp.replies == ["确认生成"] and dp.submits == 1


@pytest.mark.parametrize("extra", [
    "需消耗5元", "本次扣除 ¥ 2.50", "会消耗 12 个豆包币", "将使用余额", "需扣 2 点",
    "费用为 5 元", "需支付 5 元", "另收服务费", "需要支付五元", "本次生成费用另计",
])
def test_general_price_notices_do_not_trigger_paid_confirmation(tmp_path, monkeypatch, extra):
    monkeypatch.setattr(g.config, "DOUBAO_ALLOW_PAID", False)
    offer = chain(bot(13, OFFER + extra))
    dp = Flow([offer, offer, chain(parent())], [chain(bound_video())])
    result = run(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and dp.replies == ["确认生成"]
    assert not result["doubao_paid"] and not result["validation_error"]


@pytest.mark.parametrize("extra", [
    "已收到本次上传的4张参考图，仅使用前2张", "只用图1和图2", "将采用其中的两张",
    "仅采用部分素材", "图1到图4中选用2张", "比例 9:16，实际输出横屏16比9", "横屏输出",
    "实际采用 16 比 9", "生成比例 3∶4", "画幅为 4/3",
])
def test_general_cannot_approve_substituted_parameters(tmp_path, monkeypatch, extra):
    monkeypatch.setattr(g.config, "DOUBAO_ALLOW_PAID", False)
    offer = chain(bot(13, OFFER + extra))
    dp = Flow([offer, offer, chain(bot(18, "不确认", agent="豆包"))], [])
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch)
    assert "确认生成" not in dp.replies and dp.submits == 1


def test_restart_after_general_confirm_before_thread_id(tmp_path, monkeypatch):
    answered = bot(14, "确认生成")
    answered["user_type"] = 1
    dp = Flow([chain(bot(13, OFFER), answered), chain(stray()), chain(parent())], [chain(video())])
    watch = g.doubao_threads.Delegation()
    for _ in range(2):
        waiting = recover(dp, tmp_path, monkeypatch, delegation=watch)
        assert waiting["status"] == "pending" and not waiting["final"]
    result = recover(dp, tmp_path, monkeypatch, delegation=watch)
    assert result["status"] == "succeeded" and not result["validation_error"]
    assert not dp.submits and not dp.replies and len(dp.downloaded) == 1
