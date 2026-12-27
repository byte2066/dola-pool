"""c73cdc39b2 同类委派图生视频，只用脱敏的本地消息桩。"""
import json

import pytest

from test_doubao_general_confirmation import Flow, OFFER, bound_video, offline, run
from test_doubao_threads import bot, chain, parent, recover, video
from test_doubao_receipts import attached

REFS = [f"ref{i}" for i in range(4)]


def offer_flow(*children):
    offer = chain(bot(13, OFFER))
    return Flow([offer, offer, chain(parent())], list(children))


def test_sparse_fast_image_video_delivers_on_first_result(tmp_path, monkeypatch):
    dp = offer_flow(chain(video()))
    result = run(dp, tmp_path, monkeypatch)
    receipt = result["doubao_receipt"]
    assert not result["validation_error"] and result["local_path"]
    assert receipt["binding"] == "unknown" and receipt["matched"] == 0
    assert receipt["expected"] == 4 and receipt["confirmed"] and receipt["delegated"]
    assert len(dp.thread_reads) == 1 and dp.submits == 1 and len(dp.downloaded) == 1
    assert dp.replies == ["确认生成"]


def test_sparse_fast_image_video_after_restart(tmp_path, monkeypatch):
    from dola_pool.generation import doubao_threads
    watch = doubao_threads.Delegation()
    watch.confirmed = True
    dp = Flow([chain(attached(*REFS), parent())], [chain(video())])
    result = recover(dp, tmp_path, monkeypatch, reference_count=4, delegation=watch)
    assert not result["validation_error"] and result["doubao_receipt"]["binding"] == "unknown"
    assert len(dp.downloaded) == 1 and not dp.submits and not dp.replies


@pytest.mark.parametrize("tool", ["image_search", "text_to_video"])
def test_explicit_substitution_on_first_snapshot_is_still_an_error(tmp_path, monkeypatch, tool):
    dp = offer_flow(chain(bot(15, tools=[dict(tool_name=tool, status=4)]), video()))
    result = run(dp, tmp_path, monkeypatch)
    assert result["validation_error"] and result["local_path"]
    assert dp.submits == len(dp.thread_reads) == len(dp.downloaded) == 1


def split_card(refs, *, existing=False, other=False):
    card = bound_video() if existing else video()
    item = card["content_block"][0]["content"]["rich_media_layout_block"]["media"][0]["creation"]
    item["id"] = 123
    detail = {"ref_resources": json.dumps([{"image_ori": {"uri": u}} for u in refs])}
    extra = bot(22, user_creation={"999" if other else "123": {"ref_content": json.dumps(detail)}})
    return chain(card, extra)


@pytest.mark.parametrize("refs,existing,other,state", [
    (REFS, False, False, "verified"), (REFS[:3], False, False, "mismatch"),
    (["foreign"], True, False, "mismatch"), (["foreign"], True, True, "verified"),
])
def test_separate_binding_message_is_scoped_to_creation(tmp_path, monkeypatch, refs, existing, other, state):
    dp = offer_flow(split_card(refs, existing=existing, other=other))
    result = run(dp, tmp_path, monkeypatch)
    assert result["doubao_receipt"]["binding"] == state
    assert bool(result["validation_error"]) == (state == "mismatch")


def test_distinct_threads_cannot_share_a_creation_id(tmp_path, monkeypatch):
    card, extra = split_card(REFS)["messages"]
    first, second = parent(thread="one"), dict(parent(thread="two"), message_id="m14", index_in_conv=14)
    dp = Flow([chain(first, second)], [chain(card), chain(extra)])
    result = run(dp, tmp_path, monkeypatch)
    assert set(dp.thread_reads) == {"one", "two"}
    assert result["doubao_receipt"]["binding"] == "unknown"


@pytest.mark.parametrize("same_thread", [True, False])
def test_model_usage_without_binding_data_does_not_prove_image_use(tmp_path, monkeypatch, same_thread):
    usage = {"tracking_params": {"model_keys": ["seedance_2_0_fast"]}}
    main = parent(commerce_model_data_v1=usage)
    if not same_thread:
        other = dict(parent(thread="other", commerce_model_data_v1=usage), message_id="m14")
        dp = Flow([chain(parent(), other)], [chain(video(req_key="")), chain()])
    else:
        dp = Flow([chain(main)], [chain(video(req_key=""))])
    result = run(dp, tmp_path, monkeypatch)
    assert not result["validation_error"]
    assert result["doubao_receipt"]["binding"] == "unknown"


@pytest.mark.parametrize("detail", ["broken", [{"invalid": "foreign"}]])
def test_malformed_binding_is_never_claimed_as_verified(tmp_path, monkeypatch, detail):
    card = video()
    item = card["content_block"][0]["content"]["rich_media_layout_block"]["media"][0]["creation"]
    item["gen_detail"] = {"ref_images": detail}
    result = run(offer_flow(chain(card), chain(video())), tmp_path, monkeypatch)
    assert not result["validation_error"] and result["doubao_receipt"]["binding"] == "unknown"


def test_public_receipt_only_exposes_the_current_completed_attempt(tmp_path, monkeypatch):
    import asyncio
    from test_auto_recover import _server
    from test_doubao_threads import FAST
    server = _server(tmp_path, monkeypatch, None)
    monkeypatch.setattr(server, "_auth", lambda _: {"api_key_hash": None})
    history = [{"account": "acc1", "conversation_id": "conv1",
                "doubao_receipt": {"binding": "unknown", "expected": 4, "has_video": True}}]
    server.store.update("video_t1", model=FAST, status="completed", reference_count=4,
                        video_url="https://example.com/out.mp4", error="", attempt_history=json.dumps(history))
    def query():
        return asyncio.run(server.get_video("video_t1"))
    result = query()
    assert result.status == "completed" and result.reference_binding == "unknown" and result.video_url
    assert "conv1" not in result.model_dump_json()
    server.store.update("video_t1", status="failed")
    assert query().reference_binding is None
    server.store.update("video_t1", status="completed", conversation_id="different")
    assert query().reference_binding is None


@pytest.mark.parametrize("conflict", ["wrong-tool-video", "unreadable-creation", "unreadable-detail"])
def test_unlinked_details_do_not_prove_binding(tmp_path, monkeypatch, conflict):
    card = video()
    if conflict == "wrong-tool-video":
        tool = json.loads(card["ext"]["ai_creation_tool_list"])[0]
        card["ext"]["ai_creation_tool_list"] = [dict(tool, vid="other")]
    elif conflict == "unreadable-creation":
        card["ext"]["user_creation"] = "not-json"
    else:
        item = card["content_block"][0]["content"]["rich_media_layout_block"]["media"][0]["creation"]
        item["gen_detail"] = "not-json"
    result = run(offer_flow(chain(card)), tmp_path, monkeypatch)
    assert not result["validation_error"] and result["doubao_receipt"]["binding"] == "unknown"


@pytest.mark.parametrize("first_detail", [True, False])
@pytest.mark.parametrize("refs,scope,state", [
    (REFS, "same", "verified"), (REFS[:2], "same", "mismatch"),
    (["foreign"], "same", "mismatch"), (["foreign"], "another", "unknown"),
])
def test_receipt_across_polls_only_for_the_original_creation(tmp_path, monkeypatch, first_detail, refs, scope, state):
    card, extra = split_card(refs)["messages"]
    card["conversation_id"] = "same"
    extra["conversation_id"] = scope
    first, second = (extra, card) if first_detail else (card, extra)
    dp = offer_flow(chain(first), chain(second), chain(card))
    result = run(dp, tmp_path, monkeypatch)
    if not first_detail:
        state = "unknown"
        assert len(dp.thread_reads) == 1
    assert result["doubao_receipt"]["binding"] == state
    assert bool(result["validation_error"]) == (state == "mismatch")
    assert dp.submits == 1 and len(dp.downloaded) == 1


# 4bde0b70de 的核对清单，替换掉业务素材名称。
CHECKLIST = """# 视频创作智能体｜生成参数核对清单
✅ 模型：**Seedance 2.0 Fast**（不更换其他模型）
✅ 生成模式：**多图参考图生视频 image_to_video**
✅ 参考图（按上传顺序绑定全部4张原参考图，不增删、不替换、不联网搜图、不改成纯文字生成）
1. 图1：角色一
2. 图2：角色二
3. 图3：场景
4. 图4：道具
✅ 总时长：**14 秒**
✅ 画面比例：**9:16**
✅ 分辨率：720p
✅ 分镜：沿用原5个镜头完整分镜，硬切转场
请确认，确认后才提交生成。"""


@pytest.mark.parametrize("notice", ["", "本次加收五元，", "本次另收服务费，", "需付三块钱，", "请确认付费，"])
def test_general_checklist_preserves_uploaded_images_and_confirms_once(tmp_path, monkeypatch, notice):
    from dola_pool.generation import doubao_gen

    monkeypatch.setattr(doubao_gen.config, "DOUBAO_ALLOW_PAID", False)
    first = chain(bot(10, "请先确认视频参数。"))
    offer = chain(bot(14, CHECKLIST.replace("请确认，", notice + "请确认，")))
    dp = Flow([first, first, offer, offer, chain(parent())], [chain(video())])
    result = run(dp, tmp_path, monkeypatch, duration=14)
    assert not result["validation_error"] and result["local_path"] and not result["doubao_paid"]
    assert dp.submits == 1 and dp.replies == ["确认生成"]


@pytest.mark.parametrize("changed", [
    CHECKLIST.replace("不改成", "改成"), CHECKLIST.replace("不改成", "不得不改成"),
    CHECKLIST.replace("不改成", "改用"), CHECKLIST.replace("不替换", "替换图1"),
    CHECKLIST.replace("不改成纯文字生成", "改为文生视频 text_to_video"),
    CHECKLIST.replace("不改成纯文字生成", "改为文生视频"),
    CHECKLIST.replace("请确认，", "请同意扣款，请确认，"),
    CHECKLIST.replace("不更换", "更换"),
    CHECKLIST.replace("请确认，", "请确认授权，"),
    CHECKLIST.replace("不联网搜图", "将联网搜图"), CHECKLIST.replace("14 秒", "13 秒"),
    CHECKLIST.replace("720p", "1080p"), CHECKLIST.replace("9:16", "16:9"),
    CHECKLIST.replace("请确认，确认后才提交生成。", "请确认角色名称。"),
    CHECKLIST + "参考图无法读取，改为纯文字生成。"
])
def test_general_checklist_conflicts_never_confirm(tmp_path, monkeypatch, changed):
    from dola_pool.dialogue.generation_errors import UpstreamReplyError
    offer = chain(bot(14, changed))
    dp = Flow([offer, offer], [])
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch, duration=14)
    assert "确认生成" not in dp.replies and dp.submits == 1 and not dp.downloaded


# 8368341c：上游方案已经完整，不应因“不增删或替换素材”多发一轮纠偏。
MULTI_OFFER = """将按上传顺序使用 4 张参考图，逐图对应角色、场景和道具，严格沿用你提供的 5 个镜头、台词、站位、表演、音效及限制，不增删或替换素材。
- **模型**：seedance 2.0 fast
- **时长**：14 秒
- **比例**：9:16
视频生成消耗较高，确认后将按以上方案开始后台生成。是否按以上参数开始生成视频？"""


@pytest.mark.parametrize("constraint", [
    "不增删或替换素材", "不会替换、增删参考图", "不更换、替换或增删原图", "不替换任何参考图",
    "不增删或替换素材，另收五元", "禁止联网搜图、替换/增删参考图、禁止纯文字生成", "严禁增删或替换原始参考图",
])
def test_negated_image_changes_dont_request_a_second_plan(tmp_path, monkeypatch, constraint):
    offer = chain(bot(13, MULTI_OFFER.replace("不增删或替换素材", constraint)))
    dp = Flow([offer, offer, chain(parent())], [chain(video())])
    result = run(dp, tmp_path, monkeypatch, duration=14)
    assert dp.replies == ["确认生成"] and dp.submits == 1
    assert not result["validation_error"] and result["doubao_receipt"]["binding"] == "unknown"


@pytest.mark.parametrize("constraint", [
    "替换素材", "不增删，但替换素材", "不增删或替换素材，另行替换图2", "不能不替换素材",
    "不替换参考图但要切换模型", "不替换参考图，改用文生视频",
    "不替换参考图，增删角色素材", "不增删或替换素材，但只使用前两张参考图",
])
def test_negation_must_not_hide_an_independent_change(tmp_path, monkeypatch, constraint):
    from dola_pool.dialogue.generation_errors import UpstreamReplyError
    offer = chain(bot(13, MULTI_OFFER.replace("不增删或替换素材", constraint)))
    dp = Flow([offer, offer, chain(bot(18, "不能确认", agent="豆包"))], [])
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch, duration=14)
    assert "确认生成" not in dp.replies


# 94e12cbc 的纠偏清单由普通助手转述，先前短确认只请求接管。
REDIRECTED = CHECKLIST.replace("原参考图，不增删、不替换、不联网搜图、不改成纯文字生成",
                               "原图，逐图对应原分镜，不增删/替换/联网搜图").replace(
                                   "请确认，确认后才提交生成。", "请确认参数，确认后才启动生成。")


def test_slash_checklist_from_general_task_needs_no_correction(tmp_path, monkeypatch):
    offer = chain(bot(13, REDIRECTED))
    dp = Flow([offer, offer, chain(parent())], [chain(video())])
    result = run(dp, tmp_path, monkeypatch, duration=14)
    assert not result["validation_error"] and result["doubao_receipt"]["binding"] == "unknown"
    assert dp.replies == ["确认生成"] and dp.submits == 1


@pytest.mark.parametrize("scope", [{"conversation_id": "elsewhere"}, {"thread_id": "another"}])
def test_same_proposal_in_another_conversation_never_confirms(tmp_path, monkeypatch, scope):
    from dola_pool.dialogue.generation_errors import UpstreamReplyError
    dp = Flow([chain(bot(13, REDIRECTED)), chain(dict(bot(13, REDIRECTED), **scope))], [])
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch, duration=14)
    assert dp.submits == 1 and not dp.replies


@pytest.mark.parametrize("intro", [
    "将按上传顺序使用全部4张原始参考图：图1锁定角色，图2锁定角色，图3锁定场景，图4锁定道具；"
    "严格保留5段镜头、全部台词、声线、站位、动作和环境声，不增删参考图或改用文字生成。",
    "将按上传顺序使用全部4张原图：角色一、角色二、场景、道具，严格沿用给出的5个镜头和音效。",
])
def test_original_general_proposals_need_no_plain_relay(tmp_path, monkeypatch, intro):
    offer = chain(bot(13, intro + MULTI_OFFER[MULTI_OFFER.index("\n"):]))
    dp = Flow([offer, offer, chain(parent())], [chain(video())])
    result = run(dp, tmp_path, monkeypatch, duration=14)
    assert not result["validation_error"] and dp.submits == 1 and dp.replies == ["确认生成"]


@pytest.mark.parametrize("initial", ["请确认角色名称。", "改成 10 秒，请确认。", "使用积分，请确认。", "1080p，请确认。"])
def test_plain_relay_never_confirms_a_general_proposal(tmp_path, monkeypatch, initial):
    from dola_pool.dialogue.generation_errors import UpstreamReplyError
    first = chain(bot(13, initial))
    dp = Flow([first, first, chain(bot(18, REDIRECTED, agent="豆包"))], [])
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch, duration=14)
    assert dp.submits == 1 and "确认生成" not in dp.replies


PLAIN_HANDOFF = """收到，已按要求提交给视频创作智能体：
✅ 模型固定：Seedance 2.0 Fast
✅ 模式：多图参考图生视频 image_to_video
✅ 参考图：按上传顺序绑定全部4张原图（图1角色一、图2角色二、图3场景、图4道具），逐图对应分镜，不增删、不替换、不联网搜图、不转纯文字生成
✅ 参数：9:16，总时长14秒，720p
✅ 严格沿用分镜、台词、声线、站位、表演、音效、硬切、无字幕无BGM等全部约束，不再优化、补充提示词

正在渲染，等待生成完成。"""


@pytest.mark.parametrize("notice", ["", "需要支付五元，"])
def test_multiline_promise_is_not_a_receipt(tmp_path, monkeypatch, notice):
    first = chain(bot(3, "已收到原分镜", agent="豆包"))
    promise = chain(bot(8, notice + PLAIN_HANDOFF, agent="豆包"))
    offer = chain(bot(13, MULTI_OFFER))
    dp = Flow([first]*3 + [promise]*3 + [offer]*2 + [chain(parent())], [chain(video())])
    result = run(dp, tmp_path, monkeypatch, duration=14)
    assert dp.submits == 1 and len(dp.replies) == 3 and dp.replies[1:] == ["确认生成"]*2
    assert not result["validation_error"] and result["doubao_receipt"]["delegated"]


@pytest.mark.parametrize("change", [
    ("正在渲染", "需要支付五元，正在渲染"), ("720p", "1080p"), ("图4", "图3"),
    ("不替换", "替换素材"), ("不转纯文字生成", "改用文生视频"), ("不联网搜图", "联网搜图"),
    ("不转纯文字生成", "转纯文字生成"), ("不转纯文字生成", "转为纯文本生成"),
    ("不转纯文字生成", "转成文字生成"), ("不转纯文字生成", "不得不转纯文字生成"),
    ("不转纯文字生成", "不得\n不转纯文字生成"), ("不转纯文字生成", "不能\n不转纯文字生成"),
    ("9:16", "16:9"), ("Fast", "Mini"), ("正在渲染", "授权后再渲染"),
])
def test_mismatched_plain_promise_does_not_trigger_handoff(tmp_path, monkeypatch, change):
    from dola_pool.dialogue.generation_errors import UpstreamReplyError
    first = chain(bot(3, "已收到原分镜", agent="豆包"))
    promise = chain(bot(8, PLAIN_HANDOFF.replace(*change), agent="豆包"))
    dp = Flow([first]*3 + [promise]*3 + [chain(bot(13, "未确认", agent="豆包"))], [])
    with pytest.raises(UpstreamReplyError):
        run(dp, tmp_path, monkeypatch, duration=14)
    assert dp.submits == 1 and "确认生成" not in dp.replies


@pytest.mark.parametrize("newline", ["\n- ", "\r\n* ", "\n✅ ", "\n", "\n> ", "\n1. "])
def test_list_boundaries_preserve_negation_and_later_conflicts(tmp_path, monkeypatch, newline):
    from dola_pool.dialogue.generation_errors import UpstreamReplyError
    from dola_pool.generation import doubao_gen, doubao_receipts
    original = ("已接收分镜。\n- 多图参考图生视频 image_to_video，按上传顺序绑定全部4张原参考图，"
                "逐图对应原分镜，不联网搜图、不替换/增删参考图、不改成纯文字生成"
                + newline + "严格锁定角色造型和站位，5个镜头硬切，9:16竖版、总时长14s、720p。")
    first = chain(bot(3, original, agent="豆包"))
    offer = chain(bot(13, MULTI_OFFER))
    dp = Flow([first]*3 + [offer]*2 + [chain(parent())], [chain(video())])
    result = run(dp, tmp_path, monkeypatch, duration=14)
    assert dp.submits == 1 and dp.replies[-1] == "确认生成" and not result["validation_error"]
    assert doubao_gen.reference_failure(original + newline + "改成纯文字生成")
    assert doubao_gen.reference_failure(original + newline + "转为\n纯文字生成")
    with pytest.raises(UpstreamReplyError):
        doubao_receipts.guard_offer(original + newline + "将联网搜图", 4)


# 1cad96a1：后台工具名称泛化，执行用量、绑定声明和成片创作 ID 仍在。
STARTED = "已开始制作：使用 Seedance 2.0 Fast，按顺序绑定全部 4 张参考图，生成 14 秒、9:16 的短片。完成后会直接交付视频。"
FINISHED = "已按 4 张参考图和指定参数生成 14 秒竖屏视频。"


def generic_receipts(*, start=STARTED, finish=FINISHED, task_id="123", status=4, thread="thread-A", usage=True):
    model = {"tracking_params": {"model_keys": ["seedance_2_0_fast"]}} if usage else {}
    dispatch = parent(text=start, commerce_model_data_v1=model)
    card = video()
    card["ext"]["ai_creation_tool_list"] = [
        dict(tool_name="video_generation", status=status, task_id=task_id, file_type="video")]
    card["content_block"][0]["content"]["rich_media_layout_block"]["media"][0]["creation"]["id"] = "123"
    card["content_block"][-1]["content"]["text_block"]["text"] = finish
    card["thread_id"] = thread
    return chain(dispatch), chain(card)


def test_generic_delegation_returns_unknown_without_image_list(tmp_path, monkeypatch):
    offer = chain(bot(10, MULTI_OFFER))
    main, child = generic_receipts()
    dp = Flow([offer, offer, main], [child])
    result = run(dp, tmp_path, monkeypatch, duration=14)
    assert not result["validation_error"] and result["local_path"]
    assert dp.submits == 1 and dp.replies == ["确认生成"] and len(dp.downloaded) == 1
    assert result["doubao_receipt"]["binding"] == "unknown"
    assert result["doubao_receipt"]["tool"] == "video_generation"
    assert result["doubao_receipt"]["matched"] == 0 and len(dp.thread_reads) == 1


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("change,conflict", [
    ({"finish": "已改用文生视频。"}, True),
    ({"finish": "实际仅使用前两张参考图。"}, True),
    ({"finish": FINISHED.replace("4 张", "3 张")}, True),
    ({"start": STARTED.replace("4 张", "3 张")}, True),
    ({"finish": "已替换原图。"}, True),
    ({"finish": "如果仅使用前两张参考图，效果会不同。未改用文生视频。"}, False),
    ({"finish": "已生成。前两张是人物，后两张是场景。"}, False),
    ({"finish": "仅使用前景人物，背景虚化。"}, False),
])
def test_execution_card_conflicts_do_not_require_positive_claims(tmp_path, monkeypatch, recovery, change, conflict):
    from dola_pool.generation import doubao_threads
    main, child = generic_receipts(**change)
    offer = chain(bot(10, MULTI_OFFER))
    dp = Flow(([offer, offer] if not recovery else []) + [main], [child])
    if recovery:
        watch = doubao_threads.Delegation()
        watch.confirmed = True
        result = recover(dp, tmp_path, monkeypatch, duration=14, reference_count=4, delegation=watch)
    else:
        result = run(dp, tmp_path, monkeypatch, duration=14)
    assert result["doubao_receipt"]["binding"] == ("mismatch" if conflict else "unknown")
    assert bool(result["validation_error"]) == conflict
    assert len(dp.thread_reads) == 1 and dp.submits == int(not recovery)


def standalone_video(*, count=5, task="123", status=4, vid="v0abc", refs=None, text="你的视频已生成。"):
    """主会话原片有成功工具和创作 ID，没有父委派卡、助手名和逐图明细。"""
    _, child = generic_receipts(finish=text, task_id=task, status=status, thread="0")
    card = child["messages"][0]
    card["ext"].pop("agent_name")
    card["ext"]["ai_creation_tool_list"][0]["req_key"] = "seedance_v20_fast_flow"
    creation = card["content_block"][0]["content"]["rich_media_layout_block"]["media"][0]["creation"]
    if refs is not None:
        creation["gen_detail"] = {"ref_images": [{"uri": ref} for ref in refs]}
    creation["video"]["vid"] = vid
    return chain(attached(*(f"ref{i}" for i in range(count))), card)


@pytest.mark.parametrize("count", [5, 6])
@pytest.mark.parametrize("recovery", [False, True])
def test_main_video_without_parent_ack_returns_unknown(tmp_path, monkeypatch, count, recovery):
    from dola_pool.generation import doubao_threads
    from test_doubao_threads import recover
    offer = chain(bot(10, "按上传顺序使用全部参考图，是否开始生成视频？"))
    result = standalone_video(count=count)
    dp = Flow(([] if recovery else [offer, offer]) + [result, TimeoutError()], [])
    if recovery:
        watch = doubao_threads.Delegation()
        watch.confirmed = True
        watch.receipt.restore({"submitted_count": count})
        output = recover(dp, tmp_path, monkeypatch, duration=14, ratio="9:16",
                         reference_count=count, delegation=watch)
    else:
        output = run(dp, tmp_path, monkeypatch, duration=14, count=count)
    assert output["local_path"] and not output["validation_error"]
    report = output["doubao_receipt"]
    assert report["binding"] == "unknown" and report["matched"] == 0 and report["expected"] == count
    assert len(dp.downloaded) == 1 and dp.submits == int(not recovery)
    assert dp.replies == ([] if recovery else ["确认生成"])
    assert dp.reads == (1 if recovery else 3)


@pytest.mark.parametrize("refs,expected", [
    (REFS, "verified"), (["ref0"], "mismatch"), (["ref0", "ref1", "ref2", "foreign"], "mismatch"),
])
def test_main_video_with_binding_data_checks_it_immediately(tmp_path, monkeypatch, refs, expected):
    dp = Flow([standalone_video(count=4, refs=refs)], [])
    result = run(dp, tmp_path, monkeypatch)
    assert result["doubao_receipt"]["binding"] == expected
    assert bool(result["validation_error"]) == (expected == "mismatch")
    assert dp.reads == dp.submits == len(dp.downloaded) == 1
