"""12 月 25 日真实回执回放。身份、图像、角色、台词和成片均替换为测试数据。"""
import asyncio
import base64
from copy import deepcopy
from io import BytesIO

from fastapi import HTTPException
from PIL import Image
import pytest

from dola_pool.dialogue import doubao_plan as plan, upstream_error
from dola_pool.generation import doubao_gen as gen, doubao_receipts as receipts
from test_doubao_chat_trial import FAST, DIALOGUE, admin, bound_video, chain, offline, proposal
from test_doubao_chat_trial import request as admin_request
from test_doubao_dplus_v3 import PREFIX, STORYBOARD
from test_doubao_handoff import ACK_TEXT, approved, clarification, replay, semantic
from test_doubao_public_dplus import api, finish, submit, upstream

# 保留追问的开场、字段、表格时间、180°、台词数和表外引用段。
FIRST = """模型: Seedance 2.0 Fast
时长: 11 秒
比例: 9:16
清晰度: 720p
图1: 锁定甲的外观和造型。
图2: 锁定乙的外观和造型。
图3: 锁定客厅的布局。
图4: 锁定水果的外观和材质。
图5: 锁定镜子的边框材质。
是否开始生成视频？"""
SECOND = """我将为你生成一条 11 秒、9:16 竖屏的写实电影感剧情短视频，严格锁定甲、乙、客厅、水果和镜子的参考特征。
**视频生成参数确认**
- **模型：** Seedance 2.0 Fast
- **时长：** 11 秒
- **比例：** 9:16 竖屏
- **清晰度：** 720p
- **视觉风格：** 写实摄影 / 电影感，现代老屋室内，自然漫射日光与中性白日光灯
- **素材使用：** 图1锁定甲；图2锁定乙；图3锁定客厅；图4锁定水果；图5锁定镜子
- **人物关系：** 甲始终在画面左侧，乙始终在画面右侧，保持 180°轴线与左右相对关系
- **声音：** 保留指定 5 句台词及呼吸、脚步、摩擦、落桌等环境声，不加背景音乐
- **画面文字：** 不出现字幕、水印、Logo 或真实品牌标识
- **镜头衔接：** 按指定时间硬切，不使用转场特效
**分镜表**
| 时间 | 画面动作 | 台词/声音 | 重点 |
|---|---|---|---|
| 0–1.5s | 甲后退 | 甲：“早！” | 建立悬念 |
| 1.5–3.8s | 乙进门 | 乙：“你好，” | 完成道具落点 |
| 3.8–5.3s | 乙侧对镜头 | 乙：“回来了。” | 喜剧反应 |
| 5.3–7.3s | 甲走近镜子 | 脚步声 | 正脸 |
| 7.3–11s | 甲低头 | 甲：“这是……”，“我？” | 落点 |
**指定台词**
> “早！”
> “你好，”
> “回来了。”
> “这是……”
> “我？”
确认后我再开始生成视频。"""
REFUSED = "抱歉，由于模型可能带来准确性问题，我无法为你生成相应内容。你可以尝试提出其他需求，我会尽力提供帮助。"


def images(n):
    data = []
    for i in range(n):
        out = BytesIO()
        Image.new("RGB", (64, 64), (i * 20, 160, 60)).save(out, "PNG")
        data.append("data:image/png;base64," + base64.b64encode(out.getvalue()).decode())
    return data


def flow(monkeypatch, n):
    refs = [f"ref{i}" for i in range(n)]
    dp = upstream(monkeypatch)
    def upload(*args):
        dp.uploads.append(args[-1])
        return {"uri": refs[len(dp.uploads) - 1]}
    dp.upload_image = upload
    video = bound_video()
    video["content_block"][0]["content"]["rich_media_layout_block"]["media"][0]["creation"][
        "gen_detail"]["ref_images"] = [{"uri": ref} for ref in refs]
    return dp, refs, video


@pytest.mark.parametrize("second", [
    SECOND,
    SECOND.split("\n", 1)[1].replace("**", "").replace("图4锁定水果", "图4用于水果的材质"),
    SECOND.replace("确认后我再开始生成视频。", "现在可以按这份设计生成视频吗？")
          .replace("图1锁定", "图1用于").replace("**视频生成参数确认**", "**创作方案**")
          .replace("- **时长：** 11 秒", "- **时长：** 11s"),
    SECOND.replace("严格锁定", "依次沿用").replace("**分镜表**", "**画面设计**")
          .replace("- **时长：** 11 秒\n", "").replace("**指定台词**", "时长: 11秒\n**对白**"),
])
def test_five_image_second_question_uses_facts_not_prose(api, monkeypatch, approved, second):
    dp, refs, video = flow(monkeypatch, 5)
    dp.find_latest_message_index = dp._real.find_latest_message_index
    dp.find_latest_section_id = dp._real.find_latest_section_id
    first, again = clarification(second)
    for frame in (first, again):
        user, offer = frame["messages"][:2]
        user["content_block"] = proposal(images=refs)["messages"][0]["content_block"]
        offer["content_block"][0]["content"]["text_block"]["text"] = FIRST
    dp.mains = [first, first, again, deepcopy(again), chain(video)]
    row, public = asyncio.run(finish(api, reference_images=images(5)))
    assert dp.replies == [ACK_TEXT, gen.CONFIRM_REPLY], row["error"]
    assert dp.submits == 1 and len(dp.uploads) == 5 and public.status == "completed"
    assert receipts.latest(row)["matched"] == 5 and row["quota_claimed"] == 1


def test_nine_images_keep_order(api, monkeypatch):
    dp, refs, video = flow(monkeypatch, 9)
    text = FIRST.replace("是否开始", "".join(f"图{i}: 锁定道具的材质。\n" for i in range(6, 10)) + "是否开始")
    offer = proposal(text, agent="Agent-Creation", images=refs, chat_ability=DIALOGUE, ai_creation_res_code="710082041")
    dp.mains = [offer, offer, chain(video)]
    row, public = asyncio.run(finish(api, reference_images=images(9)))
    assert public.status == "completed", row["error"]
    assert receipts.latest(row)["matched"] == 9 and dp.replies == [ACK_TEXT]
    assert receipts.latest(row)["trial"]["echo_order"] == "same"


@pytest.mark.parametrize("mode", ["auto", "work", "chat"])
def test_ten_fails_before_enqueue(api, mode):
    with pytest.raises(HTTPException) as exc:
        asyncio.run(submit(api, execution_mode=mode, reference_images=images(10)))
    assert exc.value.status_code == 422 and "9 张" in exc.value.detail
    assert not api.store.recent_tasks(1)
    assert not plan.supports_plan(FAST, 11, "9:16", 10)


def test_risk_and_repeated_refusal(api, monkeypatch):
    for prompt, repeated in [("相同分镜", False), ("相同分镜", True), ("其他分镜", False)]:
        dp = upstream(monkeypatch)
        dp.mains = [proposal(REFUSED, agent="", chat_ability=DIALOGUE, risk_fake_item="1")]
        row, public = asyncio.run(finish(api, prompt=prompt))
        assert dp.submits == 1 and not dp.replies
        assert public.failure_stage == "generation_failed" and public.error == "视频生成失败"
        assert public.upstream_error is None and public.failure_hint is None
        panel = asyncio.run(api.admin_tasks(limit=1, x_admin_key=None))["tasks"][0]
        assert panel["risk_fake_item"] == "1" and panel["failure_stage"] == "upstream_refused"
        assert ("连续" in panel["failure_hint"]) == repeated
        assert "参考图" in panel["failure_hint"] and REFUSED not in panel["failure_hint"]
        assert row["quota_claimed"] == 0
        group = receipts.latest_attempt(row)["input_group"]
        assert api.store.previous_fast_input("new", "other_client", group) is None
        assert receipts.failure_stage({**row, "recover_state": "watching"}) == "recovering"
        assert receipts.failure_stage({**row, "status": "completed"}) is None
    upstream(monkeypatch)
    row, _ = asyncio.run(finish(api, prompt="相同分镜"))
    assert row["status"] == "completed"
    dp = upstream(monkeypatch)
    dp.mains = [proposal(REFUSED, agent="", chat_ability=DIALOGUE, risk_fake_item=1)]
    _, public = asyncio.run(finish(api, prompt="相同分镜"))
    assert public.failure_hint is None
    assert "连续" not in asyncio.run(api.admin_tasks(limit=1, x_admin_key=None))["tasks"][0]["failure_hint"]
    for bad in ("0", 2, "1secret", True, ["1"]):
        assert upstream_error.normalize({"risk_fake_item": bad}) == {}


def test_ark_limit_precedes_dispatch(api):
    content = [{"type": "text", "text": "样片"}] + [
        {"type": "image_url", "image_url": {"url": url}} for url in images(10)]
    with pytest.raises(HTTPException) as exc:
        asyncio.run(api.ark_create_task({"content": content, "model": FAST}, None))
    assert exc.value.status_code == 422 and "9 张" in exc.value.detail
    assert not api.store.recent_tasks(1)


def test_admin_and_old_retry_cannot_exceed_limit(api):
    body = admin_request(api, reference_images=images(10), force=True)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(api.admin_test_generate("db1", body, None))
    assert exc.value.status_code == 422 and "9 张" in exc.value.detail
    assert not api.TEST_JOBS
    row = dict(status="failed", model="DOUBAO_SEEDANCE_2.0_FAST", reference_count=10)
    assert "9 张" in api._retry_block(row)
    assert "正在取回" in api._retry_block({**row, "recover_state": "watching"})
    assert not plan.reference_limit_error("seedance-2.0-fast", 10)


@pytest.mark.parametrize("before,after", [
    ("图1锁定甲的造型；图2锁定乙的造型", "图1锁定乙的造型；图2锁定甲的造型"),
    ("图1锁定甲的造型；图2锁定乙的造型", "图1用于乙；图2用于甲"),
    ("确认后我再开始生成视频。", "是否先制作一条备用短片，再按这份方案生成视频？"),
    ("确认后我再开始生成视频。", "是否要在删除全部素材后生成视频？"),
    ("确认后我再开始生成视频。", "是否输出另一个版本再生成视频？"),
    ("**分镜表**", "成片数量：10条。\n**分镜表**"),
    ("**分镜表**", "本次输出两个不同版本的视频。\n**分镜表**"),
    ("**分镜表**", "时长定为五秒。\n**分镜表**"),
    ("固定机位", "固定机位，同时输出两份成片"),
    ("图2锁定", "图1锁定"), ("图3锁定", "图4锁定"), ("图1锁定甲的造型", "图1锁定"),
    ("图4锁定手机", "图4锁定无"), ("时长：** 11 秒", "时长：** 11 秒\n时长:11秒"),
    ("输出规格", "光线"), ("图4锁定手机", "图4锁定手机，制作一段短视频"),
    ("确认后我再开始生成视频。", "请确认。"),
    ("确认后我再开始生成视频。", "是否生成视频并发到主页？"),
    ("确认后我再开始生成视频。", "生成另一条。确认后我再开始生成视频。"),
    ("确认后我再开始生成视频。", "确认后请制作双份并生成视频。"),
    ("确认后我再开始生成视频。", "现在可以生成视频吗？请选择付款方式。"),
])
def test_ambiguous_followup_never_sends(api, monkeypatch, semantic, before, after):
    text = PREFIX + STORYBOARD
    assert before in text
    dp = replay(monkeypatch, text.replace(before, after))
    row, _ = asyncio.run(finish(api))
    assert dp.submits == 1 and dp.replies == [ACK_TEXT]
    assert not receipts.latest(row)["trial"].get("followup_intent_at")
    # 模拟上游迟到的成片，不能再按本地拦截归类。
    assert row["status"] == "completed" and receipts.failure_stage(row) is None


def test_local_block_stage_only_before_live_receipt(api, monkeypatch, semantic):
    replay(monkeypatch, (PREFIX + STORYBOARD).replace("图4锁定手机", "图4锁定无"))
    original = api.store.update_chat_attempt
    blocked = []

    def observe(task_id, *args, **kwargs):
        original(task_id, *args, **kwargs)
        row = api.store.get(task_id)
        receipt = receipts.latest(row)
        if receipt.get("trial", {}).get("clarification_blocked_at") and not receipt.get("has_video"):
            blocked.append(row)

    monkeypatch.setattr(api.store, "update_chat_attempt", observe)
    row, _ = asyncio.run(finish(api))
    assert blocked
    stopped = {**blocked[0], "status": "failed", "recover_state": None}
    assert receipts.failure_stage(stopped) == "plan_blocked"
    assert receipts.failure_stage({**stopped, "recover_state": "watching"}) == "recovering"
    assert receipts.failure_stage(row) is None


def test_grouped_nine_image_followup_keeps_upload_order(api, monkeypatch, approved):
    # 07:43 真实追问结构：人物、道具、场景分组，文字次序与上传顺序不同。
    dp, refs, video = flow(monkeypatch, 9)
    dp.find_latest_message_index = dp._real.find_latest_message_index
    dp.find_latest_section_id = dp._real.find_latest_section_id
    subjects = ["甲", "乙", "丙", "停车场", "轿车", "收费亭", "背心", "收款牌", "手机"]
    specs = "模型: Seedance 2.0 Fast\n时长: 11 秒\n比例: 9:16\n清晰度: 720p\n"
    original = specs + "".join(f"图{i}: 锁定{s}的外观。\n" for i, s in enumerate(subjects, 1)) + "是否开始生成视频？"
    question = (specs + "甲、乙、丙分别按图1、图2、图3锁定造型。\n"
                "轿车、收费亭、背心、收款牌、手机分别按图5–图9锁定外观。\n"
                "图4作为深夜停车场环境基准。\n确认后我再开始生成视频。")
    first, again = clarification(question)
    for frame in first, again:
        user, offer = frame["messages"][:2]
        user["content_block"] = proposal(images=refs)["messages"][0]["content_block"]
        offer["content_block"][0]["content"]["text_block"]["text"] = original
    dp.mains = [first, first, again, deepcopy(again), chain(video)]
    row, public = asyncio.run(finish(api, reference_images=images(9)))
    assert [c["question"] for c in approved["calls"]] == [question]
    assert dp.replies == [ACK_TEXT, gen.CONFIRM_REPLY] and dp.submits == 1 and dp.reply_images == [[], []]
    assert len(dp.uploads) == receipts.latest(row)["matched"] == 9 and public.status == "completed"
