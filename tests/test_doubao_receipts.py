"""脱敏的主会话、子线程及任务面板回放。测试不连接豆包。"""
import json
import subprocess
from pathlib import Path

import pytest

from dola_pool.dialogue.generation_errors import UpstreamReplyError
from dola_pool.generation import doubao_gen as g, doubao_receipts as receipts
from dola_pool.tasks.store import TaskStore
from test_doubao import _pool, _run
from test_doubao_general_confirmation import Flow, OFFER, bound_video, offline, run
from test_doubao_threads import bot, chain, parent, recover, stray, video


def attached(*images):
    return {"user_type": 1, "index_in_conv": 1, "message_id": "user",
            "content_block": [{"content": {"attachment_block": {"attachments": [
                {"image": {"uri": ref}} for ref in images]}}}]}


def card(*refs, search=False):
    message = video(tool_name_list=["image_search"] if search else [])
    message["ext"]["user_creation"] = json.dumps({"result": {"ref_content": json.dumps({
        "ref_resources": [{"image_ori": {"uri": key}} for key in refs]})}})
    return message


@pytest.mark.parametrize("used,search,state", [
    (["a", "b"], False, "verified"), (["a"], False, "mismatch"),
    (["a", "b", "foreign"], False, "mismatch"), (["a", "foreign"], False, "mismatch"),
    (["a", "b"], True, "search"), ([], False, "unknown"),
])
def test_recovery_validates_all_originals(tmp_path, monkeypatch, used, search, state):
    dp = Flow([chain(attached("a", "b"), parent(), stray())], [chain(card(*used, search=search))])
    result = recover(dp, tmp_path, monkeypatch, reference_count=2)
    r = result["doubao_receipt"]
    assert r["agent"] == "Agent-GeneralTask" and r["delegated"]
    assert r["tool"] == "image_to_video" and r["model"] == "Seedance 2.0 Fast"
    assert r["binding"] == state and bool(result["validation_error"]) == (state in ("mismatch", "search"))
    assert result["local_path"] and len(dp.downloaded) == 1 and not dp.submits and not dp.replies
    assert "foreign" not in json.dumps(r)


def test_cannot_merge_partial_or_unrelated_receipts():
    first, second = card("a"), card("b")
    full = card("a", "b")
    assert "不匹配" in g.reference_substitution_error([chain(first), chain(second)], "v0abc", ["a", "b"])
    assert "不匹配" in g.reference_substitution_error([chain(full), chain(second)], "v0abc", ["a", "b"])
    first["content_block"][0]["content"]["rich_media_layout_block"]["media"][0]["creation"]["id"] = "other"
    assert not g.reference_substitution_error(chain(first), "v0abc", ["a"])


def test_original_upload_missing_cannot_shrink_expected_count(tmp_path, monkeypatch):
    dp = Flow([chain(attached("ref0"), parent())], [chain(card("ref0"))])
    result = recover(dp, tmp_path, monkeypatch, reference_count=4)
    assert result["doubao_receipt"]["binding"] == "unknown" and result["doubao_receipt"]["expected"] == 4
    assert not result["validation_error"]


def test_delegation_delivers_file_without_claiming_verified_binding(tmp_path, monkeypatch):
    offer = chain(bot(13, OFFER))
    usage = {"tracking_params": {"model_keys": ["seedance_2_0_fast"]}}
    dp = Flow([offer, offer, chain(parent(commerce_model_data_v1=usage), stray())],
              [chain(bot(22, "已生成", blocks=[{"rich_media_layout_block": {"media": [
                  {"creation": {"video": {"vid": "v0abc"}}}]}}],
                         tools=[{"tool_name": "video_generation", "status": 4}]))])
    events = []
    result = run(dp, tmp_path, monkeypatch, on_poll=lambda now, **kw: events.append(kw))
    summary = [e["doubao_receipt"] for e in events if "doubao_receipt" in e][-1]
    assert summary == result["doubao_receipt"]
    assert summary["tool"] == "video_generation" and summary["model"] == "Seedance 2.0 Fast"
    assert summary["binding"] == "unknown" and not result["validation_error"]
    assert result["local_path"] and result["delegated_video"]
    assert dp.submits == 1 and dp.replies == ["确认生成"] and len(dp.downloaded) == 1


@pytest.mark.parametrize("text", [
    "图3三洋巷尾", "图 3 三洋巷尾", "参考图**3** 三洋巷尾", "图３三洋巷尾",
    "图3（三洋巷尾）", "图3：三洋巷尾", "图三：三洋巷尾", "图三三洋巷尾",
    "原图2二叔、图1一号车、图4五一路", "图3十字路口", "图2两人并肩",
    "图1至图4，第四张参考图用于背景。", "图4与图2是道具，图1与图3是人物。",
    "图3三洋巷尾，价牌写五元一张。", "图2张姐，图3张三，图4张老板。",
    "构图9:16，地图12号路，截图10。", "全程不替换参考图，不使用文生视频。",
    "图3三洋巷尾，图2 8岁男孩。", "图1一号车、图2二叔，不会忽略图1。",
    "不使用图2中的文字，图3三洋巷尾不使用字幕。", "禁止换图，避免替换原图。",
    "图3三洋巷尾，不换图、不丢弃图2、不改用文生视频。", "使用全部4张参考图，图1至4。",
    "图1—五一路，图2—早餐车。", "图1人物推门，画面切换图2场景。",
    "图3的原始字幕全部移除。", "图1手持一张照片，图2为背景。",
    "图3三洋巷尾不替换。", "图3（三洋巷尾）不会被弃用。", "图2 8 岁男孩、图3 三洋巷尾。",
    "图1张姐、图2三洋巷尾，图3甲，图4为道具。", "图4三洋巷尾，图1图2图3分别为三个人物。",
    "图3、5位顾客。", "图3、5秒后切换。", "图3字幕移除。", "图3字幕不使用。", "图3角标将移除。",
    "图3三洋巷尾的水印移除。", "不会替换图3。", "不会替换图3，也不会舍弃图4。",
    "仅使用图1至图4。", "仅使用图1、2、3、4。", "仅使用图1、图2、图3和图4。",
    "仅使用图1至4生成视频。", "图片9:16竖屏。", "仅使用参考图1、2、3、4作为参考。",
    "图4中山路、图3三洋巷尾。", "不使用图4中的字幕。", "前景中第五张桌子。",
])
def test_offer_distinguishes_numbers_in_names_from_reference_indices(text):
    receipts.guard_offer(text, 4)


@pytest.mark.parametrize("change,reason", [
    ("图0", "图号"), ("图00", "图号"), ("图05", "图号"), ("图33三洋巷尾", "图号"),
    ("图5五一路", "图号"), ("参考图十", "图号"), ("原图十一", "图号"),
    ("图十三", "图号"), ("图五", "图号"), ("图１２", "图号"), ("图一二", "图号"),
    ("第5张参考图", "图号"), ("图1至图10", "图号"), ("图10共用一个背景", "图号"),
    ("图10：3位人物", "图号"), ("图1至10", "图号"), ("图1、2、3、5", "图号"),
    ("图1二", "图号"), ("图3十", "图号"), ("图五1", "图号"), ("图片5", "图号"),
    ("只使用3张参考图", "张数"), ("使用五张原图", "张数"),
    ("仅使用图2", "部分"), ("忽略图3", "弃用"), ("图3：不再使用", "弃用"),
    ("不使用图4", "弃用"), ("不使用图3三洋巷尾", "弃用"), ("删除第4张原图", "弃用"),
    ("图3三洋巷尾不用", "弃用"), ("图3（三洋巷尾）暂不参与本次生成", "弃用"),
    ("图4不纳入成片", "弃用"), ("图3三洋巷尾被替换", "替换"), ("换掉图2", "替换"),
    ("不得不换图", "替换"), ("不会忽略图1，但会忽略图3", "弃用"),
    ("图3三洋巷尾将被替换为新的街景", "替换"), ("图3（三洋巷尾）换成其他场景", "替换"),
    ("图1—五", "图号"), ("图三十", "图号"), ("图十六", "图号"), ("图片0", "图号"),
    ("不能不替换原图", "替换"), ("不使用文生视频，但改用文生视频", "文生视频"),
    ("将图3替换为其他图片", "替换"), ("将联网搜索合适的背景图", "搜图"),
    ("换用文生视频", "文生视频"), ("按倒序绑定参考图", "顺序"),
    ("舍弃图4中山路", "弃用"), ("舍弃图4中的全部内容", "弃用"), ("图4中山路不使用", "弃用"),
    ("图3三洋巷尾不作为参考", "弃用"), ("仅保留三张进行创作", "张数"), ("第5张将作为背景", "图号"),
    ("图1和图2顺序对调", "顺序"), ("图9：16岁学生", "图号"), ("图3、5", "图号"),
    ("仅使用图1至图3", "部分"), ("仅使用图1、2、4", "部分"), ("仅使用图1至图4，但只用图1", "部分"),
    ("不会替换图3，但会替换图4", "替换"), ("不会替换图3，但会舍弃图4", "弃用"),
    ("\n| 图2 | 道具 | 弃用 |\n", "用途表"),
])
def test_offer_reports_specific_conflict_even_after_a_valid_scene(change, reason):
    from dola_pool.dialogue import failure_text

    with pytest.raises(UpstreamReplyError) as caught:
        receipts.guard_offer("按上传顺序使用全部4张参考图，图3三洋巷尾。" + change + "。", 4)
    error = caught.value
    assert error.generation_started is False and not error.allow_account_retry
    summary = failure_text.summarize(str(error))
    assert "本地" in summary and reason in summary and "上游·" not in summary
    assert "三洋巷尾" not in summary


def test_valid_names_cannot_hide_a_later_out_of_bounds_number():
    for count in range(1, 10):
        for i in range(1, count + 1):
            for name in ("一号", "二叔", "三洋巷尾", "五一路", "十字路口"):
                scene = f"图{i}{name}。"
                receipts.guard_offer(scene, count)
                with pytest.raises(UpstreamReplyError, match="图号"):
                    receipts.guard_offer(scene + f"图{count + 1}{name}。", count)


@pytest.mark.parametrize("change", [
    "将联网搜图补充素材", "使用本次上传的 2 张参考图", "仅使用其中三张图", "仅使用两张参考图。",
    "将联网搜索参考图片作为背景。", "仅用首图", "将从网上检索相关图片。", "只使用一张。",
    "只使用第一张参考图。", "第五张参考图用于背影。", "跳过第一张参考图。", "舍弃第一张图，保留第二张图。",
    "排除第一张。", "停止使用第一张参考图。",
    "将联网搜索合适的背景图。", "将使用网络图片作为背景。", "禁止联网搜图，但会采用外部图库的图片。",
])
def test_guard_does_not_authorize_a_subset(tmp_path, monkeypatch, change):
    dp = Flow([chain(bot(13, OFFER + change))], [])
    with pytest.raises(UpstreamReplyError) as err:
        run(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and not dp.replies and not err.value.allow_account_retry


def test_explicit_no_search_all_images_can_confirm(tmp_path, monkeypatch):
    offer = chain(bot(13, OFFER + "仅使用四张参考图，不会联网搜索参考图片，不使用网络图片。场景中一张桌子。"))
    dp = Flow([offer, offer, chain(parent())], [chain(bound_video())])
    assert not run(dp, tmp_path, monkeypatch)["validation_error"]
    assert dp.submits == 1 and dp.replies == ["确认生成"]


@pytest.mark.parametrize("source", ["gen_detail", "ref_content"])
def test_complementary_fields_cannot_prove_binding(source):
    raw = video()
    data = {"ref_images": [{"uri": "a"}], "ref_resources": [{"image_ori": {"uri": "b"}}]}
    if source == "gen_detail":
        raw["content_block"][0]["content"]["rich_media_layout_block"]["media"][0]["creation"][source] = data
    else:
        raw["ext"]["user_creation"] = {"result": {source: json.dumps(data)}}
    assert "不匹配" in g.reference_substitution_error(chain(raw), "v0abc", ["a", "b"])


@pytest.mark.parametrize("restart", [False, True])
def test_failed_download_cannot_clear_binding_conflict(tmp_path, monkeypatch, restart):
    watch = g.doubao_threads.Delegation()
    dp = Flow([chain(attached("a", "b"), parent())],
              [chain(card("a")), chain(), chain(card("a", "b"))])
    with monkeypatch.context() as patch:
        def failed(*a, **kw):
            raise TimeoutError("download")
        patch.setattr(g, "_deliver", failed)
        with pytest.raises(TimeoutError):
            recover(dp, tmp_path, monkeypatch, reference_count=2, delegation=watch)
    assert watch.receipt.report["binding"] == "mismatch"
    if restart:
        old = watch.receipt.report
        watch = g.doubao_threads.Delegation()
        watch.receipt.restore(old)
    recover(dp, tmp_path, monkeypatch, reference_count=2, delegation=watch)
    assert watch.receipt.report["has_video"] and watch.receipt.report["binding"] == "mismatch"
    result = recover(dp, tmp_path, monkeypatch, reference_count=2, delegation=watch)
    assert "不匹配" in result["validation_error"] and result["doubao_receipt"]["matched"] == 1
    assert result["local_path"] and len(dp.downloaded) == 1 and not dp.submits and not dp.replies


def test_search_is_sticky_even_when_final_card_is_clean(tmp_path, monkeypatch):
    dp = Flow([chain(parent()), chain(stray())], [
        chain(bot(20, "正在处理", tools=[{"tool_name": "image_search", "status": 4}])),
        chain(bound_video())])
    result = run(dp, tmp_path, monkeypatch)
    assert "image_search" in result["validation_error"] and result["local_path"]
    assert dp.submits == 1 and not dp.replies


def test_tiebreak_respects_usage_and_tracks_only_qualified_attempts(tmp_path, monkeypatch):
    _, pool = _pool(tmp_path, monkeypatch)
    calls = []

    async def generate(account, *args, **kwargs):
        calls.append(account)
        return {"account": account, "local_path": "v.mp4", "conversation_id": "demo"}
    pool._generate_effective = generate
    history = [{"account": "db2", "doubao_receipt": dict(
        expected=4, has_video=True, binding="verified", agent="Agent-Creation",
        tool="image_to_video", model="Seedance 2.0 Fast")}]
    row = dict(attempt_history=json.dumps(history), status="completed")
    stats = receipts.route_stats([row] * 5)
    assert receipts.route_preference(receipts.route_stats([row] * 3)["db2"]) > 0
    for i in range(2):
        _run(pool.generate_video("p", "9:16", 5, receipts.FAST_ID, max_attempts=1,
                                 reference_image_paths=["x"], fast_routes=stats))
    assert calls == ["db2", "db1"]


def test_recovered_receipt_is_scoped_to_original_attempt(tmp_path):
    store = TaskStore(str(tmp_path/"db"))
    raw = [{"account": "one", "conversation_id": "past"}, {"account": "two", "conversation_id": "new"}]
    store._conn.execute("INSERT INTO tasks(id,account,conversation_id,attempt_history,status,model,created_at,updated_at,"
                        "execution_mode,reference_count) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        ("video_test", "two", "new", json.dumps(raw), "completed", receipts.FAST_ID, 1, 2, "chat", 4))
    store._conn.commit()
    info = dict(agent="Agent-Creation", binding="verified", expected=4, tool="image_to_video",
                has_video=True, model="Seedance 2.0 Fast")
    store.record_doubao_receipt("video_test", "one", "past", info)
    assert receipts.latest(store.get("video_test")) == {}
    for _ in range(2):
        store.record_doubao_receipt("video_test", "two", "new", info)
    row = store.get("video_test")
    assert receipts.latest(row) == info and row["updated_at"] == 2
    assert json.loads(row["attempt_history"])[0] == raw[0]
    assert store.fast_route_stats()["two"]["verified_creator"] == 1


def test_receipt_html_escapes_and_distinguishes_missing():
    html = (Path(__file__).parents[1]/"web/index.html").read_text()
    fn = html[html.index("function doubaoReceipt("):html.index("function attemptHistory(")]
    subprocess.run(["node", "-e", fn + """
const esc=s=>String(s).replaceAll('<','&lt;'), assert=require('assert');
assert.equal(doubaoReceipt({}), '');
const r={agent:'Agent-GeneralTask',tool:'video_generation',model:'<script>',binding:'unknown',expected:4};
const out=doubaoReceipt({doubao_receipt:r});
assert(out.includes('未提供完整的逐图绑定明细')&&out.includes('video_generation')&&!out.includes('<script>'));
assert(doubaoReceipt({doubao_receipt:{...r,matched:4,binding:'verified'}}).includes('已绑定 4/4'));
assert(doubaoReceipt({doubao_receipt:{...r,binding:'search'}}).includes('联网搜图'));
"""], check=True)


def test_direct_delivery_does_not_treat_a_text_claim_as_model_evidence(tmp_path, monkeypatch):
    claimed = bot(10, "本次使用 Seedance 2.0 Fast 生成，完成后会通知你。", agent="Agent-Creation")
    dp = Flow([chain(claimed, bound_video(req_key=""))], [])
    result = run(dp, tmp_path, monkeypatch)
    assert result["doubao_receipt"]["model"] == ""
    assert result["doubao_receipt"]["binding"] == "verified"
    assert not result["validation_error"] and len(dp.downloaded) == 1 and not dp.replies


def test_restore_keeps_previous_search_and_mini_evidence():
    r = receipts.Receipt()
    r.restore({"binding": "search", "model": "Seedance 2.0 Mini", "agent": "Agent-GeneralTask"})
    r.expect({"a", "b"}, 2)
    raw = card("a", "b")
    r.observe([raw], g._messages([raw]), True, "v0abc")
    assert "image_search" in r.error() and "Mini" in r.fast_error()
    assert "Mini" in r.report["model"] and "Fast" in r.report["model"]


def test_upload_duplicate_never_submitted(tmp_path, monkeypatch):
    dp = Flow([chain()], [])
    dp.normalize_image_paths = lambda p: p
    dp.upload_image = lambda *a: {"uri": "duplicate"}
    monkeypatch.setattr(g, "_site", lambda: dp)
    with pytest.raises(UpstreamReplyError) as exc:
        g.generate_doubao_video(account="a", prompt="p", model=receipts.FAST_ID,
                                duration=11, ratio="9:16", cookie_state_path=tmp_path / "state",
                                output_dir=tmp_path, reference_image_paths=["a", "b"])
    assert not exc.value.allow_account_retry and not dp.submits


def test_last_check_sees_search_during_delegation_and_only_polls(tmp_path, monkeypatch):
    changed = chain(parent(), bot(15, blocks=[{"generic_tool_block": {"tool_name": "image_search"}}]))
    dp = Flow([chain(bot(13, OFFER)), changed, chain(stray())], [chain(bound_video())])
    result = run(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and not dp.replies and dp.thread_reads == ["thread-A"]
    assert "image_search" in result["validation_error"] and result["doubao_receipt"]["binding"] == "search"
