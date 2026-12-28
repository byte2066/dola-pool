"""用离线会话复现创作助手分镜表中的台词、屏幕文字和动作，核对实际确认次数。"""
import pytest

from dola_pool.dialogue.generation_errors import UpstreamReplyError
from dola_pool.dialogue import doubao_video as video
from dola_pool.generation import doubao_receipts as receipts
from test_doubao_creator_route import after, expected, first_turn, flow
from test_doubao_general_confirmation import offline, run
from test_doubao_receipts import card


MIXED_SCENE = "图3三洋巷尾，人物横向伸手，手机显示“11:00”，面板显示“进度2/10”。"


def storyboard(count, seconds, scene, dialogue="", change=""):
    offer = (f"按上传顺序绑定全部{count}张参考图。\n"
             "| 时间 | 画面与动作 | 台词 |\n|---|---|---|\n"
             f"| 0–{seconds}秒 | {scene} | {dialogue} |\n"
             f"{change}确认后我再开始生成视频。")
    return first_turn(count, seconds, offer)


@pytest.mark.parametrize("count,seconds,scene,dialogue", [
    (7, 7, "场景锁定：图3三洋巷尾。", ""),
    (9, 7, "图1甲与图2乙，背景为图3三洋巷尾。", ""),
    (7, 5, "图3三洋巷尾，人物抬头。", ""),
    (7, 6, "图4三洋巷尾，镜头拉远。", ""),
    (9, 8, "图2三洋巷尾，手机显示“10:00”“剩余72小时0/10”。", ""),
    (7, 8, "师傅翻动锅铲。", "再烙一张。这回我来送。"),
    (9, 14, "面板数字“2/10”截住笑意。", "张姐：“再来五张。钱你付。”"),
    (9, 11, "画面文字：仅保留手机“11:00”和面板“剩余23小时　2/10”。", ""),
    (4, 15, "儿子空手横向拦一下，说明修路。", ""),
    (3, 6, "镜头横向平移，屏幕显示“进度 3/4”。", "售票员：“还剩两张。”"),
    (5, 9, "图2二号站台，时钟显示“16:09”。", "再给我一张。"),
    (9, 8, MIXED_SCENE, "再来五张。"),
    (4, 10, "采用横向跟拍，手机屏幕亮起，价牌降至十元。", "我想再用一张。"),
    (4, 10, "视频采用横向运镜，人物迈步。", ""),
    (4, 10, "人物在镜头1/2/3/5出镜，手持横版海报。", "第六张。"),
    (4, 10, "只选图1至图4。画幅保持 `9:16`，时钟显示 `16:09`。", "再来五张。"),
])
def test_storyboard_preserves_original_request(tmp_path, monkeypatch, count, seconds, scene, dialogue):
    original = storyboard(count, seconds, scene, dialogue)
    reply = expected(count, seconds)
    complete = after(original, card(*(f"ref{i}" for i in range(count))), reply)
    dp = flow(original, original, complete)
    result = run(dp, tmp_path, monkeypatch, duration=seconds, count=count)
    assert dp.submits == 1 and dp.replies == [reply]
    assert result["doubao_receipt"]["binding"] == "verified"
    assert result["doubao_receipt"]["matched"] == count


@pytest.mark.parametrize("change,category", [
    ("画幅改为16:9。", "参数不符"),
    ("画幅改为 `16:9`。", "参数不符"),
    ("比例改为3/4。", "参数不符"),
    ("成片采用横向构图。", "参数不符"),
    ("视频采用横向构图。", "参数不符"),
    ("画幅将调整到4:3。", "参数不符"),
    ("最终画幅换为16:9。", "参数不符"),
    ("改为横屏并开始生成视频。", "参数不符"),
    ("成片改为横屏呈现。", "参数不符"),
    ("输出横屏版本。", "参数不符"),
    ("比例调整为横屏模式。", "参数不符"),
    ("以16:9的比例生成。", "参数不符"),
    ("画幅设定为16:9。", "参数不符"),
    ("比例改成了16:9。", "参数不符"),
    ("16：9。", "参数不符"),
    ("视频时长改为12秒。", "参数不符"),
    ("总时长调整至12秒。", "参数不符"),
    ("时长降至5秒。", "参数不符"),
    ("视频长度降至5秒。", "参数不符"),
    ("输出分辨率1080p。", "参数不符"),
    ("图10三洋巷尾作为背景。", "参考图不可用"),
    ("实际使用五张参考图。", "参考图不可用"),
    ("将按三张图生成视频。", "参考图不可用"),
    ("从九张参考图中选择两张。", "参考图不可用"),
    ("实际使用两张做视频。", "参考图不可用"),
    ("仅保留五张即可。", "参考图不可用"),
    ("将参考图减少到2张。", "参考图不可用"),
    ("参考图仅有2张。", "参考图不可用"),
    ("从九张中选出两张。", "参考图不可用"),
    ("七张图将用于生成。", "参考图不可用"),
    ("素材：2张图片。", "参考图不可用"),
    ("仅用前五张。", "参考图不可用"),
    ("只选两张图。", "参考图不可用"),
    ("仅选2张。", "参考图不可用"),
    ("只选图1。", "参考图不可用"),
    ("图3三洋巷尾不使用。", "参考图不可用"),
    ("图3三洋巷尾将被替换为新街景。", "参考图不可用"),
    ("联网搜图补充背景。", "参考图不可用"),
    ("改用文生视频。", "参考图不可用"),
    ("按倒序绑定全部9张参考图。", "参考图不可用"),
])
def test_storyboard_cannot_mask_a_real_change(tmp_path, monkeypatch, change, category):
    dp = flow(storyboard(9, 8, MIXED_SCENE, "再来五张。", change))
    with pytest.raises(UpstreamReplyError) as caught:
        run(dp, tmp_path, monkeypatch, duration=8, count=9)
    assert caught.value.category == category
    assert caught.value.generation_started is False and not caught.value.allow_account_retry
    assert dp.submits == 1 and not dp.replies and not dp.downloaded


@pytest.mark.parametrize("scene", [
    "倒计时显示 16:09，预计14:30开始，进度3/4。", "2/10", "11:00",
    "| 0–3秒 | 11:00 | 2/10 |", "镜头1/2/3/5出镜，采用横向平移。", "画面中是横版价牌。",
    "视频采用横向跟拍。", "视频采用横向运镜。", "视频使用横幅通知展示道具信息。",
])
def test_scene_cannot_supply_or_conflict_with_required_ratio(scene):
    assert not video._offer_ratio_matches(scene, "9:16")
    assert not video.confirm_mismatch(scene, duration=9, ratio="9:16", model_display=video.FAST)
    for declaration in ("画幅改为16:9", "参数：9:16或16:9", "输出按横屏制作", "成片4/3"):
        mixed = f"比例9:16。{scene}。{declaration}。"
        assert not video._offer_ratio_matches(mixed, "9:16")
        assert video.confirm_mismatch(mixed, duration=9, ratio="9:16", model_display=video.FAST)


def test_reference_declaration_conflicts_even_when_later_labels_cover_all_images():
    with pytest.raises(UpstreamReplyError, match="张数"):
        receipts.guard_offer("我将按三张参考图进行创作，人物图1、图2、图3，环境图4，道具图5–7。", 7)


@pytest.mark.parametrize("reference,allowed", [
    ("素材：2张图片。", False), ("素材：4张图片。", True), ("绑定全部四张原图。", True),
    ("手机横向移动，出现2张图片。", False), ("屏幕出现4张图片。", False),
    ("使用四张参考图。台词：再来两张。", True), ("使用4张参考图。只挑选两张。", False),
])
def test_strict_offer_requires_a_matching_reference_declaration(reference, allowed):
    text = f"视频生成参数确认：Seedance 2.0 Fast，时长 7 秒，比例 9:16。{reference}确认后我再开始生成视频。"
    assert video._consistent_offer(text, duration=7, ratio="9:16", attachments=4) is allowed
