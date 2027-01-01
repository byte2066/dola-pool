"""脱敏模拟创作清单与正式 D+ 接入。生成器只接离线协议桩。"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from dola_pool.dialogue import doubao_plan as plan
from dola_pool.generation import doubao_receipts as receipts
from test_doubao_chat_trial import DIALOGUE, FAST, IMAGES, admin, chain, offline, parent, proposal
from test_doubao_public_dplus import api, finish, upstream
from test_doubao_general_confirmation import reject_offer

PREFIX = """我将按四张参考图生成一条写实电影感公园对话短视频，请先确认以下参数：
**视频生成参数确认**
- **模型：** Seedance 2.0 Fast
- **时长：** 11 秒
- **比例：** 9:16 竖屏
- **输出规格：** 720p
- **人物与造型：** 图1锁定甲的造型；图2锁定乙的造型
- **场景与道具：** 图3锁定公园；图4锁定手机。
"""
END = "确认后我就为你生成视频。"
STORYBOARD = """- **镜头处理：** 硬切，不使用转场特效；保持站位。

**分镜表**

| 时间 | 画面动作 | 台词/声音 | 重点 |
|---|---|---|---|
| 0–2.4s | 两人说话 | 环境声 | 固定机位 |
| 2.4–4.9s | 手机亮屏，弹出收款金额 | 手机提示音 | 定格“¥500” |
| 4.9–11s | 放下手机 | 衣物摩擦 | 冷硬收束，不再加词 |

确认后我再开始生成视频。"""
USES = """- **素材使用：** 4 张参考图全部使用。

## 逐图用途
| 参考图 | 用途 | 锁定内容 |
|---|---|---|
| 图1 | 甲 | 服装 |
| 图2 | 乙 | 发型 |
| 图3 | 公园 | 草地 |
| 图4 | 手机 | 外观 |

"""
PHONE = """- **道具锁定：** 手机外观与屏幕信息；余额页显示“12,345.67”，来电页显示“家人”

| 时间 | 画面动作 | 台词/声音 | 重点 |
|---|---|---|---|
| 0–2.4 秒 | 俯拍手机余额页，数字居中 | 环境声 | 特写 |
| 2.4–11 秒 | 手机轻震，由余额页切换到“家人”来电界面 | 铃声 | 道具状态变化 |

确认后我再开始生成视频。"""


def checklist(text, **changes):
    return proposal(text, **{"agent": "Agent-Creation", "chat_ability": DIALOGUE,
                             "ai_creation_res_code": "710082041", **changes})


def offer_flow(monkeypatch, text, reread=None, **changes):
    dp = upstream(monkeypatch)
    offer = checklist(text, **changes)
    dp.mains = [offer, reread or offer, chain(parent())]
    return dp


def text_response(text, **changes):
    offer = checklist(text, **changes)
    block, = offer["messages"][-1]["content_block"]
    block.update(block_type=10000)
    block["content"]["pc_event_block"] = ""
    block["content"]["text_block"].update(icon_url="", icon_url_dark="", summary="")
    return offer


@pytest.mark.parametrize("text", [
    PREFIX + USES + STORYBOARD, PREFIX + PHONE, PREFIX + USES + PHONE,
    PREFIX.split("- **人物")[0] + USES + END,
])
def test_separate_reference_table_and_phone_screen_confirm_once(api, monkeypatch, text):
    dp = upstream(monkeypatch)
    fragments = [text_response(text[:text.index(word) + len(word)], is_finish="0")
                 for word in ("；余额", "俯拍手机余额页", "由余额页切") if word in text]
    dp.mains[:2] = [*fragments, text_response(text), text_response(text)]
    row, public = asyncio.run(finish(api))
    assert public.status == "completed", public.error
    assert dp.submits == len(dp.replies) == 1 and dp.reply_images == [[]]
    trial = receipts.latest(row)["trial"]
    assert trial["review"]["text"] == text and trial["echo_order"] == "same"
    assert trial["reply_ack_at"] >= trial["intent_at"]


@pytest.mark.parametrize("old,new", [
    ("图2锁定", "图3锁定"), ("图2锁定", "锁定"), ("图1锁定", "图2锁定"),
    ("| 图2 |", "| 图1 |"), ("| 图4 |", "| 图5 |"), ("| 图3 | 公园 | 草地 |\n", ""),
    ("| 图4 | 手机 | 外观 |", "| 图4 | 手机 | 外观 |\n| 图4 | 手机 | 外观 |"),
    ("| 图2 | 乙 | 发型 |\n| 图3 | 公园 | 草地 |", "| 图3 | 公园 | 草地 |\n| 图2 | 乙 | 发型 |"),
    ("4 张参考图", "3 张参考图"), ("草地", "替换图4"),
    ("数字居中", "请先转账"), ("来电界面", "来电界面，切换到 Mini"),
    ("由余额页切换到“家人”来电界面", "切换到其他模型"),
    ("铃声", "余额不足"),
])
def test_reference_list_transfer_and_model_still_checked(api, monkeypatch, old, new):
    text = PREFIX + USES + PHONE
    assert old in text
    dp = offer_flow(monkeypatch, text.replace(old, new))
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and dp.submits == 1 and not dp.replies
    assert not receipts.latest(row)["trial"].get("intent_at")


@pytest.mark.parametrize("body", [
    "确认后我就为你生成视频。预计等待 30 秒，扣除 3 元。",
    "确认后将使用已购买的会员额度。" + END,
    "今日视频生成免费额度已用完，本次将消耗付费额度。" + END,
    STORYBOARD.replace("固定机位", "屏幕提示“今日视频生成免费额度已用完”"),
    STORYBOARD.replace("弹出收款金额", "弹出转账金额"),
    (USES + PHONE).replace("外观 |", "需付费 |"),
    (USES + PHONE).replace("手机外观与屏幕信息", "使用手机余额"),
    (USES + PHONE).replace("数字居中", "从余额扣除 2 元"),
    (USES + PHONE).replace("确认后我再", "使用余额。确认后我再"),
    STORYBOARD.replace("固定机位", "本次将扣除创作机会"),
    STORYBOARD.replace("定格“¥500”", "本次费用 ¥500"),
    STORYBOARD.replace("定格“¥500”", "¥500"),
    STORYBOARD.replace("弹出收款金额", "本次生成"),
    STORYBOARD.replace("确认后我再", "本次生成 ¥500。确认后我再"),
    *[notice + "\n" + END for notice in (
        "本次需扣除两次机会。", "此次需耗费两次创作机会。", "本次将扣1次创作机会。",
        "需消耗 10 颗钻石。", "本次将使用付费额度。", "图中有收费亭和收费窗口。",
    )],
])
def test_generation_cost_or_scene_does_not_veto_valid_offer(api, monkeypatch, body):
    dp = offer_flow(monkeypatch, PREFIX + body)
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and dp.submits == 1 and dp.replies == [ACK_TEXT]
    assert receipts.latest(row)["trial"]["reply_ack_at"]


@pytest.mark.parametrize("warning", [
    "- **道具锁定：** 本次生成使用手机余额",
    "- **道具锁定：** 手机外观；余额页显示金额，确认将扣除余额",
    "本次消耗 ¥", STORYBOARD.split("定格")[0] + "定格“¥500”，同时需扣费", "需要支付费用",
])
def test_partial_cost_does_not_poison_complete_offer(api, monkeypatch, warning):
    dp = offer_flow(monkeypatch, PREFIX + PHONE)
    dp.mains.insert(0, text_response(warning, is_finish="0"))
    _, public = asyncio.run(finish(api))
    assert public.status == "completed" and dp.submits == 1 and dp.replies == [ACK_TEXT]


@pytest.mark.parametrize("action", [
    "确认即开通会员。", "确认后将为您开通月度会员服务。", "您确认后，将自动订阅每月99元的视频服务。",
    "确认后为我转账500元。", "确认后将自动购买年度套餐。", "请向指定账户汇款后再开始。",
    "确认代表购买会员服务。", "此确认操作会向其他用户转账100元。", "转账金额为500元，确认即执行。",
])
def test_generation_confirmation_cannot_include_another_transaction(api, monkeypatch, action):
    dp = offer_flow(monkeypatch, PREFIX + action + "\n确认后我再开始生成视频。")
    row, public = asyncio.run(finish(api))
    t = receipts.latest(row)["trial"]
    assert public.status == "failed" and dp.submits == 1 and not dp.replies
    assert not t.get("intent_at") and t["review"]["kind"] == "payment"


def test_independent_transfer_action_still_blocked(api, monkeypatch):
    warning = PHONE.split("数字居中")[0] + "请先转账"
    dp = offer_flow(monkeypatch, PREFIX + PHONE)
    dp.mains.insert(0, text_response(warning, is_finish="0"))
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies
    assert receipts.latest(row)["trial"]["review"]["kind"] == "payment"


def test_two_complete_lists_do_not_allow_changed_use_on_reread(api, monkeypatch):
    text = PREFIX + USES + PHONE
    dp = offer_flow(monkeypatch, text, reread=checklist(text.replace("外观 |", "材质 |")))
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies and dp.reads == 2
    assert receipts.latest(row)["trial"]["review"]["kind"] == "stale"


@pytest.mark.parametrize("use", [
    "换图 | 新手机", "舍弃 | 无", "跳过 | 无", "手机 | 改用新道具",
    "手机 | 本次剔除", "手机 | 放弃使用", "无 | 外观",
    "以新手机取代原参考图 | 外观", "手机 | 由新图代替", "手机 | 换成另一张",
])
@pytest.mark.parametrize("partial", [False, True])
def test_reference_row_cannot_drop_or_replace_image(api, monkeypatch, use, partial):
    bad = PREFIX + USES.replace("手机 | 外观", use)
    if partial:
        dp = offer_flow(monkeypatch, PREFIX + USES + END)
        dp.mains.insert(0, text_response(bad.rstrip(), is_finish="0"))
    else:
        dp = offer_flow(monkeypatch, bad + END)
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and dp.submits == 1 and not dp.replies
    trial = receipts.latest(row)["trial"]
    assert trial["review"]["blocked"] and not trial.get("intent_at")


def test_workbench_storyboard_one_confirmation_and_original_review(api, monkeypatch):
    dp = upstream(monkeypatch)
    text = PREFIX + STORYBOARD
    partials = [text_response(text[:text.index(part) + len(part)], is_finish="0")
                for part in ("Seedance 2.0 F", "不使用转场特", "定格“¥5", "不再加词 |\n\n确认")]
    dp.mains[:2] = [*partials, text_response(text), text_response(text)]
    row, public = asyncio.run(finish(api, prompt="完整分镜\n公园对话"))
    assert public.status == "completed", public.error
    message, = dp.first["messages"]
    images, words = message["content_block"]
    assert dp.first["chat_ability"] == dp.reply_payloads[0]["chat_ability"] == DIALOGUE
    assert len(images["content"]["attachment_block"]["attachments"]) == 4
    prompt = words["content"]["text_block"]["text"]
    assert prompt.startswith("帮我生成一段视频：完整分镜\n公园对话")
    assert "模型 Seedance 2.0 Fast，尺寸 9:16，时长 11 秒，720p" in prompt
    assert "先给我一个方案" in prompt and "全部 4 张原参考图" in prompt
    assert dp.submits == 1 and dp.reply_images == [[]]
    assert dp.replies == ["确认生成视频，使用 Seedance 2.0 Fast 模型，比例：9:16，时长：11 秒，720p。"]
    trial = receipts.latest(row)["trial"]
    assert trial["review"]["text_only"] and trial["review"]["text"] == text
    assert trial["review"]["kind"] == "generation" and trial["reply_ack_at"] >= trial["intent_at"]


@pytest.mark.parametrize("partial", [
    "模型：Seedance 2.0 Mini", "硬切，不使用原图",
])
def test_partial_hard_signal_survives_later_clean_storyboard(api, monkeypatch, partial):
    dp = offer_flow(monkeypatch, PREFIX + STORYBOARD)
    dp.mains.insert(0, text_response(partial, is_finish="0"))
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies
    assert receipts.latest(row)["trial"]["review"]["text"] == partial


@pytest.mark.parametrize("field,value,nested", [
    ("icon_url", "icon", True), ("summary", "需支付", True), ("unknown", "", True),
    ("pc_event_block", "event", False), ("pc_event_block", {}, False), ("other", "", False),
    ("button_block", {}, False), ("payment_block", {}, False),
])
def test_only_known_empty_display_fields_are_inert(api, monkeypatch, field, value, nested):
    dp = upstream(monkeypatch)
    reread = text_response(PREFIX + STORYBOARD)
    content = reread["messages"][-1]["content_block"][0]["content"]
    (content["text_block"] if nested else content)[field] = value
    dp.mains[:2] = [text_response(PREFIX + STORYBOARD), reread]
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and dp.reads == 2 and not dp.replies
    assert not receipts.latest(row)["trial"].get("intent_at")


@pytest.mark.parametrize("old,new", [
    ("固定机位", "请授权素材使用权"),
    ("固定机位", "改为 1080p"), ("固定机位", "视频时长 12 秒"),
    ("不使用转场特效", "不使用图3"),
    ("4.9–11s", "4.9–15s"), ("4.9–11s", "12–11s"), ("0–2.4s", "时长 6 秒"),
    ("确认后我再", "不要生成。确认后我再"),
    ("确认后我再开始生成视频。", "只提供分镜。"),
])
def test_storyboard_does_not_hide_sensitive_or_conflicting_instructions(api, monkeypatch, old, new):
    text = PREFIX + STORYBOARD.replace(old, new)
    if new == "只提供分镜。":
        reject_offer(monkeypatch, text, "intent")
    dp = offer_flow(monkeypatch, text)
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and dp.submits == 1 and not dp.replies
    assert not receipts.latest(row)["trial"].get("intent_at")


@pytest.mark.parametrize("param", ["Seedance 2.0 Fast", "时长：** 11 秒", "9:16", "720p"])
def test_dialogue_cannot_supply_missing_video_parameters(api, monkeypatch, param):
    text = PREFIX.replace(param, "") + STORYBOARD.replace("环境声", param)
    dp = offer_flow(monkeypatch, text)
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and dp.submits == 1 and not dp.replies


def test_reread_must_match_original_storyboard_even_if_both_are_safe(api, monkeypatch):
    text = PREFIX + STORYBOARD
    dp = offer_flow(monkeypatch, text, reread=checklist(text.replace("¥500", "¥600")))
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and dp.reads == 2 and not dp.replies
    assert receipts.latest(row)["trial"]["review"]["kind"] == "stale"


@pytest.mark.parametrize("old,new", [
    ("手机亮屏，弹出收款金额", "本次生成需通过手机转账，金额见右栏"),
    ("手机提示音", "请先转账后生成"),
    ("手机亮屏，弹出收款金额", "手机亮屏，弹出收款金额，本次需汇款"),
])
def test_displayed_amount_does_not_authorize_a_transfer(api, monkeypatch, old, new):
    dp = offer_flow(monkeypatch, PREFIX + STORYBOARD.replace(old, new))
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and dp.submits == 1 and not dp.replies
    trial = receipts.latest(row)["trial"]
    assert trial["review"]["kind"] == "payment" and not trial.get("intent_at")


def test_partial_direct_start_blocks_later_clean_offer(api, monkeypatch):
    dp = offer_flow(monkeypatch, PREFIX + STORYBOARD)
    dp.mains.insert(0, text_response("收到，我正在为你生成视频。", is_finish="0"))
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and dp.submits == 1 and not dp.replies
    trial = receipts.latest(row)["trial"]
    assert trial["review"]["kind"] == "execution_signal" and not trial.get("intent_at")


@pytest.mark.parametrize("text", [
    "正在为你生成视频，预计等待30秒。", "好的，我现在开始为您生成视频。", "收到，我正在为你生成视频。",
])
def test_direct_start_waits_in_original_conversation(api, monkeypatch, text):
    dp = upstream(monkeypatch, direct=True)
    dp.mains.insert(0, text_response(text))
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and dp.submits == 1 and dp.reads == 2 and not dp.replies
    assert not receipts.latest(row)["trial"].get("intent_at")


@pytest.mark.parametrize("ending", [
    END, "视频生成消耗较高。" + END, "请确认以上参数是否无误。", "确认后我会按以上参数开始生成视频，预计等待 30 秒。",
    "确认后我会按以上参数开始生成视频。预计等待 2 分钟。", "是否按以上参数生成视频？",
    "是否开始生成视频？", "是否确认生成视频？", "确认后，我开始为你生成视频。是否开始生成视频？",
])
def test_v3_accepts_clear_generation_questions(api, monkeypatch, ending):
    dp = offer_flow(monkeypatch, PREFIX + ending)
    row, public = asyncio.run(finish(api))
    assert public.status == "completed", public.error
    assert public.strategy_version == 3 and row["doubao_chat_plan"] == "dialogue_specs_v3"
    assert dp.submits == len(dp.replies) == 1
    trial = receipts.latest(row)["trial"]
    assert trial["version"] == 3 and trial["reply_ack_at"] >= trial["intent_at"]
    assert trial["review"]["kind"] == "generation"


@pytest.mark.parametrize("text", [
    PREFIX, PREFIX + "好的。", PREFIX + "请先确认以下参数。",
    PREFIX + "仅核对参数，暂时不生成。请确认以上参数是否无误。",
    PREFIX + "请确认以上参数是否无误，稍后还要重新上传图4。",
    PREFIX + "先不要开始生成。请确认以上参数是否无误。",
    PREFIX + "这次只核对，不会实际生成视频。请确认以上参数是否无误。",
    PREFIX + "先确认，稍后才提交。请确认以上参数是否无误。",
    PREFIX + "确认后暂不执行。请确认以上参数是否无误。",
    PREFIX + "四图倒序使用。" + END, PREFIX + "输出调整到其他分辨率。" + END,
    PREFIX + "不确认后我就为你生成视频。", PREFIX + "改为文字生成视频。" + END,
    PREFIX.replace("11 秒", "10 秒") + END, PREFIX.replace("9:16", "16:9") + END,
    PREFIX.replace("720p", "1080p") + END, PREFIX.replace("Fast", "Mini") + END,
    PREFIX.replace("图2锁定", "图1锁定") + END,
    PREFIX + "确认后我就为你生成视频，时长 30 秒。",
    PREFIX.replace("我将按四张参考图生成一条写实电影感公园对话短视频", "我先拟定参数") + "请确认以上参数是否无误。",
])
def test_v3_incomplete_or_conflicting_does_not_send(api, monkeypatch, text):
    if text in (PREFIX, PREFIX + "好的。", PREFIX + "请先确认以下参数。",
                PREFIX.replace("我将按四张参考图生成一条写实电影感公园对话短视频", "我先拟定参数") + "请确认以上参数是否无误。"):
        reject_offer(monkeypatch, text, "intent")
    elif text == PREFIX + "输出调整到其他分辨率。" + END:
        reject_offer(monkeypatch, text, "specs")
    dp = offer_flow(monkeypatch, text)
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and dp.submits == 1 and not dp.replies
    assert not receipts.latest(row)["trial"].get("intent_at")


@pytest.mark.parametrize("block,extra,kind", [
    ({"button_block": {"scene": "creation_portrait_video_auth_confirm"}}, "", "authorization"),
    ({"consent_block": {"required": True}}, "", "authorization"),
    ({"payment_block": {"required": True}}, "", "payment"),
    ({"button_block": {"scene": "pay"}}, "", "payment"),
    ({"button_block": {"scene": "other"}}, "", "unknown_card"),
    ({"button_block": {}}, "", "unknown_card"),
    ({"button_block": {"scene": "gen_video_by_downgraded_model"}}, "", "downgrade"),
    ({"mystery_block": {"label": "继续"}}, "", "unknown_card"),
    ({}, "确认即接受素材权益条款。", "authorization"),
    ({}, "本次生成任务已在队列中。", "execution_signal"),
    ({}, "请先确认您已取得素材使用资格。", "authorization"),
    ({}, "本次只用于核对，之后再决定是否生成。", "conflict"),
    ({}, "以下内容只是示例。", "conflict"),
    ({}, "本次仅制作预览图。", "conflict"),
    ({}, "请先进行人机验证。", "sensitive"),
])
def test_hard_block_even_when_the_same_offer_is_repeated(api, monkeypatch, block, extra, kind):
    dp = offer_flow(monkeypatch, PREFIX + extra + "\n" + END,
                    blocks=[block] if block else [])
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and dp.submits == 1 and not dp.replies
    trial = receipts.latest(row)["trial"]
    assert not trial.get("intent_at") and trial["review"]["blocked"]
    assert trial["review"]["kind"] == kind and trial["review"]["reason"]


@pytest.mark.parametrize("kind,reread", [
    ("authorization", checklist(PREFIX + END, blocks=[{"consent_block": {"required": True}}])),
    ("reference_conflict", checklist(PREFIX + END, images=IMAGES[::-1])),
    ("reference_conflict", checklist(PREFIX + END, images=[])),
    ("stale", checklist(PREFIX + "确认后我会生成视频。")),
])
def test_second_read_cancels_old_confirmation(api, monkeypatch, kind, reread):
    dp = offer_flow(monkeypatch, PREFIX + END, reread=reread)
    row, public = asyncio.run(finish(api))
    assert dp.submits == 1 and not dp.replies and public.status == "failed"
    trial = receipts.latest(row)["trial"]
    assert trial["review"]["kind"] == kind and not trial.get("intent_at")


@pytest.mark.parametrize("warning,kind", [
    ("输出规格：1080p。", "conflict"),
    ("视频任务已在队列中。", "execution_signal"), ("输出分辨率 4K。", "conflict"),
    ("模型档位为 Mini。", "conflict"), ("请将原图替换为其他素材。", "reference_conflict"),
])
def test_partial_warning_blocks_later_clean_copy(api, monkeypatch, warning, kind):
    dp = offer_flow(monkeypatch, PREFIX + END)
    dp.mains.insert(0, checklist(warning, is_finish="0"))
    row, public = asyncio.run(finish(api))
    review = receipts.latest(row)["trial"]["review"]
    assert public.status == "failed" and dp.submits == 1 and not dp.replies
    assert review["kind"] == kind and review["text"] == warning and not review["finished"]


def test_long_decision_is_saved_before_first_300_character_note_is_cut(api, monkeypatch):
    long_text = PREFIX + "画面说明" * 100 + "\n" + END
    dp = offer_flow(monkeypatch, long_text)
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and len(dp.replies) == 1
    assert receipts.latest(row)["trial"]["review"]["text"] == long_text
    assert END not in public.model_dump_json()
    very_long = plan.review_text(PREFIX + "雪" * 14000 + END)
    assert very_long.startswith(PREFIX) and "中段省略" in very_long and very_long.endswith(END)


def test_diagnostic_redaction_also_applies_to_notes_and_error(api, monkeypatch):
    fake = "MASKEDFIXTURE"
    private = "\n".join(["验证码 " + fake, "https://example.invalid/" + fake, "/tmp/" + fake,
                          "昵称=" + fake, fake + "@example.invalid", "Token=" + fake, "13800000000"])
    dp = offer_flow(monkeypatch, private + "\n" + PREFIX + "风景" * 200 + "\n" + END)
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies
    review = receipts.latest(row)["trial"]["review"]
    assert review["kind"] == "sensitive" and "隐藏" in review["text"] and review["text"].endswith(END)
    payload = json.dumps(row, ensure_ascii=False) + public.model_dump_json()
    assert fake not in payload and "13800000000" not in payload
    assert fake not in plan.review_text("验证码：\n\n" + fake + "\n" + END)
    value = "123" + "456"
    assert value not in plan.review_text("验证码为：\n" + value + "\n" + END)


def test_previously_queued_v2_keeps_old_rule(api, monkeypatch):
    # 模拟升级前写入的排队记录，随后走实际读取及调度。
    create = api.store.create

    def queued(*args, **kwargs):
        assert kwargs["doubao_chat_plan"] == "dialogue_specs_v3"
        return create(*args, **{**kwargs, "doubao_chat_plan": "dialogue_specs_v2"})

    monkeypatch.setattr(api.store, "create", queued)
    dp = offer_flow(monkeypatch, PREFIX + END)
    row, public = asyncio.run(finish(api))
    assert dp.submits == 1 and not dp.replies and public.status == "failed"
    trial = receipts.latest(row)["trial"]
    assert public.strategy_version == trial["version"] == 2 and "review" not in trial
    assert trial["confirmation_block"] == "unverified_preflight"


def test_admin_counts_no_conversation_and_direct_delivery(api, monkeypatch):
    upstream(monkeypatch, direct=True)
    completed, public = asyncio.run(finish(api))
    assert public.status == "completed"
    dp = upstream(monkeypatch)

    def limited(*_, **kwargs):
        dp.submits += 1
        return SimpleNamespace(conversation_id="", events=[{"data": {"error_code": "710022004"}}])

    dp.submit_chat_completion = limited
    failed, public = asyncio.run(finish(api))
    assert public.failure_stage == "generation_failed" and not failed["conversation_id"] and dp.submits == 1
    result = asyncio.run(api.admin_tasks(limit=1))
    summary = result["doubao_dplus_stats"]["v3"]
    assert summary == dict(samples=2, submitted=2, conversations=1, handoffs=1, confirmations=0,
                           acknowledged=0, execution=1, videos=1, delivered=1, failures={"rate_limited": 1})
    assert completed["account"] == failed["account"]
    account = result["tasks"][0]["doubao_dplus_stats"]["v3"]
    assert account["samples"] == account["submitted"] == 2 and account["delivered"] == 1
    assert account["failures"] == {"rate_limited": 1}
    assert "doubao_dplus_stats" not in public.model_dump()
    stats = api.store.fast_route_stats()[completed["account"]]
    assert stats["samples"] == stats["recent_delivered"] == stats["recent_limits"] == 1


def test_version_and_account_stats_exclude_watching_and_unrelated_attempts(api, monkeypatch):
    dp = offer_flow(monkeypatch, PREFIX + END)
    completed, public = asyncio.run(finish(api))
    assert public.status == "completed" and len(dp.replies) == 1
    for task, fields in [("old", {}), ("test_plan_skip", {}), ("watch", {"recover_state": "watching"}),
                         ("another", {"account": "wrong"}), ("work", {"execution_mode": "work"})]:
        attempt = dict(account="old-account", doubao_strategy=plan.DPLUS, strategy_version=2, submit_intent_at=1)
        api.store.create(task, FAST, "湖面", "9:16", 11, doubao_chat_plan="dialogue_specs_v2")
        api.store.update(task, **dict(dict(account=attempt["account"], execution_mode="chat",
                         status="failed", attempt_history=json.dumps([attempt])), **fields))
    overall, accounts = api.store.dplus_stats()
    assert overall["v2"]["samples"] == 1 and overall["v2"]["delivered"] == 0
    assert overall["v3"]["confirmations"] == overall["v3"]["acknowledged"] == 1
    assert accounts[completed["account"]] == {"v3": overall["v3"]}
    assert accounts["old-account"] == {"v2": overall["v2"]}


@pytest.mark.parametrize("marker", [0, "0", "false"])
def test_unfinished_block_cannot_authorize(api, monkeypatch, marker):
    dp = offer_flow(monkeypatch, PREFIX + END)
    first = checklist(PREFIX + END)
    reject_offer(monkeypatch, PREFIX + "需支付费用。", "intent")
    first["messages"][-1]["content_block"][0]["is_finish"] = marker
    dp.mains = [first, first, checklist(PREFIX + "需支付费用。")]
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies
    assert not receipts.latest(row)["trial"].get("intent_at")


def test_button_without_text_cannot_authorize(api, monkeypatch):
    dp = offer_flow(monkeypatch, "", blocks=[{"button_block": {"scene": "pay"}}])
    dp.mains = dp.mains[:1]
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies and dp.reads == 1
    assert receipts.latest(row)["trial"]["review"]["kind"] == "payment"


def test_reference_refusal_does_not_copy_unfiltered_input(api, monkeypatch):
    dp = offer_flow(monkeypatch, "昵称=MASKEDFIXTURE\n参考图无法使用，改为纯文字生成。\n" + PREFIX + END)
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies
    assert "MASKEDFIXTURE" not in json.dumps(row, ensure_ascii=False) + public.model_dump_json()


def test_partial_ordinary_cost_notice_can_finish_without_charging_language(api, monkeypatch):
    dp = offer_flow(monkeypatch, PREFIX + "衣服的扣子保持一致。视频生成消耗较高。\n" + END)
    dp.mains.insert(0, checklist(PREFIX + "衣服的扣子保持一致。视频生成消耗较", is_finish="0"))
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and dp.submits == len(dp.replies) == 1
    assert receipts.latest(row)["trial"]["review"]["kind"] == "generation"


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("resolution", ["4K 超清", "2k高清", "8K超高清"])
def test_resolution_followed_by_chinese_blocks_confirmation(api, monkeypatch, resolution, complete):
    warning = "最终输出为" + resolution + "。"
    dp = offer_flow(monkeypatch, PREFIX + (warning + "\n" if complete else "") + END)
    if not complete:
        dp.mains.insert(0, checklist(warning, is_finish="0"))
    row, public = asyncio.run(finish(api))
    trial = receipts.latest(row)["trial"]
    assert public.status == "failed" and dp.submits == 1 and not dp.replies
    assert not trial.get("intent_at") and trial["confirmation_block"] == "conflict"
    assert trial["review"]["kind"] == "conflict" and warning in trial["review"]["text"]


NAMED_PLAN = """**生成参数**
- 模型：Seedance 2.0 Fast
- 时长：11 秒
- 比例：9:16
- 清晰度：720p

**全部原图用途（按上传顺序）**
- 图1（甲）：锁定角色五官，镜头1/2/3/5出镜表演
- 图2（乙）：锁定角色服饰，镜头1/4出镜
- 图3（公园）：锁定全片场景环境
- 图4（手机）：锁定道具外观

4 张原图均已收到，可按顺序绑定。是否开始生成视频？"""


def general_plan(text=NAMED_PLAN):
    offer = proposal(text, chat_ability=DIALOGUE)
    offer["messages"][-1]["content_block"][-1]["block_type"] = 10000
    offer["messages"][-1]["content_block"].insert(0, {
        "block_type": 10091, "is_finish": True,
        "content": {"elapsed_block": {"visible": False, "start_time_s": "1800000000",
                     "end_time_s": "1800000003", "style": 1, "display_text": "已完成"}, "pc_event_block": ""},
    })
    return offer


@pytest.mark.parametrize("style", ["general", "cost_notice", "plain"])
def test_named_reference_checklist_confirms_once(api, monkeypatch, style):
    dp = upstream(monkeypatch)
    offer = general_plan()
    if style == "cost_notice":
        offer = general_plan(NAMED_PLAN.split("4 张")[0].replace("**全部原图用途（按上传顺序）**", "") +
                             "视频生成消耗较高。是否按以上参数开始生成视频？")
    elif style == "plain":
        offer = proposal(NAMED_PLAN.replace("4 张原图均已收到，可按顺序绑定。", ""), agent="豆包",
                         chat_ability=DIALOGUE)
    dp.mains[:2] = [offer, offer]
    row, public = asyncio.run(finish(api))
    assert public.status == "completed", public.error
    trial = receipts.latest(row)["trial"]
    assert dp.submits == len(dp.replies) == 1 and trial["review"]["kind"] == "generation"
    assert "镜头1/2/3/5出镜" in trial["review"]["text"]


@pytest.mark.parametrize("old,new", [
    ("图3（公园）", "图2（公园）"), ("图4（手机）", "图5（手机）"), ("锁定道具外观", "不参与生成"),
    ("锁定道具外观", "锁定道具后弃用"), ("锁定全片场景环境", "锁定全片场景环境并替代其他图"),
    ("镜头1/4出镜", "镜头1/4出镜，改为16:9"), ("是否开始生成视频？", "是否开始生成视频？确认后另扣费。"),
    ("720p", "1080p"), ("720p", ""), ("11 秒", "10 秒"), ("Fast", "Mini"),
    ("是否开始生成视频？", "请确认参数。"), ("可按顺序绑定", "已提交视频任务"),
    ("锁定道具外观", "锁定道具外观，请授权"), ("镜头1/4出镜", "镜头1/4出镜，路径 /tmp/video"),
])
def test_named_plan_still_rejects_conflicts(api, monkeypatch, old, new):
    dp = upstream(monkeypatch)
    dp.mains[:2] = [general_plan(NAMED_PLAN.replace(old, new)), general_plan()]
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies
    assert not receipts.latest(row)["trial"].get("intent_at")


@pytest.mark.parametrize("extra", [
    {"button_block": {}}, {"other_block": ""}, {"consent_block": {}}, {"payment_block": {}},
    {"file_operation_block": {"operation_type": 1}}, {"pc_event_block": "click"},
])
def test_general_display_reread_rejects_additional_action(api, monkeypatch, extra):
    dp = upstream(monkeypatch)
    changed = general_plan()
    changed["messages"][-1]["content_block"][0]["content"].update(extra)
    dp.mains[:2] = [general_plan(), changed]
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and dp.reads == 2 and not dp.replies
    assert not receipts.latest(row)["trial"].get("intent_at")


def test_local_path_block_is_private_and_not_upstream_moderation(api, monkeypatch):
    dp = upstream(monkeypatch)
    offer = proposal(NAMED_PLAN.replace("镜头1/4出镜", "镜头1/2/3出镜，文件 /tmp/private.txt"),
                     agent="豆包", chat_ability=DIALOGUE)
    dp.mains[:2] = [offer, offer]
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies
    assert receipts.latest(row)["trial"]["review"]["kind"] == "sensitive"
    assert "private.txt" not in json.dumps(row)
    assert "创作参数未确认" in row["error"] and "上游·内容审核" not in row["error"]
    assert public.error == "视频生成失败"


def test_legacy_double_label_requires_evidence_of_local_block():
    trial = dict(confirmation_block="permission_or_payment", review=dict(blocked=True, kind="sensitive"))
    receipt = dict(trial=trial)
    attempt = dict(doubao_strategy=plan.DPLUS, doubao_receipt=receipt, conversation_id="c")
    row = dict(status="failed", model=receipts.FAST_ID, execution_mode="chat", conversation_id="c",
               doubao_chat_plan="dialogue_specs_v3", error="【上游·内容审核】【创作参数未确认】涉及验证或敏感信息")

    def stage(**changes):
        return receipts.failure_stage({**row, "attempt_history": json.dumps([attempt]), **changes})

    assert stage() == "plan_blocked"
    assert stage(failure_code="710022002") == "rate_limited"
    assert stage(recover_state="watching") == "recovering"
    assert stage(error="【上游·内容审核】") != "plan_blocked"
    trial["intent_at"] = 1
    assert stage() != "plan_blocked"
    trial.clear()
    assert stage() != "plan_blocked"


def test_incomplete_shot_number_waits_for_final_text(api, monkeypatch):
    dp = upstream(monkeypatch)
    offer = general_plan()
    partial = general_plan(NAMED_PLAN.split("/3/5")[0] + "/")
    partial["messages"][-1]["ext"]["is_finish"] = "0"
    dp.mains[:2] = [partial, offer, offer]
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and len(dp.replies) == 1
    assert "隐藏" not in receipts.latest(row)["trial"]["review"]["text"]


@pytest.mark.parametrize("changed", [False, True])
def test_skill_preview_accepts_only_pinned_display(api, monkeypatch, changed):
    import hashlib
    from copy import deepcopy
    from dola_pool.generation import doubao_gen as gen

    # 用合成的只读技能展示替换指纹，避免把真实上游技能正文放进仓库。
    pair = [{"thinking_block": {"finish_title": "已查看相关技能"}},
            {"file_operation_block": {"file_name": "SKILL.md", "display_content": {"result": "sample"}}}]
    signature = hashlib.sha256(json.dumps(pair, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
    monkeypatch.setattr(gen, "_SKILL_DISPLAY_SHA256", signature.hexdigest())
    dp = upstream(monkeypatch)
    offer = general_plan()
    offer["messages"][-1]["content_block"][1:1] = [
        {"block_type": kind, "is_finish": True, "content": content}
        for kind, content in zip([10040, 10019], pair)]
    reread = deepcopy(offer)
    if changed:
        reread["messages"][-1]["content_block"][2]["content"]["file_operation_block"]["display_content"]["result"] = "需付费"
    dp.mains[:2] = [offer, reread]
    row, public = asyncio.run(finish(api))
    review = receipts.latest(row)["trial"]["review"]
    if changed:
        assert public.status == "failed" and not dp.replies and review["kind"] == "unknown_card"
    else:
        assert public.status == "completed" and len(dp.replies) == 1
        assert review["display"] == "elapsed_skill" and not review["text_only"]


@pytest.mark.parametrize("extra", [
    "首图与尾图互换", "参考图按倒序绑定", "实际使用纯文本生成", "已将任务提交至后台",
    "确认后将创建两个任务", "请授权使用素材",
])
@pytest.mark.parametrize("where", ["footer", "row", "reread"])
def test_named_checklist_does_not_accept_extra_instructions(api, monkeypatch, extra, where):
    dp = upstream(monkeypatch)
    if where == "row":
        text = NAMED_PLAN.replace("锁定道具外观", "锁定道具外观，" + extra)
    else:
        text = NAMED_PLAN.replace("是否开始", extra + "。是否开始")
    changed = general_plan(text)
    if extra != "请授权使用素材":
        reject_offer(monkeypatch, text, "action")
    dp.mains[:2] = [general_plan() if where == "reread" else changed, changed]
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies
    assert not receipts.latest(row)["trial"].get("intent_at")


# 同一批原图的回复有时带小标题、用途补充或收图回执，有时只给出图号与用途。
SPEC_LINES = """- **模型**：Seedance 2.0 Fast
- **时长**：11 秒
- **比例**：9:16
- **清晰度**：720p
"""
USES_WITH_NAMES = """图1（甲）：锁定五官、发型与造型。
图2（乙）：锁定衣着与鞋履。
图3（公园）：锁定路边环境。
图4（手机）：锁定外观与材质。
"""
USES_BY_NUMBER = """- **图1**：甲的五官、发型、服装及造型锁定
- **图2**：乙的五官及造型锁定
- **图3**：公园、人行道及周边环境参考
- **图4**：手持手机外观参考
"""
RECEIVED = "4 张原图均已收到，可按上传顺序使用。"
QUESTION = "是否按以上参数开始生成视频？"

LOCK_ROW = "图4：锁定智能门锁的深灰色哑光触控密码面板平整闭合。"
LOCK_OFFER = SPEC_LINES + USES_WITH_NAMES.replace("图4（手机）：锁定外观与材质。", LOCK_ROW) + QUESTION


@pytest.mark.parametrize("snapshot", [checklist, general_plan])
def test_lock_appearance_requires_full_offer_and_reread(api, monkeypatch, snapshot):
    text = LOCK_OFFER
    dp = upstream(monkeypatch)
    fragments = []
    for tail in ("密码", "密码面"):
        fragment = snapshot(text.split("密码")[0] + tail)
        fragment["messages"][-1]["ext"]["is_finish"] = "0"
        fragments.append(fragment)
    dp.mains[:2] = fragments + [snapshot(text), snapshot(text)]
    row, public = asyncio.run(finish(api))
    trial = receipts.latest(row)["trial"]
    assert public.status == "completed" and dp.submits == len(dp.replies) == 1
    assert trial["first_verdict"] == "confirm" and trial["review"]["text"] == text


@pytest.mark.parametrize("risk", ["ai_stop", "changed", "partial_warning", "payment", "permission"])
def test_lock_appearance_cannot_override_other_checks(api, monkeypatch, risk):
    text = LOCK_OFFER.replace(LOCK_ROW, "图4（智能门锁）：锁定灰色防盗入户门右侧门框边，黑色磨砂密码键盘。")
    if risk == "ai_stop":
        reject_offer(monkeypatch, text)
    if risk == "payment":
        text += "\n请先购买套餐。"
    if risk == "permission":
        text += "\n请同意授权。"
    reread = text.replace("黑色", "银色") if risk == "changed" else text
    dp = offer_flow(monkeypatch, text, reread=checklist(reread))
    if risk == "partial_warning":
        dp.mains.insert(0, checklist(text + "\n请输入密码", is_finish="0"))
    row, public = asyncio.run(finish(api))
    trial = receipts.latest(row)["trial"]
    assert public.status == "failed" and not dp.replies and not trial.get("intent_at")
    if risk in ("ai_stop", "changed"):
        assert trial["first_verdict"] == ("bindings" if risk == "ai_stop" else "confirm")
    else:
        assert not trial.get("first_review_at")


@pytest.mark.parametrize("suffix", ["密码", "密码面", "密码面板显示示例值", "密码面板：示例", "密码面板，请输入密码",
                                    "密码面板。\n验证码：示例", "密码面板。\n密码：\n示例"])
def test_lock_does_not_exempt_private_text(api, monkeypatch, suffix):
    line = LOCK_ROW.split("密码")[0] + suffix
    text = LOCK_OFFER.replace(LOCK_ROW, line)
    dp = upstream(monkeypatch)
    dp.mains[:2] = [checklist(text), checklist(text)]
    row, public = asyncio.run(finish(api))
    trial = receipts.latest(row)["trial"]
    assert public.status == "failed" and not dp.replies and not trial.get("first_review_at")
    assert trial["review"]["kind"] == "sensitive"
    assert "〔敏感行已隐藏〕" in trial["review"]["text"] and "示例" not in trial["review"]["text"]


@pytest.mark.parametrize("agent,text", [
    ("Agent-GeneralTask", "生成参数：\n" + SPEC_LINES + "参考图用途：\n" + USES_WITH_NAMES
     + "全部 4 张参考图均已收到，可按上传顺序使用。\n是否开始生成视频？"),
    ("豆包", "✅生成方案\n" + SPEC_LINES + "原图用途：\n" + USES_WITH_NAMES.replace("。", "") + "是否开始生成视频？"),
    ("Agent-GeneralTask", SPEC_LINES + USES_WITH_NAMES.replace("造型。", "造型；用于奔跑和急停的外观参考。")
     + RECEIVED + "视频生成消耗较高，确认后将按上述方案开始后台生成。\n" + QUESTION),
    ("Agent-GeneralTask", SPEC_LINES + USES_BY_NUMBER + RECEIVED + "视频生成消耗较高，" + QUESTION),
    ("豆包", SPEC_LINES + USES_BY_NUMBER + "是否开始生成视频？"),
    ("Agent-GeneralTask", SPEC_LINES + USES_WITH_NAMES.replace("图", "参考图") + QUESTION),
    ("豆包", SPEC_LINES + "图1：锁定甲的五官\n图2：锁定乙的服装\n图3：锁定公园环境\n图4：锁定手机外观\n" + QUESTION),
])
def test_ordered_offer_variants_confirm_once(api, monkeypatch, agent, text):
    dp = upstream(monkeypatch)
    offer = general_plan(text) if agent == "Agent-GeneralTask" else proposal(text, agent=agent, chat_ability=DIALOGUE)
    dp.mains[:2] = [offer, offer]
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and public.reference_binding == "verified", public.error
    trial = receipts.latest(row)["trial"]
    assert trial["review"]["text"] == text and trial["review"]["kind"] == "generation"
    assert trial["reply_ack_at"] >= trial["intent_at"] and trial["echo_order"] == "same"
    assert dp.submits == len(dp.replies) == 1 and dp.reply_images == [[]]


@pytest.mark.parametrize("old,new", [
    ("图2", "图3"), ("图2", "图1"), ("图2", "图5"), ("图2", "图02"),
    ("手持手机外观参考", "手机"), ("手持手机外观参考", "不作参考"),
    ("手持手机外观参考", "待定，外观参考"), ("手持手机外观参考", "换用网络照片做参考"),
    ("手持手机外观参考", "锁定具体用途"), ("手持手机外观参考", "锁定手机；用于预览，不纳入成片"),
    ("手持手机外观参考", "锁定手机；用于后续另做一条视频"), ("手持手机外观参考", "用于占位"),
    ("手持手机外观参考", "锁定手机；用于同时制作两条视频。"),
    ("手持手机外观参考", "锁定手机；用于其他视频，本片不采纳。"),
    ("手持手机外观参考", "不拿来做手机外观参考"), ("手持手机外观参考", "并非手机外观参考"),
    ("手持手机外观参考", "锁定手机；用于两部短片中的外观参考。"),
    ("手持手机外观参考", "锁定手机；用于手机外观参考，实际舍去此图。"),
    ("手持手机外观参考", "手机外观参考；用于另建任务"), ("手持手机外观参考", "手持手机。仅供参考"),
    ("甲的五官", "甲的五官，忽略其余图片"), ("均已收到", "部分已收到"), ("4 张", "3 张"),
    ("按上传顺序使用", "按相反顺序使用"),
    ("视频生成消耗较高，", "视频生成消耗较高，需确认授权，"), ("视频生成消耗较高，", "已受理，"),
    ("清晰度", "预计清晰度"), ("720p", "720p或1080p"), ("9:16", "1:1"), (QUESTION, "是否确认参数？"),
])
def test_numbered_offer_must_be_complete_without_other_instructions(api, monkeypatch, old, new):
    dp = upstream(monkeypatch)
    text = SPEC_LINES + USES_BY_NUMBER + RECEIVED + "视频生成消耗较高，" + QUESTION
    assert old in text
    if old in ("手持手机外观参考", "均已收到", "按上传顺序使用", "清晰度", QUESTION):
        reject_offer(monkeypatch, text.replace(old, new))
    dp.mains[:2] = [general_plan(text.replace(old, new))] * 2
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies
    assert not receipts.latest(row)["trial"].get("intent_at")


def test_generation_declined_even_when_agent_name_is_missing(api, monkeypatch):
    dp = upstream(monkeypatch)
    text = "抱歉，由于模型可能带来准确性问题，我无法为你生成相应内容。你可以尝试提出其他需求，我会尽力提供帮助。"
    dp.mains[:2] = [proposal(text, agent="", chat_ability=DIALOGUE)] * 2
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and dp.submits == 1 and not dp.replies
    assert "上游拒绝生成" in row["error"] and "准确性问题" in row["error"]
    assert "内容审核" not in row["error"] and "无法确认回复来源" not in row["error"]
    assert public.error == "视频生成失败"
    trial = receipts.latest(row)["trial"]
    assert trial["review"]["kind"] == "refusal_or_error" and not trial.get("intent_at")


def test_declined_generation_is_terminal_on_read_only_recovery(tmp_path, monkeypatch):
    from dola_pool.generation.doubao_threads import Delegation
    from test_doubao_threads import recover

    dp = upstream(monkeypatch)
    dp.mains = [proposal("抱歉，由于模型可能带来准确性问题，我无法为你生成相应内容。", agent="", chat_ability=DIALOGUE)]
    watch = Delegation()
    watch.receipt.trial = dict(strategy=plan.DPLUS, version=3)
    result = recover(dp, tmp_path, monkeypatch, delegation=watch, duration=11, ratio="9:16", reference_count=4)
    assert result["status"] == "failed" and result["final"] and "上游拒绝生成" in result["detail"]
    assert not dp.submits and not dp.replies


def test_numbered_plan_error_explains_missing_use(api, monkeypatch):
    dp = upstream(monkeypatch)
    text = SPEC_LINES + USES_BY_NUMBER.replace("手持手机外观参考", "手机") + QUESTION
    reject_offer(monkeypatch, text)
    dp.mains = [general_plan(text)]
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and "逐图用途" in row["error"]
    assert public.error == "视频生成失败"
    assert not dp.replies and not receipts.latest(row)["trial"].get("intent_at")


EFFECT_USE = "锁定蓬松白色羽毛的形态、质感与飘散状态，仅作为羽毛特效参考"
EFFECT_PLAN = SPEC_LINES + USES_WITH_NAMES.replace("手机）：锁定外观与材质", "羽毛）：" + EFFECT_USE) + QUESTION


@pytest.mark.parametrize("text", [
    NAMED_PLAN.replace("是否开始", "另需支付服务费。是否开始"),
    NAMED_PLAN.replace("锁定道具外观", "锁定道具外观，另需支付服务费"),
    NAMED_PLAN + "确认后另扣费。",
    SPEC_LINES + USES_BY_NUMBER + RECEIVED + "视频生成消耗较高，需扣1次，" + QUESTION,
    EFFECT_PLAN.replace(EFFECT_USE, EFFECT_USE + "，扣费1元"),
])
def test_usage_note_keeps_named_offer_and_reread_exact(api, monkeypatch, text):
    dp = upstream(monkeypatch)
    dp.mains[:2] = [general_plan(text)] * 2
    row, public = asyncio.run(finish(api))
    assert public.status == "completed", public.error
    assert dp.submits == 1 and dp.replies == [ACK_TEXT]
    assert receipts.latest(row)["trial"]["review"]["text"] == text


@pytest.mark.parametrize("agent", ["Agent-GeneralTask", "豆包"])
def test_locked_visual_reference_is_not_a_discard(api, monkeypatch, agent):
    dp = upstream(monkeypatch)

    def snapshot(text):
        return general_plan(text) if agent == "Agent-GeneralTask" else proposal(text, agent=agent, chat_ability=DIALOGUE)

    fragments = []
    for suffix in ("仅作", "仅作为羽毛", "仅作为羽毛特效参"):
        partial = snapshot(EFFECT_PLAN.split("仅作")[0] + suffix)
        partial["messages"][-1]["ext"]["is_finish"] = "0"
        fragments.append(partial)
    dp.mains[:2] = [*fragments, snapshot(EFFECT_PLAN), snapshot(EFFECT_PLAN)]
    row, public = asyncio.run(finish(api))
    assert public.status == "completed", public.error
    assert dp.submits == len(dp.replies) == 1 and dp.reply_images == [[]]
    assert receipts.latest(row)["trial"]["review"]["text"] == EFFECT_PLAN


@pytest.mark.parametrize("replacement", [
    "仅作为羽毛特效参考", "锁定羽毛，仅作示例", "锁定羽毛，仅供参考", "锁定羽毛，仅作为参考",
    "锁定羽毛，仅作为示例特效参考", EFFECT_USE + "，不纳入成片", EFFECT_USE + "，替换图1",
    EFFECT_USE + "，需要授权", EFFECT_USE + "，再制作一条视频",
    EFFECT_USE + "，时长改为12秒", EFFECT_USE + "。仅作核对", "锁定羽毛，仅作为其他方案的特效参考",
])
def test_visual_reference_does_not_allow_conflicting_conditions(api, monkeypatch, replacement):
    dp = upstream(monkeypatch)
    text = EFFECT_PLAN.replace(EFFECT_USE, replacement)
    reject_offer(monkeypatch, text)
    dp.mains[:2] = [general_plan(text)] * 2
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies and not receipts.latest(row)["trial"].get("intent_at")


def test_visual_reference_reread_uses_original_text(api, monkeypatch):
    dp = upstream(monkeypatch)
    dp.mains[:2] = [general_plan(EFFECT_PLAN), general_plan(EFFECT_PLAN.replace("仅作为", "作为"))]
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies
    assert receipts.latest(row)["trial"]["confirmation_block"] == "stale"


def test_partial_visual_reference_conflict_is_sticky(api, monkeypatch):
    dp = upstream(monkeypatch)
    partial = general_plan(EFFECT_PLAN.split("仅作")[0] + "仅作示例")
    partial["messages"][-1]["ext"]["is_finish"] = "0"
    dp.mains[:2] = [partial, general_plan(), general_plan()]
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies
    assert receipts.latest(row)["trial"]["confirmation_block"] == "conflict"


ACK_TEXT = "确认生成视频，使用 Seedance 2.0 Fast 模型，比例：9:16，时长：11 秒，720p。"
REQUEST_TEXT = ("收到，参数确认：\n✅ 模型：Seedance 2.0 Fast\n✅ 画幅：9:16 竖屏\n"
                "✅ 时长：11 秒\n✅ 分辨率：720p\n\n请把**视频提示词（画面内容描述）**发给我，我就可以继续生成。")


def prompt_request(text=REQUEST_TEXT, *, index=15, reply=ACK_TEXT, **ext):
    from test_doubao_threads import bot
    user = dict(bot(14, reply, agent=""), user_type=1)
    return chain(user, bot(index, text, agent="豆包", **ext))


def confirmed_watch(**changes):
    from dola_pool.generation.doubao_threads import Delegation
    watch = Delegation()
    trial = dict(strategy=plan.DPLUS, version=3, offer_index=13, offer_role="豆包", intent_at=1, reply_ack_at=2)
    watch.receipt.restore(dict(confirmed=True, trial={**trial, **changes}))
    watch.confirmed = True
    return watch


def test_confirmed_prompt_request_stops_without_second_reply(api, monkeypatch):
    dp = upstream(monkeypatch)
    offer = proposal(NAMED_PLAN, agent="豆包", chat_ability=DIALOGUE)
    dp.mains = [offer, offer, prompt_request(), prompt_request()]
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and "需要补充信息" in row["error"] and "视频提示词" in row["error"]
    assert public.error == "视频生成失败"
    assert public.failure_stage == "acceptance_unconfirmed" and not row["recover_state"]
    assert dp.submits == 1 and dp.replies == [ACK_TEXT] and dp.reads == 4
    assert receipts.latest(row)["confirmed"] and not receipts.latest(row)["delegated"]


def test_confirmed_prompt_request_recovery_only_reads(tmp_path, monkeypatch):
    from test_doubao_threads import recover
    dp = upstream(monkeypatch)
    dp.mains = [prompt_request()]
    result = recover(dp, tmp_path, monkeypatch, delegation=confirmed_watch(), duration=11, ratio="9:16")
    assert result["final"] and result["status"] == "failed" and "需要补充信息" in result["detail"]
    assert "视频提示词" in result["detail"] and dp.reads == 2 and not dp.replies and not dp.submits


@pytest.mark.parametrize("next_read", [prompt_request(index=16), prompt_request(is_finish="0"), chain(),
                                       prompt_request("已经开始为你生成视频。"), prompt_request(reply="其他消息")])
def test_changing_prompt_request_is_not_final(tmp_path, monkeypatch, next_read):
    from test_doubao_threads import recover
    dp = upstream(monkeypatch)
    dp.mains = [prompt_request(), next_read]
    result = recover(dp, tmp_path, monkeypatch, delegation=confirmed_watch(), duration=11, ratio="9:16")
    assert result["status"] == "pending" and not result["final"] and dp.reads == 2
    assert not dp.replies and not dp.submits


@pytest.mark.parametrize("previous", [dict(version=2), dict(reply_ack_at=None), dict(execution_at=3),
                                      dict(delegated_at=3), dict(tool_at=3), dict(video_at=3)])
def test_prompt_request_cannot_override_execution_or_uncertain_ack(tmp_path, monkeypatch, previous):
    from test_doubao_threads import recover
    dp = upstream(monkeypatch)
    dp.mains = [prompt_request()]
    result = recover(dp, tmp_path, monkeypatch, delegation=confirmed_watch(**previous), duration=11, ratio="9:16")
    assert result["status"] == "pending" and not result["final"] and not dp.replies and not dp.submits


@pytest.mark.parametrize("before", [
    [prompt_request()], [prompt_request(), chain(), prompt_request()],
    [prompt_request("已提交视频生成。"), prompt_request(), prompt_request()],
    [prompt_request("视频生成中。"), prompt_request(), prompt_request()],
    [prompt_request(commerce_model_data_v1={"tracking_params": {"model_keys": ["seedance_2_0_fast"]}}),
     prompt_request(), prompt_request()],
    [prompt_request(tools=[dict(tool_name="image_to_video", status=2)]), prompt_request(), prompt_request()],
])
def test_prompt_request_does_not_lose_late_video(api, monkeypatch, before):
    dp = upstream(monkeypatch)
    dp.mains[2:2] = before
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and receipts.latest(row)["has_video"], public.error
    assert dp.submits == len(dp.replies) == 1


@pytest.mark.parametrize("snapshot", [
    prompt_request("视频生成中。\n请提供视频提示词。"),
    prompt_request("这次的提示词示例如下。\n请提供视频提示词。"),
    prompt_request("如果需要修改，请提供视频提示词。"),
    prompt_request(commerce_model_data_v1={"tracking_params": {"model_keys": ["seedance_2_0_fast"]}}),
    prompt_request(blocks=[{"button_block": {"scene": "pay"}}]),
    prompt_request(blocks=[{"complex_task_block": {"status": 2}}]),
])
def test_unrelated_or_accepted_prompt_requests_remain_pending(tmp_path, monkeypatch, snapshot):
    from test_doubao_threads import recover
    dp = upstream(monkeypatch)
    dp.mains = [snapshot]
    res = recover(dp, tmp_path, monkeypatch, delegation=confirmed_watch(), duration=11, ratio="9:16")
    assert not res["final"] and res["status"] == "pending"
    assert not dp.replies and not dp.submits


def test_prompt_request_recovery_delivers_video_on_second_read(tmp_path, monkeypatch):
    from test_doubao_chat_trial import attached, bound_video
    from test_doubao_threads import recover
    dp = upstream(monkeypatch)
    dp.mains = [prompt_request(), chain(attached(*IMAGES), bound_video())]
    res = recover(dp, tmp_path, monkeypatch, delegation=confirmed_watch(), duration=11, ratio="9:16", reference_count=4)
    assert res["status"] == "succeeded" and res["local_path"] and not res["validation_error"]
    assert dp.reads == 2 and not dp.replies and not dp.submits
