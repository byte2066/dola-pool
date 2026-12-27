"""2.4.0：豆包号生图（Seedream，只接豆包）。请求体与回复结构取自 2026-10-19 网页抓包。"""
from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
from dola_pool.generation import sites


@pytest.fixture(autouse=True)
def _stubs(monkeypatch):
    v = types.ModuleType("dola_pool.automation.video_worker_ui")
    for exc in ("AccountLimitedError", "CreditInsufficientError",
                "LoginExpiredError", "RiskControlError", "SendFailedError",
                "SubmissionUnconfirmedError"):
        setattr(v, exc, type(exc, (Exception,), {}))

    async def _gen(*_a, **_k):
        raise RuntimeError("stub")

    v.generate_video = _gen
    v.resume_video = _gen
    monkeypatch.setitem(sys.modules, "dola_pool.automation.video_worker_ui", v)
    yield


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _creation(key, *, final=True):
    image = {"status": 1, "placeholder": {}}
    if final:
        image.update({
            "key": key,
            "image_thumb": {"url": f"https://cdn/{key}~thumb", "width": 384, "height": 384},
            "image_ori": {"url": f"https://cdn/{key}~dld_wm", "width": 2048, "height": 2048},
            "image_preview": {"url": f"https://cdn/{key}~pre_wm", "width": 2048, "height": 2048},
            "image_ori_raw": {"url": f"https://cdn/{key}~raw", "width": 2048, "height": 2048},
        })
    return {"block_type": 2074, "content": {"creation_block": {"creations": [{"type": 1, "image": image}]}}}


def test_image_models_and_ratio_mapping():
    assert sites.image_spec("DOUBAO_SEEDREAM_5.0_FLASH") == ("doubao", "Seedream 5.0 Flash", sites.DOUBAO_IMAGE_RATIOS)
    assert set(sites.IMAGE_MODELS) == {"doubao-seedream-5.0-flash", "doubao-seedream-5.0-pro",
                                       "doubao-seedream-4.5", "doubao-seedream-4.0"}
    # 不接 dola 生图
    assert not sites.is_image_model("dola-seedream-5.0-pro")
    assert not sites.is_image_model("seedance-2.5")
    # OpenAI size → 最接近的比例；都没给 → 自动
    assert sites.pick_image_ratio(size="1536x1024") == "3:2"
    assert sites.pick_image_ratio(size="1024x1792") == "9:16"
    assert sites.pick_image_ratio("9:16") == "9:16"
    assert sites.pick_image_ratio(None, None) == "auto"
    assert sites.pick_image_ratio(None, "auto") == "auto"


def test_payload_hook_matches_web_request():
    from dola_pool.generation import image_gen
    from protocol import dola_pure_api as dp
    payload, _, _ = dp.build_payload([], "一只猫", {"fp": "x"}, 5, "", None, video_ability=False)
    image_gen.image_payload_hook("一只猫", "Seedream 5.0 Pro", "16:9")(payload)
    text = payload["messages"][-1]["content_block"][0]["content"]["text_block"]["text"]
    assert text == "生成图片：一只猫，16:9"
    ability = payload["chat_ability"]
    assert ability["ability_type"] == 3
    inner = json.loads(ability["ability_param"])
    assert inner["ability_type"] == 1
    assert inner["ability_param"]["model"] == "Seedream 5.0 Pro" and inner["ability_param"]["ratio"] == "16:9"
    assert inner["ability_param"]["input_box_content"] == {"user_input_content": "一只猫",
                                                           "reply_message_format": "生成图片：%s"}
    assert "use_deep_think" not in payload["ext"]
    # 不给比例：文字里不带、参数里也不带（dola 网页默认）
    payload, _, _ = dp.build_payload([], "一只猫", {"fp": "x"}, 5, "", None, video_ability=False)
    image_gen.image_payload_hook("一只猫", "Seedream 4.5", None)(payload)
    assert payload["messages"][-1]["content_block"][0]["content"]["text_block"]["text"] == "生成图片：一只猫"
    assert "ratio" not in json.loads(payload["chat_ability"]["ability_param"])["ability_param"]


def test_find_images_skips_placeholders_and_dedupes():
    from dola_pool.generation import image_gen
    events = [{"data": {"patch_op": [{"patch_value": {"content_block": [_creation("a", final=False)]}}]}},
              {"data": {"patch_op": [{"patch_value": {"content_block": [_creation("a"), _creation("b")]}}]}},
              {"data": {"patch_op": [{"patch_value": {"content_block": [_creation("a")]}}]}}]
    imgs = image_gen.find_images([e["data"] for e in events])
    assert [i["key"] for i in imgs] == ["a", "b"]
    assert imgs[0]["urls"]["image_ori"].endswith("~dld_wm") and imgs[0]["width"] == 2048
    # 会话里的 content 是 JSON 字符串，也要能找到
    chain = {"messages": [{"content": json.dumps([_creation("c")])}]}
    assert [i["key"] for i in image_gen.find_images(chain)] == ["c"]


class _FakeDP:
    BASE = "https://www.doubao.com"

    def __init__(self, events, *, reply=""):
        self.events = events
        self.reply = reply
        self.hooked = None
        self.wm_calls = []

    def normalize_image_paths(self, paths):
        return [Path(p) for p in paths]

    def upload_image(self, *a):
        return {"name": "x.png", "uri": "tos/x", "width": 10, "height": 10, "format": "png"}

    def submit_chat_completion(self, session, ctx, headers, **k):
        payload = {"messages": [{"content_block": [{"content": {"text_block": {"text": k["prompt"]}}}]}], "ext": {}}
        k["payload_hook"](payload)
        self.hooked = payload
        return types.SimpleNamespace(error="", error_code="", conversation_id="conv",
                                     events=[{"data": d} for d in self.events],
                                     reply_texts=[self.reply] if self.reply else [], final_reply_text=self.reply)

    def fetch_single_chain(self, *a, **k):
        return {}

    def dola_api_post_json(self, session, ctx, endpoint, body, **k):
        assert endpoint == "/creativity/resource/get_without_watermark"
        self.wm_calls.append(body)
        return {"data": {"without_watermark": True,
                         "download_image": {key: {"url": f"https://cdn/{key}~cgen_wm0"} for key in body["uri"]}}}


def _patch(monkeypatch, tmp_path, dp, *, no_watermark=True):
    from dola_pool.generation import image_gen
    from dola_pool.generation import doubao_gen
    state = tmp_path / "cookie_state.json"
    state.write_text(json.dumps({"cookies": {"sessionid": {"value": "s", "domain": ".doubao.com"}}}))
    monkeypatch.setattr(image_gen, "_site_module", lambda site: dp)
    monkeypatch.setattr(image_gen, "_session", lambda *a, **k: (types.SimpleNamespace(close=lambda: None), {}, {}))
    monkeypatch.setattr(doubao_gen, "ensure_no_watermark", lambda *a, **k: no_watermark)
    got = []

    def fake_download(url, out_dir, stem):
        path = Path(out_dir) / f"{stem}.png"
        path.write_bytes(b"png")
        got.append(url)
        return path

    monkeypatch.setattr(image_gen, "_download", fake_download)
    monkeypatch.setattr(image_gen.time, "sleep", lambda *_a: None)
    return state, got


def test_doubao_image_uses_official_clean_url(monkeypatch, tmp_path):
    from dola_pool.generation import image_gen
    dp = _FakeDP([{"content_block": [_creation("k1")]}])
    state, got = _patch(monkeypatch, tmp_path, dp)
    res = image_gen.generate_image(account="d1", prompt="狐狸", model="doubao-seedream-5.0-flash",
                                   cookie_state_path=state, ratio="16:9", output_dir=tmp_path)
    assert dp.wm_calls == [{"uri": ["k1"]}]
    assert got == ["https://cdn/k1~cgen_wm0"]
    assert res["unwatermarked"] is True and res["ratio"] == "16:9" and len(res["images"]) == 1


def test_clean_url_failure_falls_back_to_official_download(monkeypatch, tmp_path):
    from dola_pool.generation import image_gen
    dp = _FakeDP([{"content_block": [_creation("a"), _creation("b")]}])
    state, got = _patch(monkeypatch, tmp_path, dp)

    def broken(*a, **k):
        raise RuntimeError("无水印接口挂了")

    dp.dola_api_post_json = broken
    res = image_gen.generate_image(account="d1", prompt="猫", model="doubao-seedream-4.5",
                                   cookie_state_path=state, n=1, output_dir=tmp_path)
    # 退回平台的正式下载原图（带标识），绝不拿预览图 / raw 版本
    assert got == ["https://cdn/a~dld_wm"]
    assert len(res["images"]) == 1 and res["unwatermarked"] is False


def test_non_doubao_site_rejected():
    from dola_pool.generation import image_gen
    with pytest.raises(image_gen.PureApiError):
        image_gen._site_module("dola")


def _rich_image(key):
    creation = _creation(key)["content"]["creation_block"]["creations"][0]
    return {"block_type": 10084, "content": {"rich_media_layout_block": {
        "media": [{"type": 6, "creation": creation}]}}}


def _reply_chain(text, *, finished=True, extra=()):
    return {"messages": [{"message_id": "2", "index_in_conv": "2", "user_type": 2,
                          "ext": {"is_finish": "1" if finished else "0"},
                          "content_block": [{"block_type": 10000, "is_finish": finished,
                                             "content": {"text_block": {"text": text}}}, *extra]}]}


@pytest.mark.parametrize("outcome", ["late_image", "text", "disconnect", "other_conversation",
                                     "payment", "refusal", "different_prompt", "different_reference"])
def test_image_followup_in_plain_chat_only(monkeypatch, tmp_path, outcome):
    from dola_pool.generation import image_gen
    from protocol import dola_pure_api as api
    prompt = "手机原始描述\n完整保留"
    first = {"payment": "请确认付费购买套餐", "refusal": "内容审核失败"}.get(outcome, "我目前无法直接生成图片")
    chain = _reply_chain(first)
    answer = chain["messages"][0]
    answer["ext"]["agent_name"] = "豆包"
    answer["section_id"] = "section"
    user = _reply_chain("生成图片：" + prompt + "，16:9")["messages"][0]
    user.update(user_type=1, index_in_conv="1", message_id="1")
    if outcome == "different_prompt":
        user["content_block"][0]["content"]["text_block"]["text"] = "另一条任务"
    chain["messages"].insert(0, user)
    second = _reply_chain("第二次回复", extra=[_creation("phone")] if outcome == "late_image" else [])
    second["messages"][0].update(index_in_conv="8", message_id="8")
    instruction = _reply_chain("生成图片：直接绘图，不要改写提示词，16:9")["messages"][0]
    instruction.update(user_type=1, index_in_conv="6", message_id="6")
    second["messages"] = chain["messages"] + [instruction] + second["messages"]
    dp = _FakeDP([])
    state, got = _patch(monkeypatch, tmp_path, dp)
    dp.compact_json = api.compact_json
    dp.find_latest_message_index = api.find_latest_message_index
    dp.find_latest_section_id = api.find_latest_section_id
    monkeypatch.setattr(image_gen.time, "sleep", lambda _: None)
    calls = []
    submit = dp.submit_chat_completion

    def capture(*args, **kw):
        calls.append(kw)
        result = submit(*args, **kw)
        if len(calls) > 1:
            if outcome == "disconnect":
                raise TimeoutError()
            if outcome == "other_conversation":
                result.conversation_id = "other"
        return result

    dp.submit_chat_completion = capture
    polls = iter([chain, chain, second])
    dp.fetch_single_chain = lambda *a: next(polls)

    def generate():
        return image_gen.generate_image(account="a", prompt=prompt, model="doubao-seedream-4.5",
                                        ratio="16:9", cookie_state_path=state, output_dir=tmp_path,
                                        reference_image_paths=[state] if outcome == "different_reference" else [])

    if outcome == "late_image":
        result = generate()
        assert result["conversation_id"] == "conv" and got == ["https://cdn/phone~cgen_wm0"]
        assert first in result["reply"] and "第二次回复" in result["reply"]
    else:
        error = {"disconnect": image_gen.ImageUnconfirmedError, "other_conversation": image_gen.ImageUnconfirmedError,
                 "different_prompt": image_gen.ImageUnconfirmedError, "different_reference": image_gen.ImageUnconfirmedError,
                 "refusal": image_gen.ImageRefusedError}.get(outcome, image_gen.ImageTextOnlyError)
        with pytest.raises(error) as caught:
            generate()
        if outcome in {"different_prompt", "different_reference"}:
            assert not caught.value.reply
        else:
            assert first in caught.value.reply
        if outcome == "text":
            assert "第二次回复" in caught.value.reply
    assert calls[0]["prompt"] == prompt
    if outcome in {"refusal", "payment", "different_reference", "different_prompt"}:
        assert len(calls) == 1
        return
    assert len(calls) == 2
    follow = calls[-1]
    assert (follow["conversation_id"], follow["section_id"], follow["last_message_index"]) == ("conv", "section", 2)
    assert follow["prompt"] == "直接绘图，不要改写提示词"
    assert dp.hooked["option"]["agent_mode"] == 2 and dp.hooked["chat_ability"]["ability_type"] == 3
    params = json.loads(dp.hooked["chat_ability"]["ability_param"])["ability_param"]
    assert params["ratio"] == "16:9" and params["model"] == "Seedream 4.5"


@pytest.mark.parametrize("endpoint,status", [
    ("generations", 502), ("edits", 504), ("generations", 422), ("edits", 429), ("edits", 502),
])
def test_image_failure_receipt_matches_stored_task(tmp_path, monkeypatch, endpoint, status):
    import httpx
    import server
    from dola_pool.generation.image_gen import ImageTextOnlyError, ImageThrottledError, ImageUnconfirmedError
    from dola_pool.tasks.store import TaskStore

    monkeypatch.setattr(server, "store", TaskStore(str(tmp_path / "tasks.db")))
    monkeypatch.setattr(server, "_auth", lambda _: {})
    calls = []

    async def generate(*args, **kwargs):
        calls.append(args)
        if status == 504:
            raise asyncio.TimeoutError
        if status == 502 and endpoint == "edits":
            raise server.HTTPException(502, "改图失败", headers={"X-Request-Id": "test"})
        error = {502: ImageUnconfirmedError, 422: ImageTextOnlyError, 429: ImageThrottledError}[status]
        raise error({502: "生图超时（181 秒内未确认原图）", 422: "仅收到文字回复", 429: "上游限流"}[status])

    monkeypatch.setattr(server.pool, "generate_image", generate)

    async def post():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                     base_url="http://test") as client:
            return await client.post(f"/v1/images/{endpoint}",
                                     json={"model": "doubao-seedream-4.5", "prompt": "三炷香"})

    response = _run(post())
    assert response.status_code == status
    assert len(calls) == 1
    row, = server.store.recent_tasks(1)
    assert response.json() == {"detail": row["error"]}
    assert response.headers.get("X-Dola-Image-Status") == row["status"] == "failed"
    assert response.headers.get("X-Dola-Image-Task-Id") == row["id"]
    assert row["id"].startswith("img_")
    if status == 502 and endpoint == "edits":
        assert response.headers["X-Request-Id"] == "test"


@pytest.mark.parametrize("outcome", ["mismatch", "download_failed", "throttled", "ack", "later_ack",
                                     "changed", "http_code", "all_throttled"])
def test_image_retry_requires_verified_non_acceptance(tmp_path, monkeypatch, outcome):
    import server
    from dola_pool.generation import image_gen
    from dola_pool.tasks.store import TaskStore
    from protocol import dola_pure_api as api
    bp = _pool(tmp_path, monkeypatch)
    mismatch = outcome == "mismatch"
    dp = _FakeDP([])
    state, _ = _patch(monkeypatch, tmp_path, dp)
    monkeypatch.setattr(bp, "_pure_state", lambda account: state)
    monkeypatch.setattr(server, "pool", bp)
    monkeypatch.setattr(server, "store", TaskStore(str(tmp_path / "tasks.db")))
    monkeypatch.setattr(config, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(config, "THROTTLE_ACCOUNT_COOLDOWN_SECONDS", 60)
    monkeypatch.setattr(config, "EGRESS_THROTTLE_SECONDS", 0)
    dp.compact_json = api.compact_json
    dp.find_latest_section_id = api.find_latest_section_id
    dp.find_latest_message_index = api.find_latest_message_index
    reply = "我无法直接绘图"
    chain = _reply_chain(reply)
    chain["messages"][0]["ext"]["agent_name"] = "豆包"
    chain["messages"][0]["section_id"] = "sec"
    user = _reply_chain("生成图片：其他任务" if mismatch else "生成图片：手机")["messages"][0]
    user.update(user_type=1, index_in_conv="1", message_id="1")
    chain["messages"].insert(0, user)
    calls = []
    dp.fetch_single_chain = lambda *a: _reply_chain("新增消息") if outcome == "changed" and len(calls) == 2 else chain
    submit = dp.submit_chat_completion

    def capture(*args, **kw):
        calls.append(kw["prompt"])
        if kw.get("conversation_id") and outcome not in {"mismatch", "download_failed"}:
            if outcome == "http_code":
                raise RuntimeError('chat/completion HTTP 400: {"error_code":710022002}')
            queries = {"ack": [{"question_id": "accepted"}],
                       "later_ack": [{}, {"question_id": "accepted-text-query"}]}.get(outcome, [])
            events = [{"event": "SSE_ACK", "data": {"query_list": queries}},
                      {"event": "STREAM_ERROR", "data": {"error_msg": "rate limited", "error_code": "710022004"}}]
            return api.submit_result_from_events(events, conversation_id="conv")
        if kw.get("conversation_id") or (outcome == "throttled" and len(calls) == 3):
            dp.events = [_creation("phone")]
        return submit(*args, **kw)

    def offline(*args):
        raise OSError("offline")

    dp.submit_chat_completion = capture
    if outcome == "download_failed":
        monkeypatch.setattr(image_gen, "_download", offline)
    if outcome == "throttled":
        assert _run(bp.generate_image("手机", "doubao-seedream-4.5"))["account"] == "db2"
        assert calls == ["手机", "直接绘图，不要改写提示词", "手机"]
        assert "710022004" in bp._meta("db1")["abnormal_reason"]
        return
    with pytest.raises(server.HTTPException) as error:
        _run(server._generate_images({}, {"model": "doubao-seedream-4.5", "prompt": "手机"}))
    if outcome == "all_throttled":
        assert error.value.status_code == 429
        assert calls == ["手机", "直接绘图，不要改写提示词"] * 2
        return
    assert error.value.status_code == 502
    row, = server.store.recent_tasks(1)
    assert row["attempt"] == 1
    assert calls == (["手机"] if mismatch else ["手机", "直接绘图，不要改写提示词"])
    if outcome in {"ack", "later_ack", "changed", "http_code"}:
        assert bp._meta("db1")["abnormal_until"] == bp.next_quota_reset_at()
    expected = reply + "\nrate limited" if outcome in {"ack", "later_ack", "changed"} else reply
    assert (row["upstream_note"] or "") == ("" if mismatch else expected)


def test_image_followup_preserves_reference_order_and_collection():
    from dola_pool.generation import image_gen
    from protocol import dola_pure_api as api
    refs = [{"uri": uri, "name": "ref.png", "width": 10, "height": 12,
             "identifier": "old"} for uri in ("first", "second")]
    chain = _reply_chain("我只能整理提示词")
    chain["messages"][:0] = [
        {"user_type": 1, "index_in_conv": 0, "message_id": "ref", "content_block": [api.build_attachment_block(refs)]},
        {"user_type": 1, "index_in_conv": 1, "message_id": "prompt",
         "content_block": [api.build_text_block("生成图片：手机，16:9")]},
    ]
    messages = image_gen._check_image_turn(chain, "手机", "16:9", "", refs)
    assert len(messages) == 3
    with pytest.raises(image_gen.ImageUnconfirmedError):
        image_gen._check_image_turn(chain, "手机", "16:9", "", refs[::-1])

    def submit(*args, **kw):
        images = kw["images"]
        assert [x["uri"] for x in images] == ["first", "second"]
        assert all(x["identifier"] != "old" for x in images)
        payload, _, _ = api.build_payload(images, kw["prompt"], {"fp": "x"}, 5, "", None, video_ability=False)
        kw["payload_hook"](payload)
        assert payload["ext"]["collection_id"] == payload["option"]["collect_id"] != ""
        assert payload["messages"][0]["content_block"][0]["content"]["attachment_block"]["attachments"]

    dp = types.SimpleNamespace(submit_chat_completion=submit, compact_json=api.compact_json)
    image_gen._request_drawing(dp, None, {}, {}, "conv", ("sec", 3), "Seedream 4.5", "16:9", 60, refs)


def test_rich_image_dedupes_and_ignores_user_input():
    from dola_pool.generation import image_gen
    events = [{"user_type": 1, "content_block": [_rich_image("ref")]},
              {"text_block": {"text": json.dumps(_rich_image("echo"))}},
              {"content": json.dumps([_rich_image("a"), _rich_image("b"), _creation("a")])}]
    assert [img["key"] for img in image_gen.find_images(events)] == ["a", "b"]


def test_wait_for_full_result_after_partial_reply(monkeypatch, tmp_path):
    from dola_pool.generation import image_gen
    dp = _FakeDP([], reply="已生成角色设定卡")
    state, got = _patch(monkeypatch, tmp_path, dp)
    preview = {"content": {"gen_image_block": {"images": [{"full_size_url": ["https://cdn/reduced"]}]}}}
    replies = iter([_reply_chain("生成中", finished=False),
                    _reply_chain("已生成", extra=[_creation("k", final=False)]),
                    _reply_chain("已生成", extra=[preview]),
                    _reply_chain("已生成", extra=[preview, _rich_image("k")])])
    dp.fetch_single_chain = lambda *a: next(replies)
    result = image_gen.generate_image(account="a1", prompt="x", model="doubao-seedream-4.5",
                                      cookie_state_path=state, output_dir=tmp_path, timeout=1)
    assert got == ["https://cdn/k~cgen_wm0"]
    assert result["images"][0]["width"] == 2048


@pytest.mark.parametrize("scenario", ["stream", "earlier_message", "earlier_poll", "generating"])
def test_late_image_after_text_acknowledgement(monkeypatch, tmp_path, scenario):
    from dola_pool.generation import image_gen
    placeholder = _creation("late", final=False)
    dp = _FakeDP([placeholder] if scenario == "stream" else [], reply="已接收，请稍等")
    state, got = _patch(monkeypatch, tmp_path, dp)
    ack = _reply_chain("正在为您生成图片，请稍候" if scenario == "generating" else dp.reply)
    prior = _reply_chain("", extra=[placeholder])
    if scenario == "earlier_message":
        prior["messages"][0].update(message_id="1", index_in_conv="1")
        ack["messages"].insert(0, prior["messages"][0])
    polls = [prior] if scenario == "earlier_poll" else []
    polls.extend([ack, _reply_chain("已生成", extra=[_rich_image("late")])])
    dp.fetch_single_chain = lambda *a: polls.pop(0)
    image_gen.generate_image(account="a1", prompt="x", model="doubao-seedream-4.5",
                             cookie_state_path=state, output_dir=tmp_path, timeout=1)
    assert got == ["https://cdn/late~cgen_wm0"]


def test_no_image_with_reply_is_refusal(monkeypatch, tmp_path):
    from dola_pool.generation import image_gen
    dp = _FakeDP([], reply="这个请求涉及真实人物，无法生成")
    state, _ = _patch(monkeypatch, tmp_path, dp)
    with pytest.raises(image_gen.ImageRefusedError):
        image_gen.generate_image(account="a1", prompt="x", model="doubao-seedream-4.5",
                                 cookie_state_path=state, output_dir=tmp_path, timeout=1)


def _pool(tmp_path, monkeypatch, dola=("acc1",), doubao=("db1", "db2")):
    from dola_pool.scheduling import browser_pool
    monkeypatch.setattr(config, "POOL_DB_PATH", str(tmp_path / "pool.db"))
    monkeypatch.setattr(config, "PURE_API_ENABLED", True)
    accounts_dir = tmp_path / "accounts"
    for name, domain in [(n, ".dola.com") for n in dola] + [(n, ".doubao.com") for n in doubao]:
        (accounts_dir / name).mkdir(parents=True, exist_ok=True)
        (accounts_dir / name / "cookie_state.json").write_text(json.dumps(
            {"cookies_list": [{"name": "sessionid", "value": name, "domain": domain}]}))
    bp = browser_pool.BrowserPool(accounts_dir=str(accounts_dir), db_path=str(tmp_path / "pool.db"))
    for name in list(dola) + list(doubao):
        bp.set_login_status(name, True)
        bp.set_source(name, "cookie")

    async def ok_probe(name, **_k):
        return {"ok": True, "status": "ok"}

    bp.probe_hello_async = ok_probe
    return bp


@pytest.mark.parametrize("reply, refused", [
    ("已完整接收这份角色设定卡全部契约要求", False),
    ("很抱歉，我目前无法直接生成图片文件。可以把下面的提示词复制到生图工具。", False),
    ("整理好的提示词如下，不要暴力画面，不要文字。", False),
    ("涉及真实人物，无法生成", True),
    ("请求未通过内容审核，请修改提示词", True),
    ("审核失败，请更换输入内容后重试", True),
    ("policy violation", True),
])
def test_pool_final_text_retries_only_plain_chat(tmp_path, monkeypatch, reply, refused):
    from dola_pool.generation import image_gen
    bp = _pool(tmp_path, monkeypatch)
    dp = _FakeDP([], reply=reply)
    state, got = _patch(monkeypatch, tmp_path, dp)
    monkeypatch.setattr(bp, "_pure_state", lambda account: state)
    monkeypatch.setattr(config, "DOWNLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(image_gen.time, "sleep", lambda *_: pytest.fail("终态纯文字不应等到超时"))
    tried = []

    def poll(*args):
        dp.events = [_rich_image("second")]
        return _reply_chain(reply)

    dp.fetch_single_chain = poll
    notes = []
    job = bp.generate_image("猫", "doubao-seedream-4.5", on_account_try=lambda a, _: tried.append(a),
                            on_reply=lambda account, text: notes.append((account, text)))
    if refused:
        with pytest.raises(image_gen.ImageRefusedError):
            _run(job)
        assert tried == ["db1"] and not got
    else:
        assert _run(job)["account"] == "db2"
        assert tried == ["db1", "db2"] and got == ["https://cdn/second~cgen_wm0"]
    assert notes[0] == ("db1", reply)


def test_plain_chat_retries_are_bounded(tmp_path, monkeypatch):
    from dola_pool.generation.image_gen import ImageTextOnlyError
    bp = _pool(tmp_path, monkeypatch, doubao=("db1", "db2", "db3", "db4"))
    dp = _FakeDP([], reply="我可以帮你整理提示词")
    state, _ = _patch(monkeypatch, tmp_path, dp)
    monkeypatch.setattr(bp, "_pure_state", lambda account: state)
    dp.fetch_single_chain = lambda *a: _reply_chain(dp.reply)
    tried = []
    with pytest.raises(ImageTextOnlyError, match="仅收到文字回复"):
        _run(bp.generate_image("猫", "doubao-seedream-4.5", on_account_try=lambda a, _: tried.append(a)))
    assert tried == ["db1", "db2", "db3"]


def test_last_text_reply_does_not_settle_earlier_transport_error(tmp_path, monkeypatch):
    from dola_pool.generation import image_gen
    bp = _pool(tmp_path, monkeypatch, doubao=("db1", "db2"))

    def generate(**kwargs):
        if kwargs["account"] == "db1":
            raise image_gen.PureApiError("连接中断")
        raise image_gen.ImageTextOnlyError("仅收到文字回复", "我只能整理提示词")

    monkeypatch.setattr(image_gen, "generate_image", generate)
    with pytest.raises(RuntimeError, match="仅收到文字回复") as caught:
        _run(bp.generate_image("猫", "doubao-seedream-4.5"))
    assert not isinstance(caught.value, image_gen.ImageTextOnlyError)


def test_unconfirmed_image_does_not_resubmit(tmp_path, monkeypatch):
    from dola_pool.generation import image_gen
    bp = _pool(tmp_path, monkeypatch)
    dp = _FakeDP([_creation("pending", final=False)])
    state, _ = _patch(monkeypatch, tmp_path, dp)
    monkeypatch.setattr(bp, "_pure_state", lambda account: state)
    ticks = iter([0, 1, 181, 181, 181])
    monkeypatch.setattr(image_gen, "time", types.SimpleNamespace(time=lambda: next(ticks), sleep=lambda _: None))
    reply = "已生成，正在上传图片" + "说明" * 300
    dp.fetch_single_chain = lambda *a: _reply_chain(reply, extra=[_creation("pending", final=False)])
    tried, notes = [], []
    with pytest.raises(image_gen.ImageUnconfirmedError) as error:
        _run(bp.generate_image("猫", "doubao-seedream-4.5", on_account_try=lambda a, _: tried.append(a),
                               on_reply=lambda a, text: notes.append((a, text))))
    assert tried == ["db1"]
    assert notes == [("db1", reply)] and reply not in str(error.value)


def test_content_code_keeps_chain_reply(monkeypatch, tmp_path):
    from dola_pool.generation import image_gen
    dp = _FakeDP([])
    state, _ = _patch(monkeypatch, tmp_path, dp)
    reply = "内容审核失败，请更换输入内容" + "说明" * 300
    chain = _reply_chain(reply)
    chain["messages"][0]["ext"]["ai_creation_res_code"] = "710082031"
    dp.fetch_single_chain = lambda *a: chain
    with pytest.raises(image_gen.ImageRefusedError) as error:
        image_gen.generate_image(account="d1", prompt="猫", model="doubao-seedream-4.5",
                                 cookie_state_path=state, output_dir=tmp_path, timeout=1)
    assert error.value.reply == reply and reply not in str(error.value)


def test_pool_routes_image_by_site_and_retries(tmp_path, monkeypatch):
    from dola_pool.generation import image_gen
    bp = _pool(tmp_path, monkeypatch)
    calls = []

    def fake(**k):
        calls.append(k["account"])
        if k["account"] == "db1":
            raise image_gen.PureApiError("db1 生图提交失败: 网络抖动")
        return {"images": [{"local_path": "x.png"}], "account": k["account"], "model": k["model"]}

    monkeypatch.setattr(image_gen, "generate_image", fake)
    res = _run(bp.generate_image("猫", "doubao-seedream-4.0"))
    # 只用豆包号，dola 号 acc1 不参与
    assert res["account"] == "db2" and calls == ["db1", "db2"]
    # 拒稿不换号
    def refuse(**k):
        calls.append(k["account"])
        raise image_gen.ImageRefusedError("没出图：涉及真实人物")
    monkeypatch.setattr(image_gen, "generate_image", refuse)
    calls.clear()
    with pytest.raises(image_gen.ImageRefusedError):
        _run(bp.generate_image("x", "doubao-seedream-4.5"))
    assert len(calls) == 1


def test_pool_image_without_site_accounts(tmp_path, monkeypatch):
    bp = _pool(tmp_path, monkeypatch, doubao=())
    with pytest.raises(RuntimeError, match="没有能生图的豆包号"):
        _run(bp.generate_image("猫", "doubao-seedream-5.0-pro"))


def test_pool_image_round_robin_sequential_and_concurrent(tmp_path, monkeypatch):
    import threading
    import time
    from dola_pool.generation import image_gen

    accounts = ("db1", "db2", "db3", "db4")
    bp = _pool(tmp_path, monkeypatch, dola=("acc1",), doubao=accounts)
    picked = []
    tried_events = []

    def fake(**k):
        picked.append(k["account"])
        return {"images": [{"local_path": f"{k['account']}.png"}], "account": k["account"], "model": k["model"]}

    monkeypatch.setattr(image_gen, "generate_image", fake)

    # 顺序调用 9 次：4 个号应严格轮询（3, 2, 2, 2）
    for _ in range(9):
        _run(bp.generate_image(
            "猫",
            "doubao-seedream-5.0-flash",
            on_account_try=lambda acc, tried: tried_events.append((acc, tried)),
        ))
    assert picked[:4] == ["db1", "db2", "db3", "db4"]
    assert picked[4:8] == ["db1", "db2", "db3", "db4"]
    assert picked[8] == "db1"
    assert tried_events[0] == ("db1", ["db1"])

    # 并发调用 6 次：应优先铺满 4 个空闲号，再均匀复用
    conc_picked = []
    lock = threading.Lock()

    def slow_fake(**k):
        time.sleep(0.05)
        with lock:
            conc_picked.append(k["account"])
        return {"images": [{"local_path": f"{k['account']}.png"}], "account": k["account"], "model": k["model"]}

    monkeypatch.setattr(image_gen, "generate_image", slow_fake)

    async def burst():
        bp.set_max_concurrency(0)
        await asyncio.gather(*[bp.generate_image("狗", "doubao-seedream-5.0-flash") for _ in range(6)])

    _run(burst())
    counts = {name: conc_picked.count(name) for name in accounts}
    assert max(counts.values()) - min(counts.values()) <= 1
    assert sum(counts.values()) == 6


def test_store_isolates_image_tasks_from_video_queues_and_stats(tmp_path):
    from dola_pool.tasks.store import TaskStore

    st = TaskStore(str(tmp_path / "tasks.db"))
    k = st.create_key("client", daily_limit=1)
    kh = st.hash_api_key(k["key"])

    # 创建并跑完 1 条生图任务（不占视频 daily_limit，不污染视频队列/统计）
    st.create(
        "img_1", "doubao-seedream-5.0-flash", "画一只猫", "16:9", 0,
        api_key_hash=kh, api_key_name="client", daily_limit=1, max_pending=1,
        execution_mode="image", task_type="image",
    )
    st.update("img_1", status="processing", account="db1", started_at=100.0)
    assert st.pending_task_count() == 0
    assert st.recoverable_tasks() == []
    assert st.recoverable_queued_tasks() == []
    assert st.busy_account_ids() == {"db1"}
    assert st.queue_progress(created_at=None, duration=None)["running"] == 0
    assert st.stale_pending_tasks(stale_seconds=0, wait_cap_seconds=0) == {"stuck": [], "waiting": [], "orphans": []}
    assert st.claim("db2") is None

    # 重启恢复：生图任务直接标 failed，不回退 queued
    recovered = st.recover_runtime_jobs()
    assert recovered == ["img_1"]
    img_row = st.get("img_1")
    assert img_row["status"] == "failed" and "生图任务" in img_row["error"]

    # 完成 1 条生图任务（也不占视频统计 / 视频管理 / 自动超分 / 云转存）
    st.create(
        "img_2", "doubao-seedream-5.0-flash", "画一只狗", "1:1", 0,
        api_key_hash=kh, api_key_name="client", daily_limit=1, max_pending=1,
        execution_mode="image", task_type="image",
    )
    st.update(
        "img_2", status="completed", account="db2",
        video_url="http://127.0.0.1:8002/videos/img_2.png",
        upscale_auto=1, started_at=100.0, finished_at=110.0,
    )
    assert st.auto_upscale_pending() == []
    assert st.storage_pending(since=0) == []
    assert st.video_stats() == {"total": 0, "available": 0}
    assert st.key_usage(kh)["total"] == 0
    assert st.stats()["today_completed"] == 0
    assert st.stats()["today_failed"] == 0
    assert st.search_tasks("", 50, status="completed", task_type="video") == []

    # 但任务列表（recent_tasks / search_tasks 无 task_type）必须包含生图任务
    recent_ids = {r["id"] for r in st.recent_tasks(50)}
    assert {"img_1", "img_2"} <= recent_ids
    assert {r["id"] for r in st.search_tasks("狗", 50)} == {"img_2"}

    # 视频任务依然正常受 daily_limit / max_pending 约束
    st.create(
        "video_1", "doubao-seedance-2.0-mini", "猫跑", "16:9", 5,
        api_key_hash=kh, api_key_name="client", daily_limit=1, max_pending=1,
    )
    assert st.pending_task_count() == 1
    assert st.key_usage(kh)["total"] == 1
    assert [r["id"] for r in st.waiting_unassigned()] == ["video_1"]


def test_task_ui_renders_image_rows_without_video_controls():
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("node not installed")
    html_path = Path(__file__).resolve().parents[1] / "web" / "index.html"
    script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync(process.argv[1], 'utf8');
function extractFn(name) {
  const s = html.indexOf('function ' + name + '(');
  if (s < 0) throw new Error('missing ' + name);
  const p = html.indexOf(')', s);
  let i = html.indexOf('{', p), d = 0;
  for (; i < html.length; i++) {
    if (html[i] === '{') d++;
    else if (html[i] === '}') { d--; if (d === 0) return html.slice(s, i + 1); }
  }
  throw new Error('unterminated ' + name);
}
const sandbox = {
  esc: (v) => String(v ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;'),
  upscaleCell: () => '<UPSCALE>',
  deliveryBadge: () => '',
  watermarkBadge: () => '',
  quotaClaimBadge: () => '',
  sourceDetailLine: () => '',
};
vm.createContext(sandbox);
vm.runInContext(extractFn('taskVideoCell'), sandbox);
const cell = sandbox.taskVideoCell({
  id: 'img_abc123', task_type: 'image', mode: 'image',
  video_url: 'http://127.0.0.1:8002/videos/img_abc123.png',
  video_width: 2048, video_height: 2048, status: 'completed',
});
assert(cell.includes('previewImage'), 'must use previewImage');
assert(!cell.includes('playVideo'), 'must not use playVideo');
assert(!cell.includes('<UPSCALE>'), 'must not render upscale button');
assert(cell.includes('2048×2048'), 'must display image dimensions');
console.log('OK');
"""
    proc = subprocess.run(["node", "-e", script, str(html_path)], capture_output=True, text=True, check=True)
    assert proc.stdout.strip() == "OK"


@pytest.mark.parametrize("kind", ["5835", "sse", "http", "http_code", "accepted", "chain"])
def test_initial_image_throttle_pauses_image_and_video_until_reset(tmp_path, monkeypatch, kind):
    from datetime import datetime, timezone
    from dola_pool.generation import image_gen
    from dola_pool.scheduling import browser_pool as b

    bp = _pool(tmp_path, monkeypatch, dola=(), doubao=("5835",))
    monkeypatch.setattr(config, "LIMIT_RESET_TZ", "UTC")
    monkeypatch.setattr(config, "LIMIT_RESET_HOUR", 0)
    monkeypatch.setattr(config, "EGRESS_THROTTLE_SECONDS", 0)
    now = [datetime(2026, 12, 25, 10, 36, 8, tzinfo=timezone.utc).timestamp()]
    reset = datetime(2026, 12, 26, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(b.time, "time", lambda: now[0])
    dp = _FakeDP([])
    state, _ = _patch(monkeypatch, tmp_path, dp)
    monkeypatch.setattr(bp, "_pure_state", lambda _: state)
    calls = []

    def reject(*args, **kwargs):
        calls.append("5835")
        if kind == "http":
            raise RuntimeError("chat/completion HTTP 429")
        if kind == "http_code":
            raise RuntimeError('chat/completion HTTP 400: {"error_code":710022002}')
        if kind == "chain":
            return types.SimpleNamespace(error="", error_code="", conversation_id="conv", events=[])
        if kind == "sse":
            return types.SimpleNamespace(error="", error_code="", conversation_id="",
                                         events=[{"data": {"error_code": 710022004}}])
        return types.SimpleNamespace(error="当前服务访问频繁，请稍后重试", error_code="710022002",
                                     conversation_id="conv" if kind == "accepted" else "", events=[])

    dp.submit_chat_completion = reject
    model = "doubao-seedream-5.0-flash"
    chain = _reply_chain("访问频繁")
    chain["messages"][0]["ext"]["ai_creation_res_code"] = "710022002"
    dp.fetch_single_chain = lambda *args: chain
    error = image_gen.ImageUnconfirmedError if kind in {"accepted", "chain"} else image_gen.ImageThrottledError
    with pytest.raises(error):
        _run(bp.generate_image("山", model))
    assert calls == ["5835"]
    assert bp._meta("5835")["abnormal_until"] == reset
    assert not bp.used_today("5835")
    now[0] = reset - 1
    bp = b.BrowserPool(accounts_dir=bp.accounts_dir, db_path=config.POOL_DB_PATH)
    bp._persist_probe("5835", {"ok": True, "status": "ok"})
    bp.probe_hello_async = lambda *a, **k: pytest.fail("限流期间不应派单探测")
    with pytest.raises(RuntimeError, match="限流"):
        _run(bp.generate_image("山", model))
    with pytest.raises(RuntimeError, match="限流"):
        _run(bp.generate_video("山", "9:16", 10, "doubao-seedance-2.0-fast"))
    now[0] = reset
    bp.reset_daily_quotas(scheduled=True)

    async def ok(*a, **k):
        return {"ok": True}

    bp.probe_hello_async = ok
    monkeypatch.setattr(image_gen, "generate_image", lambda **kw: {"account": kw["account"]})
    assert _run(bp.generate_image("山", model))["account"] == "5835"

    async def video(account, *args, **kwargs):
        return {"account": account, "local_path": "test.mp4"}

    bp._generate_effective = video
    assert _run(bp.generate_video("山", "9:16", 10, "doubao-seedance-2.0-fast"))["account"] == "5835"


def test_image_rechecks_throttle_after_probe_and_preserves_manual_off(tmp_path, monkeypatch):
    from dola_pool.generation import image_gen
    from dola_pool.scheduling import browser_pool as b
    bp = _pool(tmp_path, monkeypatch, dola=())
    now = [bp.next_quota_reset_at() - 600]
    monkeypatch.setattr(b.time, "time", lambda: now[0])
    calls = []

    async def probe(account):
        if account == "db1":
            bp.note_account_throttle(account, "710022002")
        return {"ok": True}

    def generate(**kwargs):
        calls.append(kwargs["account"])
        return {"account": kwargs["account"]}

    bp.probe_hello_async = probe
    monkeypatch.setattr(image_gen, "generate_image", generate)
    _run(bp.generate_image("山", "doubao-seedream-4.5"))
    assert calls == ["db2"]
    bp.set_scheduling("db1", False)
    now[0] += 600
    bp.reset_daily_quotas(scheduled=True)
    _run(bp.generate_image("山", "doubao-seedream-4.5"))
    assert calls == ["db2", "db2"]
    assert not bp._meta("db1")["scheduling"]
