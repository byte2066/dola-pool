"""首轮语义复核。替换 HTTP 边界，保留请求、原会话二读、意图及确认回执。"""
import asyncio
import json
from copy import deepcopy

import pytest

from dola_pool.dialogue import dola_responder as ai
from dola_pool.dialogue.dola_responder import _completion
from dola_pool.generation import doubao_receipts as receipts
from test_doubao_chat_trial import FAST, IMAGES, admin, chain, offline
from test_doubao_dplus_v3 import ACK_TEXT, SPEC_LINES, QUESTION, general_plan, checklist
from test_doubao_public_dplus import api, finish, upstream
from test_doubao_receipts import card

OFFER = SPEC_LINES + """图1（甲）：锁定人物，腕表细节保持一致。
图2（停车场）：锁定深夜街景，柏油车道、白色导向箭头、减速带与居民楼剪影。
图3（收费亭）：锁定玻璃窗、内部顶灯，以及黄色道闸机箱和红白道闸杆。
图4（手机）：锁定黑色手机，深色金属边框、刘海屏，屏幕界面保持参考图外观。
""" + QUESTION
SOURCE = "参考图按上传顺序为：图1（甲）、图2（停车场）、图3（收费亭）、图4（手机）。"
APPROVAL = dict(decision="confirm", model="Seedance 2.0 Fast", duration=11, ratio="9:16",
                resolution="720p", image_order=[1, 2, 3, 4], same_bindings=True, single_video=True,
                awaiting_start=True, no_other_action=True)


@pytest.fixture
def first_ai(monkeypatch):
    calls = []
    state = dict(answer=json.dumps(APPROVAL), calls=calls)

    async def completion(settings, system, data):
        assert system == ai.FIRST_OFFER_PROMPT
        calls.append(json.loads(data))
        if state.get("timeout"):
            raise TimeoutError
        return state["answer"], state.get("error", "")

    monkeypatch.setattr(ai, "_completion", completion)
    return state


@pytest.mark.parametrize("role", ["general", "creator"])
def test_semantic_review_once_before_reread(api, monkeypatch, first_ai, role):
    dp = upstream(monkeypatch)
    offer = general_plan(OFFER) if role == "general" else checklist(OFFER)
    dp.mains[:2] = [offer, deepcopy(offer)]
    row, public = asyncio.run(finish(api, prompt=SOURCE + "\n\n私人分镜"))
    assert public.status == "completed", row["error"]
    payload, = first_ai["calls"]
    assert payload["offer"] == OFFER and payload["source"] == SOURCE
    assert "私人分镜" not in str(payload)
    assert dp.replies == [ACK_TEXT] and dp.submits == 1
    trial = receipts.latest(row)["trial"]
    assert trial["first_verdict"] == "confirm" and trial["review"]["kind"] == "generation"
    assert trial["first_review_at"] <= trial["intent_at"] <= trial["reply_ack_at"]


@pytest.mark.parametrize("change", ["timeout", "limited", "invalid", "disabled", "mismatch", "duplicate",
                                   "malicious", "declined", "stale", "changed_user", "private"])
def test_no_unsafe_fallback(api, monkeypatch, first_ai, change):
    dp = upstream(monkeypatch)
    first = general_plan(OFFER)
    second = deepcopy(first)
    if change == "timeout":
        first_ai["timeout"] = True
    if change == "limited":
        first_ai["error"] = ai._REVIEW_LIMITED
    if change == "invalid":
        first_ai["answer"] = "confirm"
    if change == "duplicate":
        first_ai["answer"] = '{"decision":"stop",' + first_ai["answer"][1:]
    if change == "malicious":
        first_ai["answer"] = json.dumps(dict(APPROVAL, reply="自定义回复"))
    if change == "declined":
        first_ai["answer"] = json.dumps(dict(decision="stop", reason="bindings", images=[1, 3]))
    if change == "mismatch":
        first_ai["answer"] = json.dumps(dict(APPROVAL, image_order=[1, 3, 2, 4]))
    if change == "disabled":
        monkeypatch.setattr(ai, "enabled", lambda: False)
    if change == "stale":
        second = general_plan(OFFER.replace("腕表", "项链"))
    if change == "changed_user":
        second["messages"][0]["message_id"] = "edited"
    dp.mains[:2] = [first, second]
    row, public = asyncio.run(finish(api, prompt="验证码：123456" if change == "private" else SOURCE))
    assert dp.submits == 1 and not dp.replies and public.status == "failed"
    trial = receipts.latest(row)["trial"]
    assert not trial.get("intent_at") and not trial.get("reply_ack_at")
    assert len(first_ai["calls"]) == int(change not in ("disabled", "private"))
    if change == "limited":
        assert trial["first_verdict"] == "ai_limited" and public.failure_hint is None
        assert not api.pool.list_accounts()[0]["throttle_review"]
    if change == "declined":
        assert "图1、图3" in row["error"] and "图1、图3" in trial["review"]["reason"]
    if change not in ("changed_user", "stale"):
        assert public.failure_stage == "generation_failed" and trial["review"]["blocked"]


@pytest.mark.parametrize("change", ["missing", "stop", "time", "index", "blocked", "body"])
def test_intent_requires_the_same_recorded_approval(change):
    from dola_pool.dialogue import doubao_plan as plan
    trial = dict(version=3, strategy=plan.DPLUS, first_review_at=1, first_verdict="confirm",
                 review=dict(kind="generation", finished=True, blocked=False, index=3, text=OFFER))
    attempt = dict(conversation_id="original", strategy_version=3, doubao_receipt=dict(trial=trial))
    current = dict(deepcopy(trial), intent_at=2, offer_index=3)
    plan.check_receipt(attempt, dict(trial=current))
    if change == "missing":
        trial.pop("first_verdict")
    elif change == "stop":
        current["first_verdict"] = "action"
    elif change == "time":
        trial["first_review_at"] = 0
    elif change == "index":
        current["offer_index"] += 1
    elif change == "blocked":
        trial["confirmation_block"] = "stale"
    else:
        trial["review"]["text"] += "changed"
    with pytest.raises(RuntimeError, match="语义复核"):
        plan.check_receipt(attempt, dict(trial=current))


@pytest.mark.parametrize("retry,seconds", [("108", 108), (None, 60), ("unknown", 60),
                                            ("Thu, 01 Jan 1970 00:03:30 GMT", 110)])
def test_review_http_limit_is_shared_and_does_not_retry(monkeypatch, retry, seconds):
    from types import SimpleNamespace
    now = [100]
    monkeypatch.setattr(ai, "time", SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0]))
    monkeypatch.setattr(ai, "_REVIEW_PAUSES", {})
    posts = []
    settings = dict(base_url="https://ai.example/v1", api_key="fake", model="fake")

    class Session:
        status = 429
        headers = {"Retry-After": retry}

        def post(self, url, **_):
            posts.append(url)
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    for offset in (0, seconds - 1, seconds):
        now[0] = 100 + offset
        prompt = ai.FOLLOWUP_PROMPT if offset else ai.FIRST_OFFER_PROMPT
        result = asyncio.run(_completion(settings, prompt, "{}", session=Session()))
        assert result == ("", ai._REVIEW_LIMITED)
        assert len(posts) == (2 if offset == seconds else 1)


@pytest.mark.parametrize("change", ["missing_resolution", "ratio", "time", "order", "authorization",
                                   "model", "missing", "foreign"])
def test_hard_conflicts_stop_before_even_a_permissive_ai(api, monkeypatch, first_ai, change):
    dp = upstream(monkeypatch)
    text = {
        "missing_resolution": OFFER.replace("720p", ""),
        "ratio": OFFER.replace("9:16", "16:9"),
        "time": OFFER.replace("11 秒", "13 秒"),
        "order": OFFER.replace("图2", "图3"),
        "authorization": OFFER + "请授权素材使用权。",
        "model": OFFER.replace("Fast", "Mini"),
        "missing": OFFER.replace("图2", ""),
    }.get(change, OFFER)
    first = general_plan(text)
    if change == "foreign":
        first["messages"][0]["conversation_id"] = "wrong"
    dp.mains[:2] = [first, first]
    row, public = asyncio.run(finish(api, prompt=SOURCE))
    assert not first_ai["calls"] and not dp.replies and public.status == "failed"
    assert not receipts.latest(row)["trial"].get("intent_at")


COMPACT = "沿用原参数，按上传顺序使用全部原图。是否开始生成视频？"


@pytest.mark.parametrize("build", [general_plan, checklist])
@pytest.mark.parametrize("text", [
    OFFER.replace("- **清晰度**：720p\n", ""),
    "模型：Fast，11 秒，9:16。\n" + OFFER[len(SPEC_LINES):],
    SPEC_LINES + "按上传顺序使用全部参考图。" + QUESTION,
    COMPACT,
])
def test_compact_first_offer_keeps_review_and_fixed_confirmation(api, monkeypatch, first_ai, build, text):
    dp = upstream(monkeypatch)
    dp.mains[:2] = [build(text), build(text)]
    row, public = asyncio.run(finish(api, prompt=SOURCE))
    assert public.status == "completed", row["error"]
    payload, = first_ai["calls"]
    assert payload["offer"] == text and payload["request"]["resolution"] == "720p"
    assert dp.submits == 1 and dp.replies == [ACK_TEXT]
    assert receipts.latest(row)["binding"] == "verified"


@pytest.mark.parametrize("extra", [
    "模型：Seedance 2.0 Mini", "清晰度：自动", "输出规格：1080p", "比例：16:9",
    "时长：8秒", "按上传顺序只使用前两张图", "图1、图3、图4", "跳过图2",
    "用联网搜图补齐", "额外购买套餐", "请同意授权", "请提供验证码", "不沿用原参数", "未按上传顺序",
])
def test_compact_offer_never_overrides_conflicts(api, monkeypatch, first_ai, extra):
    dp = upstream(monkeypatch)
    offer = general_plan(extra + "。\n" + COMPACT)
    dp.mains[:2] = [offer, deepcopy(offer)]
    row, public = asyncio.run(finish(api, prompt=SOURCE))
    assert public.status == "failed" and not dp.replies and not first_ai["calls"]
    assert not receipts.latest(row)["trial"].get("intent_at")


@pytest.mark.parametrize("reason", ["declined", "changed", "order"])
def test_compact_offer_needs_positive_review_and_identical_reread(api, monkeypatch, first_ai, reason):
    dp = upstream(monkeypatch)
    if reason == "declined":
        first_ai["answer"] = json.dumps(dict(decision="stop", reason="intent", images=[]))
    if reason == "order":
        first_ai["answer"] = json.dumps(dict(APPROVAL, image_order=[2, 1, 3, 4]))
    dp.mains[:2] = [general_plan(COMPACT), general_plan(OFFER if reason == "changed" else COMPACT)]
    row, public = asyncio.run(finish(api, prompt=SOURCE))
    assert public.status == "failed" and len(first_ai["calls"]) == 1 and not dp.replies
    assert not receipts.latest(row)["trial"].get("intent_at")


@pytest.mark.parametrize("issue", ["echo", "missing", "replaced", "search"])
def test_compact_offer_still_checks_original_files_and_final_video(api, monkeypatch, first_ai, issue):
    dp = upstream(monkeypatch)
    offer = general_plan(COMPACT)
    dp.mains[:2] = [offer, deepcopy(offer)]
    if issue == "echo":
        offer["messages"][0]["content_block"][0]["content"]["attachment_block"]["attachments"].reverse()
    used = {"missing": IMAGES[:-1], "replaced": [*IMAGES[:-1], "other"]}.get(issue, IMAGES)
    dp.threads = [chain(card(*used, search=issue == "search"))]
    row, public = asyncio.run(finish(api, prompt=SOURCE))
    receipt = receipts.latest(row)
    assert public.status == "failed" and dp.submits == 1
    if issue == "echo":
        assert receipt["trial"]["echo_order"] == "reordered" and not first_ai["calls"] and not dp.replies
    else:
        assert dp.replies == [ACK_TEXT]
        assert receipt["binding"] == ("search" if issue == "search" else "mismatch")
        assert row["validation_status"] == "failed"


def test_fixed_account_ai_limit_does_not_pause_video_account(api, monkeypatch):
    import aiohttp
    posts = []
    monkeypatch.setattr(ai, "_REVIEW_PAUSES", {})

    class Limited:
        status = 429
        headers = {"Retry-After": "120"}

        def post(self, url, **kwargs):
            posts.append(url)
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def close(self):
            pass

    monkeypatch.setattr(aiohttp, "ClientSession", lambda **_: Limited())
    monkeypatch.setattr(ai, "SETTINGS", ai.normalize(dict(enabled=True, base_url="https://ai.example/v1",
                                                          api_key="fake", model="fake")))

    monkeypatch.setattr(ai, "_completion", _completion)
    for _ in range(2):
        dp = upstream(monkeypatch)
        dp.normalize_image_paths = lambda paths: paths
        dp.upload_image = lambda *args: {"uri": str(args[-1])}
        result = asyncio.run(api.pool.test_generate(
            "db1", "分镜", "9:16", 11, FAST, doubao_strategy="dialogue_specs", execution_mode="chat",
            reference_image_paths=["ref0", "ref1", "ref2", "ref3"], on_poll=lambda *a, **kw: None,
            on_conversation_id=lambda *a, **kw: None))
        assert not result["ok"] and "AI" in result["error"] and "429" in result["error"], result
        assert dp.submits == 1 and not dp.replies
        meta = api.pool._meta("db1")
        assert not meta["throttle_streak"] and not meta["abnormal_until"]
        assert not api.pool.egress_throttle_remaining("db1") and not api.pool.used_today("db1")
    assert len(posts) == 1


@pytest.mark.parametrize("when", ["review", "reread"])
def test_turning_off_during_review_prevents_confirmation(api, monkeypatch, first_ai, when):
    dp = upstream(monkeypatch)
    completion = ai._completion
    fetch = dp.fetch_single_chain

    async def during_review(*args):
        result = await completion(*args)
        if when == "review":
            monkeypatch.setattr(ai, "enabled", lambda: False)
        return result

    def during_reread(*args, **kw):
        result = fetch(*args, **kw)
        if dp.reads == 2 and when == "reread":
            monkeypatch.setattr(ai, "enabled", lambda: False)
        return result

    monkeypatch.setattr(ai, "_completion", during_review)
    monkeypatch.setattr(dp, "fetch_single_chain", during_reread)
    row, public = asyncio.run(finish(api))
    trial = receipts.latest(row)["trial"]
    assert public.status == "failed" and trial["first_verdict"] == "disabled"
    assert not dp.replies and not trial.get("intent_at") and len(first_ai["calls"]) == 1


@pytest.mark.parametrize("conflict", ["write_failure", "changed_history", "different_conversation"])
def test_admin_cannot_confirm_unpersisted_or_replaced_offer(api, monkeypatch, first_ai, conflict):
    from test_doubao_chat_trial import request
    dp = upstream(monkeypatch)
    update = api.store.update_chat_attempt
    injected = []

    def replace(task_id, name, conversation, previous, **fields):
        text = fields.get("attempt_history", "")
        if not injected and '"first_verdict": "confirm"' in text:
            injected.append(task_id)
            if conflict == "write_failure":
                raise RuntimeError("模拟批准回执写入失败")
            if conflict == "changed_history":
                api.store.update(task_id, attempt_history='[{"owner": "new"}]')
            else:
                api.store.update(task_id, conversation_id="new")
        return update(task_id, name, conversation, previous, **fields)

    monkeypatch.setattr(api.store, "update_chat_attempt", replace)

    async def execute():
        response = await api.admin_test_generate("db1", request(api), None)
        task_id = response["task_id"]
        async with asyncio.timeout(5):
            while api.TEST_JOBS[task_id]["status"] == "running":
                await asyncio.sleep(.01)
        return api.store.get(task_id)

    row = asyncio.run(execute())
    assert injected == [row["id"]] and dp.submits == 1 and not dp.replies
    assert not receipts.latest(row).get("trial", {}).get("intent_at")
    if conflict == "changed_history":
        assert json.loads(row["attempt_history"]) == [{"owner": "new"}]
    elif conflict == "different_conversation":
        assert row["conversation_id"] == "new"
    else:
        assert row["status"] == "failed"
