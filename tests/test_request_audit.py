"""No live accounts. Exercise the actual task writers and offline Doubao protocol stubs."""
import asyncio
import io
import json
from types import SimpleNamespace

import pytest
import requests

import config
from dola_pool.generation import doubao_gen, image_gen, request_audit as audit
from dola_pool.tasks.store import TaskStore
from test_doubao_public_dplus import admin, api, finish, offline, upstream
from test_image import _FakeDP, _patch, _pool, _rich_image


def transport(proxy=None):
    return SimpleNamespace(close=lambda: None, trust_env=False,
                           proxies={"https": proxy} if proxy else {})


@pytest.mark.parametrize("confirm", [False, True])
def test_video_throttle_stage_and_private_receipt(api, monkeypatch, confirm):
    dp = upstream(monkeypatch)
    original = dp.submit_chat_completion
    calls = []
    measured = []
    monkeypatch.setattr(config, "DOUBAO_EXIT_PROBE", True)
    monkeypatch.setattr(audit, "_probe", lambda proxy: measured.append(proxy) or "203.0.113.17")
    monkeypatch.setattr(doubao_gen, "_session", lambda *_: (transport("http://test:private@proxy"), {}, {}))

    def post(*args, **options):
        calls.append(bool(options.get("conversation_id")))
        if calls[-1] != confirm:
            return original(*args, **options)
        events = [{"data": {"error_code": 710022002, "error_msg": "当前服务访问频繁，请稍后重试",
                            "unrelated": "private-payload"}}]
        return SimpleNamespace(error_code="", error="", events=events, conversation_id="")

    dp.submit_chat_completion = post
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and public.failure_stage == "generation_failed"
    assert calls == ([False, True] if confirm else [False])
    attempt, = json.loads(row["attempt_history"])
    assert len(attempt["requests"]) == len(measured) == len(calls)
    event = attempt["requests"][-1]
    assert event["stage"] == ("视频确认" if confirm else "视频提交")
    assert event["route"] == "proxy" and event["exit_ip"] == "203.0.113.17"
    assert event["errors"] == [dict(code="710022002", message="当前服务访问频繁，请稍后重试", throttle_scope="unknown")]
    assert "private" not in row["attempt_history"]
    assert "203.0.113.17" not in public.model_dump_json() and "当前服务访问频繁" not in public.model_dump_json()


def test_image_retry_keeps_first_failure_and_searchable_after_success(tmp_path, monkeypatch):
    import server
    pool = _pool(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "pool", pool)
    monkeypatch.setattr(server, "store", TaskStore(str(tmp_path / "tasks.db")))
    monkeypatch.setattr(config, "EGRESS_THROTTLE_MIN_ACCOUNTS", 2)
    monkeypatch.setattr(config, "DOWNLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(config, "DOUBAO_EXIT_PROBE", True)
    dp = _FakeDP([_rich_image("ok")])
    state, _ = _patch(monkeypatch, tmp_path, dp)
    monkeypatch.setattr(pool, "_pure_state", lambda _: state)
    routes = iter([None, "http://u:private@proxy"])
    monkeypatch.setattr(image_gen, "_session", lambda *_: (transport(next(routes)), {}, {}))
    observed = []

    def probe(proxy):
        observed.append(proxy)
        if proxy:
            raise OSError("private")
        return "203.0.113.18"

    monkeypatch.setattr(audit, "_probe", probe)
    original = dp.submit_chat_completion

    def first(*args, **kwargs):
        dp.submit_chat_completion = original
        return SimpleNamespace(error="当前服务访问频繁", error_code="710022002")

    dp.submit_chat_completion = first
    result = asyncio.run(server._generate_images({}, {"model": "doubao-seedream-4.5", "prompt": "山"}))
    row, = server.store.search_tasks("710022002 203.0.113.18", task_type="image")
    assert row["status"] == "completed" and result["account"] == "db2"
    a, b = json.loads(row["attempt_history"])
    assert (a["account"], b["account"]) == ("db1", "db2")
    assert a["stage"] == "生图提交" and a["outcome"] == "failed" and b["outcome"] == "completed"
    assert a["finished_at"] <= b["started_at"]
    assert a["requests"][0]["errors"][0]["code"] == "710022002"
    assert a["requests"][0]["route"] == "direct"
    assert b["requests"][0]["route"] == "proxy" and b["requests"][0]["exit_ip"] is None
    assert len(observed) == 2 and "private" not in row["attempt_history"]
    assert "203.0.113.18" not in str(result)


@pytest.mark.parametrize("body,expected", [(b"8.8.4.4\n", "8.8.4.4"), (b"127.0.0.1", None),
                                          (b"fd00::2", None), (b"8.8.8.8%hidden", None)])
def test_probe_no_session_credentials_or_environment(monkeypatch, body, expected):
    def send(client, url, **options):
        assert url.startswith("https://") and options["allow_redirects"] is False
        assert not client.trust_env and not client.cookies and "Authorization" not in client.headers
        assert client.proxies == {"https": "http://proxy", "http": "http://proxy"}
        response = requests.Response()
        response.status_code, response.raw = 200, io.BytesIO(body)
        return response

    monkeypatch.setattr(requests.Session, "get", send)
    assert audit._probe("http://proxy") == expected


def test_http_failure_and_probe_failure_do_not_replace_original(monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_EXIT_PROBE", True)
    monkeypatch.setattr(audit, "_probe", lambda proxy: None)
    failure = RuntimeError('chat/completion HTTP 429: {"message":"token=veryprivate","other":"veryprivate"}')

    def post(*_):
        raise failure

    async def run():
        async with audit.task_scope():
            attempt = {"outcome": "running"}
            audit.bind(attempt)
            with pytest.raises(RuntimeError) as raised:
                audit.submit("续绘提交", SimpleNamespace(submit_chat_completion=post), transport())
            assert raised.value is failure
            return attempt["requests"][0]

    item = asyncio.run(run())
    assert item["errors"][0]["throttle_scope"] == "unknown" and item["http_status"] == 429
    assert item["exit_ip"] is None and "veryprivate" not in str(item)


def test_context_isolation_and_late_worker(monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_EXIT_PROBE", False)

    async def process(n):
        async with audit.task_scope():
            attempt = {"account": n, "outcome": "running"}
            audit.bind(attempt)
            dp = SimpleNamespace(submit_chat_completion=lambda _: SimpleNamespace(error_code=n))
            await asyncio.to_thread(audit.submit, "生图提交", dp, transport())
            attempt["outcome"] = "failed"
            audit.submit("迟到", dp, transport())
            event, = attempt["requests"]
            assert event["errors"][0]["code"] == str(n)
            assert event["probe"] == "disabled" and event["exit_ip"] is None

    async def run():
        await asyncio.gather(*(process(i) for i in range(1, 12)))

    asyncio.run(run())


def test_fixed_account_test_attempt_recorded_even_on_exception(admin, monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_EXIT_PROBE", False)
    admin.TEST_JOBS["test_audit"] = {}
    answer = SimpleNamespace(events=[], error_code=710022002, error="当前服务访问频繁")
    dp = SimpleNamespace(submit_chat_completion=lambda _: answer)

    async def generate(*args, **kwargs):
        await asyncio.to_thread(audit.submit, "视频提交", dp, transport())
        raise RuntimeError("本次提交受限")

    monkeypatch.setattr(admin.pool, "test_generate", generate)
    asyncio.run(admin._run_test_generate("test_audit", "db1", "湖水", "9:16", 9,
                                         "doubao-seedance-2.0-fast"))
    row = admin.store.get("test_audit")
    attempt, = json.loads(row["attempt_history"])
    assert attempt["outcome"] == "failed"
    assert attempt["requests"][0]["errors"][0]["code"] == "710022002"


def test_large_prior_history_retained_on_doubao_video(api, monkeypatch):
    name, model = "video_saved", "doubao-seedance-2.0-fast"
    api.store.create(name, model, "山", "9:16", 9)
    prior = [dict(account="old", attempt=i + 1, outcome="failed", error="旧记录" * 100) for i in range(101)]
    api.store.update(name, attempt_history=json.dumps(prior))

    async def generate(*args, **options):
        options["on_account_try"]("db1", 1)
        options["on_attempt_end"]("db1", 1, 0, "本次提交受限")
        raise RuntimeError("本次提交受限")

    monkeypatch.setattr(api.pool, "generate_video", generate)
    asyncio.run(api._run_task(name, model, "山", "9:16", 9, [], {}))
    history = json.loads(api.store.get(name)["attempt_history"])
    assert history[:-1] == prior and history[-1]["account"] == "db1"


def test_earlier_sse_error_not_overwritten_or_duplicated():
    frame = {"data": {"error_code": 710022002, "error_msg": "当前服务访问频繁"}}
    result = SimpleNamespace(events=[frame, frame, {"data": {"error_code": 0, "text": "private"}}],
                             error_code=12345, error="Cookie: private")
    errors = audit._errors(result)
    assert [e["code"] for e in errors] == ["710022002", "12345"]
    assert "private" not in str(errors)


def test_admin_detail_shows_retry_and_escapes_diagnostics():
    from test_task_ui_regressions import _run_list_script
    _run_list_script(r"""
const record = {id:'img_done', task_type:'image', status:'completed',
  attempt_history:JSON.stringify([
    {account:'first',outcome:'failed',stage:'生图提交',requests:[{
      route:'direct',exit_ip:'203.0.113.5',probe:'observed',stage:'生图提交',
      errors:[{code:'710022002',message:'<错误原文>',throttle_scope:'unknown'}]}]},
    {account:'next',outcome:'completed',stage:'生图完成',requests:[{
      route:'proxy',probe:'failed',stage:'生图提交'}]}
  ])};
const detail = taskDetailContent(record);
for(const item of ['第 1 次','第 2 次','203.0.113.5','直连','代理','探测失败','710022002',
                   '限流范围未知','&lt;错误原文&gt;','成功','失败'])assert.ok(detail.includes(item),item);
assert.doesNotMatch(detail,/<错误原文>|undefined|IP 被限流/);
assert.doesNotMatch(taskRow(record),/203.0.113.5/);
""")


@pytest.mark.parametrize("legacy", [True, False])
def test_local_offer_guard_is_identified_in_admin_history_only(admin, legacy):
    from dola_pool.dialogue import failure_text
    from dola_pool.dialogue.generation_errors import UpstreamReplyError
    from dola_pool.generation import doubao_receipts

    if legacy:
        raw = "【参考图不可用】上游方案存在少图、换图、搜图或改用文生视频的冲突，停止确认及重提"
        stored = "【上游·参考图问题】" + raw
    else:
        with pytest.raises(UpstreamReplyError) as exc:
            doubao_receipts.guard_offer("图10其他场景", 9)
        raw = str(exc.value)
        stored = failure_text.summarize(raw)
        assert "图号" in stored and "上游·" not in stored
    admin.store.enable_account_generations(admin.pool.generation_identity)
    task = "video_guard"
    history = json.dumps([dict(account="db1", outcome="failed", error=raw, started_at=admin.time.time())])
    admin.store.create(task, doubao_receipts.FAST_ID, "山", "9:16", 7)
    admin.store.update(task, account="db1", status="failed", error=stored, attempt=1,
                       attempt_history=history, upstream_error='{"ai_creation_res_code":"710082041"}')
    item, = asyncio.run(admin.admin_tasks(x_admin_key=None))["tasks"]
    record, = asyncio.run(admin.admin_account_generations("db1", limit=10, offset=0))["records"]
    assert item["error"].startswith("【本地参考图校验】") and "上游·" not in item["error"]
    assert json.loads(item["attempt_history"])[0]["error"] == record["error"] == item["error"]
    assert item["failure_stage"] is None and item["status"] == "failed"
    assert admin.store.get(task)["error"] == stored and admin.store.get(task)["attempt_history"] == history
    upstream = "【参考图不可用】参考图无法读取，请更换参考图。"
    assert failure_text.summarize(upstream).startswith("【上游·参考图问题】")


def test_no_attempt_queue_timeout_not_an_upstream_rejection(admin):
    from dola_pool.dialogue import failure_text
    text = "能接这一单的号都在出片中，排队到任务时限仍未空出；请稍后重试"
    assert not failure_text.label_for("出了点问题，请稍后重试")
    assert failure_text.summarize(text) == "【本地排队超时】" + text
    legacy = "【上游·限流】" + text
    admin.store.create("video_wait", "doubao-seedance-2.0-fast", "山", "9:16", 9)
    admin.store.update("video_wait", status="failed", error=legacy)
    item, = asyncio.run(admin.admin_tasks(x_admin_key=None))["tasks"]
    assert item["error"] == "【本地排队超时】" + text
    assert admin.store.get("video_wait")["error"] == legacy
    for evidence in ({"account": "db1"}, {"failure_code": "710022002"}, {"attempt": 1}):
        assert failure_text.admin_queue_error(dict(error=legacy, **evidence)) == legacy
