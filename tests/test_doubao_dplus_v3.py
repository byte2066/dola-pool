"""脱敏模拟创作清单与正式 D+ 接入。生成器只接离线协议桩。"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from dola_pool.dialogue import doubao_plan as plan
from dola_pool.generation import doubao_receipts as receipts
from test_doubao_chat_trial import DIALOGUE, FAST, IMAGES, admin, chain, offline, parent, proposal
from test_doubao_public_dplus import api, finish, upstream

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
    ("4 张参考图", "3 张参考图"), ("草地", "替换图4"), ("外观 |", "需付费 |"),
    ("手机外观与屏幕信息", "使用手机余额"), ("数字居中", "从余额扣除 2 元"),
    ("数字居中", "请先转账"), ("来电界面", "来电界面，切换到 Mini"),
    ("由余额页切换到“家人”来电界面", "切换到其他模型"),
    ("铃声", "余额不足"), ("确认后我再", "使用余额。确认后我再"),
])
def test_each_reference_list_and_billing_signal_still_checked(api, monkeypatch, old, new):
    text = PREFIX + USES + PHONE
    assert old in text
    dp = offer_flow(monkeypatch, text.replace(old, new))
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and dp.submits == 1 and not dp.replies
    assert not receipts.latest(row)["trial"].get("intent_at")


@pytest.mark.parametrize("warning", [
    "- **道具锁定：** 本次生成使用手机余额",
    "- **道具锁定：** 手机外观；余额页显示金额，确认将扣除余额",
    PHONE.split("数字居中")[0] + "请先转账",
])
def test_real_payment_warning_cannot_be_cleared_by_phone_description(api, monkeypatch, warning):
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
    "模型：Seedance 2.0 Mini", "硬切，不使用原图", "本次消耗 ¥",
    STORYBOARD.split("定格")[0] + "定格“¥500”，同时需扣费",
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
    ("固定机位", "本次将扣除创作机会"), ("固定机位", "请授权素材使用权"),
    ("固定机位", "改为 1080p"), ("固定机位", "视频时长 12 秒"),
    ("定格“¥500”", "本次费用 ¥500"), ("定格“¥500”", "¥500"),
    ("弹出收款金额", "本次生成"), ("不使用转场特效", "不使用图3"),
    ("4.9–11s", "4.9–15s"), ("4.9–11s", "12–11s"), ("0–2.4s", "时长 6 秒"),
    ("确认后我再", "本次生成 ¥500。确认后我再"), ("确认后我再", "不要生成。确认后我再"),
    ("确认后我再开始生成视频。", "只提供分镜。"),
])
def test_storyboard_does_not_hide_sensitive_or_conflicting_instructions(api, monkeypatch, old, new):
    text = PREFIX + STORYBOARD.replace(old, new)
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
    PREFIX + "确认后我就为你生成视频。预计等待 30 秒，扣除 3 元。",
    PREFIX.replace("我将按四张参考图生成一条写实电影感公园对话短视频", "我先拟定参数") + "请确认以上参数是否无误。",
])
def test_v3_incomplete_or_conflicting_does_not_send(api, monkeypatch, text):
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
    ({}, "本次需扣除两次机会。", "payment"),
    ({}, "此次需耗费两次创作机会。", "payment"),
    ({}, "本次将扣1次创作机会。", "payment"),
    ({}, "本次生成任务已在队列中。", "execution_signal"),
    ({}, "需消耗 10 颗钻石。", "payment"),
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
    ("需要支付费用", "payment"), ("输出规格：1080p。", "conflict"),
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
    assert public.failure_stage == "rate_limited" and not failed["conversation_id"] and dp.submits == 1
    result = asyncio.run(api.admin_tasks(limit=1))
    summary = result["doubao_dplus_stats"]["v3"]
    assert summary == dict(samples=2, submitted=2, conversations=1, handoffs=1, confirmations=0,
                           acknowledged=0, execution=1, videos=1, delivered=1, failures={"rate_limited": 1})
    assert completed["account"] != failed["account"]
    account = result["tasks"][0]["doubao_dplus_stats"]["v3"]
    assert account["samples"] == account["submitted"] == 1 and account["delivered"] == 0
    assert account["failures"] == {"rate_limited": 1}
    assert "doubao_dplus_stats" not in public.model_dump()
    assert api.store.fast_route_stats()[completed["account"]]["samples"] == 1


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
    first["messages"][-1]["content_block"][0]["is_finish"] = marker
    dp.mains = [first, first, checklist(PREFIX + "需支付费用。")]
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies
    assert receipts.latest(row)["trial"]["review"]["kind"] == "payment"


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
    assert "创作参数未确认" in public.error and "上游·内容审核" not in public.error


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
    "确认后将创建两个任务", "另需支付服务费", "请授权使用素材",
])
@pytest.mark.parametrize("where", ["footer", "row", "reread"])
def test_named_checklist_does_not_accept_extra_instructions(api, monkeypatch, extra, where):
    dp = upstream(monkeypatch)
    if where == "row":
        text = NAMED_PLAN.replace("锁定道具外观", "锁定道具外观，" + extra)
    else:
        text = NAMED_PLAN.replace("是否开始", extra + "。是否开始")
    changed = general_plan(text)
    dp.mains[:2] = [general_plan() if where == "reread" else changed, changed]
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies
    assert not receipts.latest(row)["trial"].get("intent_at")
