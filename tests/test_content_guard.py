"""Offline Fast admission, receipt and identity regressions. No live services."""
import asyncio
import json
import time
import uuid
from types import SimpleNamespace

import httpx
import pytest

import config
from dola_pool.dialogue import upstream_error
from dola_pool.dialogue.generation_errors import UpstreamGenerationFailed
from dola_pool.dialogue.upstream_reply import final_generation_failure
from dola_pool.generation import content_guard as guard
from dola_pool.generation.doubao_receipts import FAST_ID
from dola_pool.tasks.store import TaskStore


PROMPT = "街道两旁的路灯依次亮起，镜头缓缓抬升，远处的桥梁和山谷逐渐显现。" * 3


def failure(code="710092002"):
    return dict(status="failed", finished_at=time.time(), error="internal", failure_code=code,
                upstream_error=json.dumps({"ai_creation_tool_list": [{"status": 5, "fail_code": code}]}))


@pytest.fixture
def db(tmp_path):
    store = TaskStore(str(tmp_path / "test.db"))
    yield store
    store._conn.close()


def make(db, tid, prompt=PROMPT, paths=(), **options):
    opts = dict(api_key_hash="key", relay_subject="a" * 64, reference_images=json.dumps(list(map(str, paths))))
    db.create(tid, FAST_ID, prompt, "9:16", 5, **{**opts, **options})
    return guard.material_key(db.get(tid), paths)


def test_no_cross_customer_fallback_for_legacy_relay(db, monkeypatch):
    monkeypatch.setattr(config, "RELAY_KEY_HASHES", {"shared"})
    assert make(db, "legacy", api_key_hash="shared", relay_subject=None) is None
    assert make(db, "scoped", api_key_hash="shared")
    assert make(db, "direct", api_key_hash="direct", relay_subject=None)


def test_byte_identity_order_scope_and_exact_prompt(db, tmp_path):
    a, b, copy = (tmp_path / n for n in ("first.png", "second.png", "signed-again.jpg"))
    a.write_bytes(b"a")
    b.write_bytes(b"b")
    copy.write_bytes(b"a")
    paths = [a, b]
    key = make(db, "first", paths=paths)
    guard.check(db, "first", key, PROMPT)
    db.update("first", **failure())
    assert make(db, "copy", paths=[copy, b]) == key
    with pytest.raises(guard.DuplicateContent):
        guard.check(db, "copy", key, PROMPT)
    assert make(db, "order", paths=[b, a]) != key
    assert make(db, "other", paths=paths, relay_subject="b" * 64) != key
    assert make(db, "otherkey", paths=paths, api_key_hash="new") != key
    assert make(db, "one", paths=[a]) != key
    row = db.get("first")
    for k, v in (("ratio", "16:9"), ("duration", 6), ("requested_resolution", "1080p"),
                 ("video_count", 2), ("prompt_supplement", "extra"), ("requested_mode", "chat")):
        assert guard.material_key({**row, k: v}, paths) != key
    for k, v in (("api_key_hash", None), ("conversation_id", "old"), ("attempt", 1),
                 ("task_type", "image"), ("recover_state", "watching"), ("model", "other")):
        assert guard.material_key({**row, k: v}, paths) is None
    for n, text, expected in [("minor", PROMPT + " ", 1), ("edit", PROMPT.replace("桥", "树", 1), 1),
                              ("new", "阳光洒在湖上", 0)]:
        guard.check(db, n, make(db, n, text, paths), text)
        assert db.get(n)["content_observed"] == expected
    copy.write_bytes(b"replaced")
    assert guard.material_key(row, [copy, b]) != key


@pytest.mark.parametrize("change", [
    {"status": "processing"}, {"recover_state": "watching"}, {"validation_status": "failed"},
    {"upstream_error": None}, {"video_link": "link"}, {"doubao_download_vid": "known"},
    {"attempt_history": json.dumps([{"doubao_receipt": {"has_video": True}}])},
    {"failure_code": "710022002"}, {"failure_code": "710082023"}, {"failure_code": "content_duplicate"},
    {"upstream_error": '{"ai_creation_tool_list":[{"status":2}]}'},
    {"upstream_error": '{"risk_fake_item":1}'}, {"error": "版权限制", "failure_code": None,
     "upstream_error": '{"ai_creation_tool_list":[{"status":5,"failure_reason":"tool_failed"}]}'},
])
def test_uncertain_and_non_content_never_block_or_flag(db, change):
    key = make(db, "first")
    guard.check(db, "first", key, PROMPT)
    db.update("first", **{**failure(), **change})
    guard.check(db, "second", make(db, "second"), PROMPT)
    guard.check(db, "near", make(db, "near", PROMPT + "!"), PROMPT + "!")
    assert not db.get("near")["content_observed"]


def test_window_restart_late_receipt_and_success(db):
    key = make(db, "first")
    guard.check(db, "first", key, PROMPT)
    guard.check(db, "queued", make(db, "queued"), PROMPT)
    db.update("first", **failure())
    other = TaskStore(db.db_path)
    try:
        with pytest.raises(guard.DuplicateContent):
            guard.check(other, "queued", key, PROMPT, observe=False)
        db.update("queued", status="failed", failure_code="content_duplicate", finished_at=time.time())
        db.update("first", finished_at=time.time() - guard.WINDOW_SECONDS - 1)
        guard.check(other, "third", make(db, "third"), PROMPT)
        db.update("first", finished_at=time.time() - 5)
        db.update("third", status="completed", finished_at=time.time())
        guard.check(other, "fourth", make(db, "fourth"), PROMPT)
    finally:
        other._conn.close()


def test_exact_match_not_lost_to_observation_limit_or_daily_quota(db):
    key = make(db, "original")
    guard.check(db, "original", key, PROMPT)
    db.update("original", **failure())
    for i in range(34):
        make(db, f"other-{i}", f"another {i}")
        db.update(f"other-{i}", risk_material=key, **failure())
    make(db, "repeat")
    with pytest.raises(guard.DuplicateContent):
        guard.prepare(db, db.get("repeat"), [], PROMPT)
    db.update("repeat", status="failed", failure_code="content_duplicate", finished_at=time.time())
    assert db.key_usage("key")["total"] == 35
    make(db, "unrelated", "normal", daily_limit=36)
    assert guard.prepare(db, db.get("unrelated"), [], "truncated") is None


@pytest.mark.parametrize("code", list(upstream_error.CONTENT_CODES))
def test_rejection_code_disables_even_legacy_retry(tmp_path, monkeypatch, code):
    from test_portrait_retry import _dispatch
    from test_task_deadline import _run
    failed = final_generation_failure({"finished": True, "tools": [{"status": 5, "failCode": code}]}, False)
    assert not failed["retryable"]
    exc = UpstreamGenerationFailed("上游生成失败", "private", code=code, conversation_id="c",
                                   retryable=True, not_charged=True)
    calls, run = _dispatch(tmp_path, monkeypatch, {"acc1": exc})
    with pytest.raises(UpstreamGenerationFailed):
        _run(run)
    assert calls == ["acc1"]


@pytest.mark.parametrize("deferred", [False, True])
def test_real_http_dispatch_replay_and_duplicate(tmp_path, monkeypatch, db, deferred):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "init.db"))
    monkeypatch.setattr(config, "POOL_DB_PATH", str(tmp_path / "pool.db"))
    monkeypatch.setattr(config, "API_KEYS", ["test", "direct"])
    import server
    monkeypatch.setattr(config, "RELAY_KEY_HASHES", {server._hash_key("test")})
    monkeypatch.setattr(server, "store", db)
    calls = []
    if deferred:
        class Pending:
            on_ready = None

            def __len__(self):
                return 1

        async def download(urls, task_id):
            assert len(urls) == 1
            return None, Pending()

        async def validated(urls):
            return urls

        monkeypatch.setattr(server, "validate_reference_urls", validated)
        monkeypatch.setattr(server, "download_reference_images", download)
        monkeypatch.setattr(server, "save_reference_thumbnails", lambda *_: [])

    async def generate(prompt, *args, **kw):
        kw["on_dispatch"]()
        if deferred:
            path = tmp_path / "downloaded.png"
            path.write_bytes(b"unchanged image")
            await kw["reference_image_paths"].on_ready([str(path)])
        kw["on_account_try"]("account", 1)
        calls.append(prompt)
        err = UpstreamGenerationFailed("输入审核未通过", "private", code="710092002", conversation_id="c",
                                       retryable=False, not_charged=True)
        raise upstream_error.attach(err, json.loads(failure()["upstream_error"]))

    monkeypatch.setattr(server, "pool", SimpleNamespace(available=True, accounts=["account"],
                       generate_video=generate, execution_mode_for=lambda *_: "chat"))

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                     base_url="http://localhost", headers={"Authorization": "Bearer test"}) as client:
            async def submit(prompt, subject, req):
                path = "/v1/videos/generations"
                payload = dict(model=FAST_ID, duration=5, prompt=prompt, resolution="720p", ratio="9:16",
                               relay_subject=subject, delivery_policy="link_only")
                if deferred:
                    payload["reference_images"] = ["https://example.com/image.png?id=" + req]
                headers = {"Idempotency-Key": req}
                response = await client.post(path, json=payload, headers=headers)
                assert response.status_code == 200, response.text
                tid = response.json()["id"]
                for _ in range(150):
                    if db.get(tid)["status"] == "failed":
                        break
                    await asyncio.sleep(.01)
                receipt = await client.get("/v1/video-requests/" + req)
                assert receipt.json()["status"] == "failed"
                assert receipt.json()["failure_stage"] == "generation_failed"
                assert subject not in receipt.text and "private" not in receipt.text and "risk_material" not in receipt.text
                assert receipt.json() == (await client.get("/v1/videos/" + tid)).json()
                assert (await client.post(path, json=payload, headers=headers)).json()["id"] == tid
                assert (await client.post(path, json={**payload, "prompt": "different"}, headers=headers)).status_code == 409
                return receipt.json()

            spoof = await client.post("/v1/videos/generations",
                                      headers={"Authorization": "Bearer direct",
                                               "Idempotency-Key": "vid_" + str(uuid.uuid4())},
                                      json=dict(model=FAST_ID, duration=5, prompt=PROMPT, ratio="9:16",
                                                resolution="720p", relay_subject="d" * 64))
            assert spoof.status_code == 422 and "not allowed for this key" in spoof.text
            first = await submit(PROMPT, "a"*64, "vid_" + str(uuid.uuid4()))
            assert first["failure_code"] == "content_input_rejected"
            repeat = await submit(PROMPT, "a"*64, "vid_" + str(uuid.uuid4()))
            assert repeat["failure_code"] == "content_duplicate"
            blocked = db.get(repeat["id"])
            assert not blocked["quota_claimed"] and not blocked["attempt"] and not blocked["account"]
            near = await submit(PROMPT+"!", "a"*64, "vid_" + str(uuid.uuid4()))
            assert near["content_observed"] and near["failure_code"] == "content_input_rejected"
            other = await submit(PROMPT, "b"*64, "vid_" + str(uuid.uuid4()))
            assert other["failure_code"] == "content_input_rejected" and not other.get("content_observed")
            assert len(calls) == 3

    # Do not replace the thread's existing loop used by other server tests.
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(run())
    finally:
        loop.close()
