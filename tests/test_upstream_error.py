"""Issue #24: offline diagnostics -> exception/result -> DB -> public API."""
import asyncio
import json
import sqlite3
import types
from contextlib import asynccontextmanager

import pytest

from dola_pool.dialogue import upstream_error as diagnostics


RAW = {"ai_creation_res_code": "710082023", "ai_creation_tool_list": json.dumps([
    {"status": 5, "fail_code": 710082023, "failure_reason": "cta_limit",
     "file_type": "video", "tool_name": "text_to_video",
     "cookie": "do-not-store", "download_url": "https://invalid/?token=secret"}
]), "token": "do-not-store", "log_id": "private-trace"}


def message(text="视频生成失败，生成额度未扣除。", ext=None):
    return {"message_id": "synthetic-message", "index_in_conv": 3, "user_type": 2,
            "content_block": [{"content": {"text_block": {"text": text}}, "is_finish": True}],
            "ext": RAW if ext is None else ext}


def test_actual_message_fields_are_retained_and_allowlisted():
    from dola_pool.generation.doubao_gen import _messages
    row = _messages({"messages": [message()]})[0]
    error = diagnostics.attach(RuntimeError(row["text"]), row["upstream_error"])
    fields = diagnostics.failure_fields(error)
    assert fields["failure_code"] == "710082023"
    assert json.loads(fields["upstream_error"])["ai_creation_tool_list"] == [
        {"status": "5", "fail_code": "710082023", "failure_reason": "cta_limit"}]
    assert not any(secret in fields["upstream_error"] for secret in
                   ("do-not-store", "https://", "private-trace", "token", "cookie"))
    assert str(error) == "视频生成失败，生成额度未扣除。"


@pytest.mark.parametrize("value", [None, [], True, "{", "x" * 16385, "[" * 2000])
def test_malformed_diagnostics_never_mask_original_failure(value):
    error = diagnostics.attach(ValueError("original"), value)
    assert str(error) == "original"
    assert diagnostics.failure_fields(error) == {"failure_code": None, "upstream_error": None}


def test_bounded_tools_and_freeform_reason_not_exposed():
    raw = {"ai_creation_res_code": True, "ai_creation_tool_list": [
        {"status": 5, "fail_code": "https://invalid/secret", "failure_reason": "cookie=secret"}
    ] * 100}
    normalized = diagnostics.normalize(raw)
    assert normalized == {"ai_creation_tool_list": [{"status": "5"}] * 16}


@pytest.mark.parametrize("status,code", [("4", "710082023"), ("5", "0"), ("1", "710082041")])
def test_non_failure_codes_do_not_become_failure_code(status, code):
    fields = diagnostics.failure_fields({"upstream_error": {
        "ai_creation_res_code": "710082041", "ai_creation_tool_list": [
            {"status": status, "fail_code": code}]}})
    assert fields["failure_code"] is None
    assert json.loads(fields["upstream_error"])["ai_creation_res_code"] == "710082041"


def test_legacy_sqlite_migration_and_reopen(tmp_path):
    from dola_pool.tasks.store import TaskStore
    path = tmp_path / "legacy.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, model TEXT, prompt TEXT, ratio TEXT, duration INTEGER, status TEXT, video_url TEXT, error TEXT, created_at REAL, updated_at REAL)")
    db.commit(); db.close()
    store = TaskStore(str(path))
    store.create("case", "doubao-seedance-2.0-fast", "synthetic", "16:9", 5)
    store.update("case", status="failed", error="unchanged", **diagnostics.failure_fields({"upstream_error": RAW}))
    store._conn.close()
    reopened = TaskStore(str(path))
    row = reopened.get("case")
    assert row["error"] == "unchanged" and row["failure_code"] == "710082023"
    assert diagnostics.public_fields(row)["upstream_error"] is None
    assert diagnostics.public_fields({**row, "status": "completed"}) == {"failure_code": None, "upstream_error": None}
    reopened.update("case", status="completed")
    assert reopened.get("case")["failure_code"] is None
    assert reopened.get("case")["upstream_error"] is None
    reopened._conn.close()


def test_generation_exception_keeps_diagnostics(monkeypatch, tmp_path):
    from test_doubao import _FakeDP, _gen, FREE_ACCEPTED
    from dola_pool.dialogue.generation_errors import UpstreamReplyError
    ext = {**RAW, "agent_name": "Agent-Creation", "has_video_gen": "1"}
    dp = _FakeDP([(0, FREE_ACCEPTED, []), (0, "视频生成失败", [], ext)])
    with pytest.raises(UpstreamReplyError) as failure:
        _gen(monkeypatch, tmp_path, dp)
    assert diagnostics.failure_fields(failure.value)["failure_code"] == "710082023"
    assert dp.replies == [] and dp.downloaded == []


def test_work_failure_keeps_code_without_changing_exception(monkeypatch):
    from test_work_session import load_agent
    _WorkSession = load_agent(monkeypatch)._WorkSession
    from dola_pool.generation.doubao_gen import DoubaoQuotaError
    session = object.__new__(_WorkSession)
    session.site = "doubao"
    error = session.creation_failure([message()])
    assert isinstance(error, DoubaoQuotaError)
    assert diagnostics.failure_fields(error)["failure_code"] == "710082023"


@asynccontextmanager
async def idle_account(*args):
    yield


def fake_pool():
    from dola_pool.scheduling.browser_pool import BrowserPool
    from dola_pool.dialogue.generation_errors import UpstreamReplyError
    class TestPool(BrowserPool):
        @property
        def accounts(self):
            return ["synthetic"]
    pool = object.__new__(TestPool)
    pool._locks = {}
    pool.semaphore = asyncio.Semaphore(1)
    pool.site_of = lambda _: "doubao"
    pool._meta = lambda _: None
    pool.same_login = lambda _: []
    pool.egress_throttle_remaining = lambda _: 0
    pool.execution_mode_for = lambda *args: "auto"
    pool._duration_cost = lambda *args: 1
    pool._use_account = idle_account
    pool._note_upstream_failure = lambda *args: None
    async def fail(*args, **kwargs):
        raise diagnostics.attach(UpstreamReplyError("上游生成失败", "视频生成失败，生成额度未扣除。"), RAW)
    pool._generate_effective = fail
    return pool


def test_pool_admin_db_and_public_api_roundtrip(monkeypatch, tmp_path):
    import server
    from dola_pool.tasks.store import TaskStore
    from fastapi.testclient import TestClient
    store = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "pool", fake_pool())
    monkeypatch.setattr(server, "TEST_JOBS", {"case": {}})
    monkeypatch.setattr(server, "_auth", lambda _: {"api_key_hash": None})
    asyncio.run(server._run_test_generate("case", "synthetic", "x", "16:9", 5, "doubao-seedance-2.0-fast"))
    row = store.get("case")
    assert row["status"] == "failed" and row["failure_code"] == "710082023"
    assert "生成额度未扣除" in row["error"]
    assert server.TEST_JOBS["case"]["result"]["failure_code"] == "710082023"
    # No lifespan: no workers, real network, account cookies or video generation.
    client = TestClient(server.app)
    for path in ("/v1/videos/case", "/api/v3/contents/generations/tasks/case"):
        response = client.get(path)
        assert response.status_code == 200
        body = response.json()
        assert body["failure_code"] is None
        assert body["error"] == "视频生成失败"
        assert "生成额度未扣除" not in response.text
        assert body["upstream_error"] is None and "710082023" not in response.text
    monkeypatch.setattr(server, "_auth", lambda _: {"api_key_hash": "another-client"})
    assert client.get("/v1/videos/case").status_code == 404
    client.close(); store._conn.close()


@pytest.mark.parametrize("status,recovery,detail,expected", [
    ("failed", "", "【创作参数未确认】存在否定、附加条件或参数冲突，未确认或重提", "视频生成失败"),
    ("failed", "watching", "等待原会话出片超时", "视频仍在处理中，请稍后查看"),
    ("failed", "", "", "视频生成失败"),
    ("queued", "", "重新排队的内部原因", None),
    ("processing", "", "服务中断后继续", None),
    ("completed", "recovered", "上次尝试失败", None),
])
def test_video_error_is_private_across_client_routes(monkeypatch, tmp_path, status, recovery, detail, expected):
    import server
    from dola_pool.tasks.store import TaskStore
    from fastapi.testclient import TestClient

    store = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "_auth", lambda _: {"api_key_hash": None})
    monkeypatch.setattr(server, "_admin_auth", lambda _: None)
    client = TestClient(server.app)
    try:
        store.create("case", "doubao-seedance-2.0-fast", "synthetic", "16:9", 9)
        store.update("case", status=status, error=detail, recover_state=recovery)
        for base in ("/v1/videos", *server.ARK_TASK_PATHS):
            response = client.get(f"{base}/case")
            assert response.status_code == 200
            body = response.json()
            assert body.get("error") == expected
            assert not detail or detail not in response.text
            if base == "/v1/videos":
                assert body["status"] == status and body["error"] == expected
                assert body["failure_stage"] == ("recovering" if recovery == "watching" else None)
                if expected:
                    assert body["progress"]["message"] == expected
            else:
                assert ("error" in body) == (status == "failed")
        assert client.get("/api/admin/tasks").json()["tasks"][0]["error"] == detail
        assert store.get("case")["error"] == detail
    finally:
        client.close()
        store._conn.close()


def test_later_success_does_not_reuse_earlier_tool_failure():
    fields = diagnostics.failure_fields({"upstream_error": {"ai_creation_tool_list": [
        {"status": 5, "fail_code": 710082023}, {"status": 4, "fail_code": 0}]}})
    assert fields["failure_code"] is None


def test_non_video_tool_failure_is_not_reported_as_video_failure():
    assert diagnostics.normalize({"ai_creation_tool_list": [
        {"file_type": "image", "tool_name": "text_to_image", "status": 5, "fail_code": 123}]}) == {}


def test_existing_typed_failure_preserves_retry_policy():
    from dola_pool.dialogue.generation_errors import UpstreamGenerationFailed
    error = UpstreamGenerationFailed("上游生成失败", "failed", code="710082023",
                                    conversation_id="synthetic", retryable=False, not_charged=True)
    assert diagnostics.failure_fields(error)["failure_code"] == "710082023"
    assert error.retryable is False and error.not_charged is True


def test_typed_failure_does_not_invent_an_upstream_record():
    from dola_pool.dialogue.generation_errors import UpstreamGenerationFailed
    error = UpstreamGenerationFailed("上游生成失败", "failed", code="710082023",
                                    conversation_id="synthetic", retryable=False, not_charged=True)
    assert diagnostics.failure_fields(error) == {"failure_code": "710082023", "upstream_error": None}
    diagnostics.attach(error, RAW)
    assert json.loads(diagnostics.failure_fields(error)["upstream_error"])["ai_creation_tool_list"][0][
        "failure_reason"] == "cta_limit"


def test_unrelated_exception_code_attribute_is_ignored():
    error = RuntimeError("http")
    error.code = 503
    assert diagnostics.failure_fields(error)["failure_code"] is None


def test_wrapped_failure_keeps_the_original_code_without_following_context():
    with pytest.raises(RuntimeError) as wrapped:
        raise RuntimeError("连续 3 次生成均失败") from diagnostics.attach(ValueError("x"), RAW)
    assert diagnostics.failure_fields(wrapped.value)["failure_code"] == "710082023"
    with pytest.raises(RuntimeError) as unrelated:
        try:
            raise diagnostics.attach(ValueError("x"), RAW)
        except ValueError:
            raise RuntimeError("unrelated cleanup error")
    assert diagnostics.failure_fields(unrelated.value)["failure_code"] is None


def test_exhausted_accounts_keep_the_last_upstream_code(tmp_path, monkeypatch):
    from test_auto_recover import _run
    from test_portrait_retry import _dispatch
    failures = {name: diagnostics.attach(RuntimeError("出片未成功"), RAW) for name in ("acc1", "acc2", "acc3")}
    calls, run = _dispatch(tmp_path, monkeypatch, failures)
    with pytest.raises(RuntimeError, match="次生成均失败") as failure:
        _run(run)
    assert calls
    assert diagnostics.failure_fields(failure.value)["failure_code"] == "710082023"


KNOWN = {"failure_code": "710082023", "upstream_error": json.dumps({"ai_creation_res_code": "710082023"})}


@pytest.mark.parametrize("res,expected", [
    ({}, KNOWN),                                                          # 没读到：保留
    ({"upstream_error": {"ai_creation_res_code": "710082041"}}, KNOWN),   # 只有前置码：保留
    ({"upstream_error": {"ai_creation_tool_list": [{"status": 5, "fail_code": 7}]}},
     {"failure_code": "7", "upstream_error": json.dumps({"ai_creation_tool_list": [
         {"status": "5", "fail_code": "7"}]})}),
])
def test_final_readback_never_erases_a_known_code(tmp_path, monkeypatch, res, expected):
    import time
    from test_auto_recover import FakePool, _run, _server
    server = _server(tmp_path, monkeypatch, FakePool([{"status": "failed", "local_path": "", "final": True,
                                                       "detail": "x", **res}]))
    server.store.update("video_t1", recover_state="watching", recover_until=time.time() + 60, **KNOWN)
    _run(server._recover_loop("video_t1"))
    row = server.store.get("video_t1")
    assert row["recover_state"] == "gave_up"
    assert {key: row[key] for key in expected} == expected


def test_recovered_mismatched_clip_clears_the_old_code(tmp_path, monkeypatch):
    import time
    from test_auto_recover import FakePool, _run, _server
    server = _server(tmp_path, monkeypatch, FakePool([{"local_path": str(tmp_path / "dl" / "a.mp4"),
                                                       "validation_error": "参考图未用于生成"}]))
    server.store.update("video_t1", recover_state="watching", recover_until=time.time() + 60, **KNOWN)
    _run(server._recover_loop("video_t1"))
    row = server.store.get("video_t1")
    assert row["status"] == "failed" and row["failure_code"] is None and row["upstream_error"] is None


def test_work_recovery_mismatched_clip_clears_the_old_code(tmp_path, monkeypatch):
    from test_auto_recover import _run
    from test_work_followups import work_server
    server, _pool = work_server(tmp_path, monkeypatch, [{"local_path": str(tmp_path / "a.mp4"),
                                                         "validation_error": "参考图未用于生成"}])
    server.store.update("video_t1", model="doubao-seedance-2.0-fast", execution_mode="work", **KNOWN)
    _run(server._recover_loop("video_t1"))
    row = server.store.get("video_t1")
    assert row["status"] == "failed" and row["failure_code"] is None and row["upstream_error"] is None


REFUSAL = "【上游生成失败】我无法协助创作这类内容。你可以尝试其他主题，我会尽力为你提供帮助。本次未扣除额度。"


def test_rejected_content_requires_a_final_receipt():
    row = {"status": "failed", "error": REFUSAL}
    assert diagnostics.public_fields(row, "generation_failed")["failure_code"] is None
    row["upstream_error"] = {"ai_creation_tool_list": [{"status": "5", "fail_code": "710082022"}]}
    assert diagnostics.public_fields(row, "generation_failed")["failure_code"] == "content_rejected"
    for stage in ("delivery_validation", "generation_unconfirmed", "recovering", "rate_limited", None):
        assert diagnostics.public_fields(row, stage)["failure_code"] is None
    row["status"] = "completed"
    assert diagnostics.public_fields(row, "generation_failed")["failure_code"] is None


@pytest.mark.parametrize("code,detail,watching,expected", [
    ("710092006", "private", False, "content_copyright"),
    (None, "【上游·版权/侵权】当前生成内容因为视频画面涉及到版权或第三方权利限制，暂无法提供。技术细节：private", False, "content_copyright"),
    ("710082023", "【上游·内容审核】private", False, None),
    (None, "private 提示词回显：涉及版权限制", False, None),
    (None, "【上游·版权/侵权】无版权限制的舞台\n技术细节：private", False, None),
    (None, "【上游·版权/侵权】未知失败\n技术细节：生成的视频可能涉及版权限制，请更换输入内容后重试", False, None),
    (None, "【上游·版权/侵权】【生成结果审核未通过】生成的视频可能涉及版权限制，请更换输入内容后重试", False, "content_copyright"),
    (None, "【上游·肖像保护】private", False, None),
    (None, "【上游·版权/侵权】【输入审核未通过】输入图片可能涉及版权限制，请更换输入内容后重试", False, "content_input_rejected"),
    ("710092002", "private", False, "content_input_rejected"),
    ("710082031", "private", False, "content_input_rejected"),
    (None, "【上游·版权/侵权】【内容拒绝】生成的音频可能涉及版权限制，请更换输入内容后重试", False, "content_copyright"),
    (None, "【上游·版权/侵权】【输入审核未通过】该图片无版权限制", False, None),
    ("710092006", "private", True, None),
    ("710082022", "【上游·版权/侵权】【上游生成失败】private", False, "content_rejected"),
    ("710082022", "private", True, None),
    (None, REFUSAL, False, "content_rejected"),
    (None, REFUSAL, True, None),
    (None, "private 提示词回显：" + REFUSAL, False, None),
    (None, REFUSAL + " private", False, None),
    ("710082023", REFUSAL, False, None),
])
def test_video_receipts_only_disclose_allowed_failures(monkeypatch, tmp_path, code, detail, watching, expected):
    import server
    from dola_pool.tasks.store import TaskStore
    from fastapi.testclient import TestClient

    store = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "_auth", lambda _: {"api_key_hash": None})
    client = TestClient(server.app)
    try:
        store.create("case", "doubao-seedance-2.0-fast", "synthetic", "16:9", 9)
        store.update("case", status="failed", execution_mode="chat", error=detail, failure_code=code,
                     recover_state="watching" if watching else "",
                     watermark_reason="private", source_fallback_reason="private",
                     requested_resolution="1080p", upscale_error="private",
                     delivery_status="watermark_rejected", watermark_status="private",
                     upstream_error=json.dumps({"ai_creation_tool_list": [{"status": "5", "failure_reason": "tool_failed"}]}))
        for base in ("/v1/videos", *server.ARK_TASK_PATHS):
            response = client.get(f"{base}/case")
            body = response.json()
            assert response.status_code == 200
            assert body["failure_code"] == expected
            assert body["upstream_error"] is None
            assert all(x not in response.text for x in ("710092006", "710082023", "710082022", "我无法协助", "private", "tool_failed"))
            assert body["error"] == (diagnostics.COPYRIGHT_MESSAGE if expected == "content_copyright" else
                                     diagnostics.INPUT_MESSAGE if expected == "content_input_rejected" else
                                     "生成内容未通过审核，请检查是否涉及侵权或违规，并调整参考素材或提示词。" if expected == "content_rejected" else
                                     "视频仍在处理中，请稍后查看" if watching else "视频生成失败")
            if base == "/v1/videos":
                assert body["failure_stage"] == ("recovering" if watching else "generation_failed")
                assert body["progress"]["message"] == body["error"]
                assert body["failure_hint"] == (body["error"] if expected else None)
        assert store.get("case")["error"] == detail
    finally:
        client.close()
        store._conn.close()
