"""e6f8767435 人物参考图提交前检查及主会话、子线程的合规终态。"""
import time

import pytest

from dola_pool.dialogue import failure_text
from dola_pool.dialogue.generation_errors import UpstreamReplyError
from dola_pool.dialogue.prompt_context import AI_REFERENCE_NOTE
from dola_pool.generation import doubao_gen as g
from test_doubao import _pool, _run
from test_doubao_general_confirmation import Flow, bound_video, offline, run
from test_doubao_threads import FAST, bot, chain, parent, recover

REJECTION = ("视频生成失败：参考素材被判定包含不符合规定的人脸。\n"
             "请进入设置入口 → 点击内容生成与产物设置 → 打开素材合规承诺后，再重新发起生成。")
TOOL = {"status": 5, "tool_name": "image_to_video", "file_type": "video", "failure_reason": "tool_failed"}
PORTRAIT = "请严格按上传的人物照片生成视频，保留原本的脸部特征。"


def setup_config(dp, status):
    def read(session, ctx, endpoint, *a, **kw):
        assert endpoint == "/creativity/user_config/get"
        if status == "unavailable":
            raise TimeoutError()
        return {"code": 0, "data": {"config_map": {
            "1": {"watermark_option": {"is_on": True}}, "2": {"portrait_auth": {"status": status}}}}}
    dp.dola_api_post_json = read


@pytest.mark.parametrize("status,expected", [(1, True), ("1", True), (0, False), ("0", False),
                                             (None, None), ("unavailable", None), (2, None), (True, None)])
def test_probe_distinguishes_unknown_from_disabled(tmp_path, monkeypatch, status, expected):
    dp = Flow([], [])
    setup_config(dp, status)
    monkeypatch.setattr(g, "_site", lambda: dp)
    monkeypatch.setattr(g, "_check_login", lambda *a: (True, "ok"))
    result = g.hello_probe(tmp_path/"state")
    assert result["ok"] and result["portrait_auth"] is expected
    assert not dp.submits


@pytest.mark.parametrize("prompt", ["图1 的人物造型", PORTRAIT, "不能改变五官，禁止出现其他角色"])
@pytest.mark.parametrize("status", [0, None, "unavailable"])
def test_final_check_before_upload_including_fixed_account(tmp_path, monkeypatch, status, prompt):
    dp = Flow([], [])
    setup_config(dp, status)
    dp.normalize_image_paths = lambda p: pytest.fail("不得开始处理上传")
    monkeypatch.setattr(g, "_site", lambda: dp)
    with pytest.raises(UpstreamReplyError, match="素材合规") as error:
        g.generate_doubao_video(account="db", prompt=prompt, ratio="9:16", duration=14, model=FAST,
                                cookie_state_path=tmp_path/"state", reference_image_paths=["a"])
    assert not error.value.allow_account_retry and not error.value.generation_started and not dp.submits


@pytest.mark.parametrize("prompt", [AI_REFERENCE_NOTE + "\n原分镜", PORTRAIT])
@pytest.mark.parametrize("status", [False, None])
def test_preflight_skips_without_spending_attempt_or_locking_account(tmp_path, monkeypatch, status, prompt):
    _, pool = _pool(tmp_path, monkeypatch)
    calls, attempts = [], []

    async def probe(name, *, force=False):
        assert force
        calls.append(name)
        return {"ok": True, "portrait_auth": status if name == "db1" else True}

    async def generate(account, *a, **kw):
        assert account == "db2"
        return {"account": account, "local_path": "x.mp4"}

    pool.probe_hello_async, pool._generate_effective = probe, generate
    _run(pool.generate_video(prompt, "9:16", 14, FAST, reference_image_paths=["a"],
                             on_account_try=lambda *args: attempts.append(args), max_attempts=1))
    assert calls == ["db1", "db2"] and attempts == [("db2", 1)]
    assert pool._schedulable(next(a for a in pool.list_accounts() if a["name"] == "db1"))


@pytest.mark.parametrize("prompt", ["仅展示遮阳伞，画面中不要出现人脸。", "参考图为无人风景，无人物。"])
def test_scene_without_people_passes_both_checks(tmp_path, monkeypatch, prompt):
    _, pool = _pool(tmp_path, monkeypatch)
    dp = Flow([chain(bound_video())], [])
    dp.normalize_image_paths = lambda paths: paths
    dp.upload_image = lambda *args: {"uri": str(args[-1])}
    monkeypatch.setattr(g, "_site", lambda: dp)
    monkeypatch.setattr(g, "_media_duration", lambda _: 14)

    async def generate(account, prompt, ratio, duration, model, **kw):
        return g.generate_doubao_video(account=account, prompt=prompt, ratio=ratio, duration=duration, model=model,
                                       cookie_state_path=tmp_path/"state", output_dir=tmp_path,
                                       reference_image_paths=kw["reference_image_paths"])

    pool._generate_effective = generate
    result = _run(pool.generate_video(prompt, "9:16", 14, FAST, max_attempts=1,
                                      reference_image_paths=[f"ref{i}" for i in range(4)]))
    assert dp.submits == 1 and result["local_path"] and not result["validation_error"]


def test_no_ready_account_bounded_even_without_attempt_limit(tmp_path, monkeypatch):
    _, pool = _pool(tmp_path, monkeypatch)
    calls = []

    async def probe(name, **kw):
        assert name not in calls
        calls.append(name)
        return {"ok": True, "portrait_auth": False if name == "db1" else None}

    pool.probe_hello_async = probe
    with pytest.raises(UpstreamReplyError, match="1 个未开启，1 个无法核实") as error:
        _run(pool.generate_video("严格还原五官", "9:16", 14, FAST, reference_image_paths=["a"],
                                 on_account_try=lambda *a: pytest.fail("不应创建尝试"),
                                 max_attempts=0, deadline=time.time() + 60))
    assert not error.value.allow_account_retry and calls == ["db1", "db2"]


def test_no_unrelated_gate():
    assert not g.needs_portrait_auth("图 1 门口和遮阳伞", ["a"])
    assert not g.needs_portrait_auth("人物参考", [])
    assert not g.material_refusal("已打开素材合规承诺，将按方案生成。")
    assert not g.material_refusal("素材均已获充分授权，无侵权违法风险。是否确认？")


def test_child_material_failure_without_numeric_code_is_terminal(tmp_path, monkeypatch):
    failed = bot(12, REJECTION, tools=[TOOL])
    dp = Flow([chain(parent())], [chain(failed)])
    with pytest.raises(UpstreamReplyError) as err:
        run(dp, tmp_path, monkeypatch)
    assert err.value.category == "素材合规" and not err.value.allow_account_retry
    assert "不符合规定的人脸" in str(err.value) and "fail_code=" not in str(err.value)
    assert dp.submits == 1 and not dp.replies and not dp.downloaded
    assert failure_text.label_for("【上游生成失败】" + REJECTION) == "素材合规"
    result = recover(dp, tmp_path, monkeypatch)
    assert result["final"] and "素材合规" in result["detail"] and "fail_code=" not in result["detail"]
    assert dp.submits == 1 and not dp.replies


def test_incomplete_or_superseded_card_does_not_override_video(tmp_path, monkeypatch):
    failed = bot(12, REJECTION, tools=[TOOL])
    assert not g.final_failure(g._messages(chain(bot(12, REJECTION, tools=[TOOL, dict(TOOL, status=2)]))))
    dp = Flow([chain(parent())], [chain(failed), chain(bound_video())])
    result = run(dp, tmp_path, monkeypatch)
    assert result["local_path"] and not result["validation_error"] and dp.submits == 1 and not dp.replies


def delayed_card(*uris, vid="v0abc", **kwargs):
    import json
    from test_doubao_threads import video
    raw = video(vid=vid, **kwargs)
    raw["ext"]["agent_name"] = "Agent-Creation"
    creation = raw["content_block"][0]["content"]["rich_media_layout_block"]["media"][0]["creation"]
    creation.update(id=123, gen_detail={"ref_images": []})
    if uris:
        raw["ext"]["user_creation"] = json.dumps({"123": {"ref_content": json.dumps({
            "ref_images": [{"image_ori": {"uri": u}} for u in uris],
            "ref_resources": [{"image": {"image_ori": {"uri": u}}} for u in uris]})}})
    return raw


ORIGINALS = ("ref0", "ref1", "ref2", "ref3")


def test_same_video_refreshes_late_user_creation_before_delivery(tmp_path, monkeypatch):
    dp = Flow([chain(delayed_card()), TimeoutError(), chain(), chain(delayed_card(*ORIGINALS))], [])
    events = []
    result = run(dp, tmp_path, monkeypatch, on_poll=lambda now, **kw: events.append(kw))
    assert [e["doubao_receipt"]["binding"] for e in events if "doubao_receipt" in e] == ["unknown", "verified"]
    assert not result["validation_error"] and result["doubao_receipt"]["matched"] == 4
    assert dp.submits == 1 and not dp.replies and len(dp.downloaded) == 1


@pytest.mark.parametrize("thread", ["thread-A", "thread-B"])
def test_recovery_waits_for_same_thread_without_resubmitting(tmp_path, monkeypatch, thread):
    from test_doubao_receipts import attached
    late = dict(delayed_card(*ORIGINALS), conversation_id="child-id", thread_id=thread)
    dp = Flow([chain(attached(*ORIGINALS), parent())], [chain(delayed_card()), chain(late)])
    result = recover(dp, tmp_path, monkeypatch, reference_count=4)
    if thread == "thread-A":
        assert not result["validation_error"] and result["doubao_receipt"]["binding"] == "verified"
        assert len(dp.thread_reads) == 2
    else:
        assert "待核验" in result["validation_error"]
    assert set(dp.thread_reads) == {"thread-A"} and not dp.replies and not dp.submits
    assert result["doubao_receipt"]["delegated"] and len(dp.downloaded) == 1


@pytest.mark.parametrize("first", [(), ("foreign",), ("foreign", "ref1", "ref2", "ref3")])
def test_delayed_upload_message_checks_all_previous_binding_fields(tmp_path, monkeypatch, first):
    from test_doubao_receipts import attached
    dp = Flow([chain(delayed_card(*first)), chain(attached(*ORIGINALS), delayed_card(*ORIGINALS))], [])
    result = recover(dp, tmp_path, monkeypatch, reference_count=4)
    if first:
        assert result["doubao_receipt"]["binding"] == "mismatch" and "不匹配" in result["validation_error"]
    else:
        assert result["doubao_receipt"]["binding"] == "verified" and not result["validation_error"]
    assert len(dp.downloaded) == 1 and not dp.submits and not dp.replies


@pytest.mark.parametrize("late,error", [
    (delayed_card(*ORIGINALS, vid="other"), "待核验"),
    (delayed_card(*ORIGINALS, req_key="seedance_v20_mini_flow"), "Mini"),
    (delayed_card(*ORIGINALS, tool_name_list=["image_search"]), "image_search"),
    (delayed_card(*ORIGINALS[:3]), "不匹配"),
    (delayed_card(), "待核验"),
])
def test_late_evidence_cannot_bypass_strict_checks(tmp_path, monkeypatch, late, error):
    dp = Flow([chain(delayed_card()), chain(late), chain(delayed_card(*ORIGINALS) if error != "待核验" else late)], [])
    result = run(dp, tmp_path, monkeypatch)
    assert error in result["validation_error"]
    assert dp.reads <= 6 and dp.submits == 1 and not dp.replies and len(dp.downloaded) == 1
