"""带图 Fast 连续两批的失败模式。只使用隔离库、模拟回执和虚拟时间。"""
import json
from types import SimpleNamespace

import pytest

from dola_pool.dialogue import upstream_error
from dola_pool.dialogue.generation_errors import UpstreamReplyError
from dola_pool.dialogue.prompt_context import ratio_note
from dola_pool.generation import doubao_gen as g, doubao_receipts as receipts
from test_doubao import _pool, _run
from test_doubao_delegated_binding import STARTED, FINISHED, generic_receipts
from test_doubao_fast_route import FIRST, CAPABILITY, PLAIN, fake
from test_doubao_general_confirmation import Flow, OFFER, bound_video, offline, run
from test_doubao_receipts import attached
from test_doubao_threads import FAST, bot, chain, parent, recover


def test_handoff_uses_shared_cooldown_but_does_not_resubmit(tmp_path, monkeypatch):
    b, pool = _pool(tmp_path, monkeypatch, dola=())
    now = [g.time.time()]
    monkeypatch.setattr(b.time, "time", lambda: now[0])
    dp = fake([(0, FIRST, [], PLAIN), (1, CAPABILITY, [], PLAIN), (2, CAPABILITY, [], PLAIN)])
    calls = []

    async def generate(name, *args, **kwargs):
        calls.append(name)
        if len(calls) == 1:
            return run(dp, tmp_path, monkeypatch)
        return {"local_path": "v.mp4", "account": name}

    pool._generate_effective = generate
    def dispatch():
        return _run(pool.generate_video("原分镜", "9:16", 11, FAST, reference_image_paths=["a"]))
    with pytest.raises(TimeoutError):
        dispatch()
    assert calls == ["db1"] and len(dp.initial) == 1 and len(dp.replies) == 2
    now[0] += 95
    assert dispatch()["account"] == "db2"
    assert not pool.used_today("db1") and not pool._meta("db1")["abnormal_until"]
    now[0] += 26
    assert dispatch()["account"] == "db1"


@pytest.mark.parametrize("kind", ["numeric", "text", "http", "code_only"])
def test_initial_throttle_does_not_retry_or_disappear_on_login(tmp_path, monkeypatch, kind):
    b, pool = _pool(tmp_path, monkeypatch, dola=())
    monkeypatch.setattr(g.config, "EGRESS_THROTTLE_MIN_ACCOUNTS", 1)
    monkeypatch.setattr(g.config, "EGRESS_THROTTLE_SECONDS", 60)
    dp = Flow([], [])
    calls = []

    def reject(*a, **kw):
        if kind == "http":
            raise RuntimeError("chat/completion HTTP 429 secret")
        return SimpleNamespace(conversation_id="", error_code="" if kind == "text" else 710022004,
                               error={"numeric": "rate limited secret", "text": "rate limited, please retry later",
                                      "code_only": ""}[kind])
    dp.submit_chat_completion = reject

    async def generate(name, *args, **kwargs):
        calls.append(name)
        return run(dp, tmp_path, monkeypatch)

    pool._generate_effective = generate
    with pytest.raises(UpstreamReplyError) as error:
        _run(pool.generate_video("原分镜", "9:16", 11, FAST, max_attempts=2))
    assert not error.value.allow_account_retry and calls == ["db1"]
    fields = upstream_error.failure_fields(error.value)
    assert fields["failure_code"] == {"http": "429", "text": None}.get(kind, "710022004")
    assert "secret" not in str(error.value) + str(fields)
    assert not pool.used_today("db1")
    pool._persist_probe("db1", {"ok": True, "status": "ok", "reason": "豆包登录有效"})
    assert pool._meta("db1")["throttle_streak"] == 1
    assert pool._meta("db1")["abnormal_until"] > g.time.time()
    assert pool.egress_throttle_remaining("db1") > 0


def test_repeated_submit_rejection_still_paused_after_one_hour_and_restart(tmp_path, monkeypatch):
    b, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=("db1",))
    now = [g.time.time()]
    monkeypatch.setattr(b.time, "time", lambda: now[0])
    monkeypatch.setattr(g.config, "THROTTLE_ACCOUNT_COOLDOWN_SECONDS", 1800)
    monkeypatch.setattr(g.config, "THROTTLE_ACCOUNT_COOLDOWN_MAX_SECONDS", 28800)
    reason = str(g._submit_throttle("710022004"))
    assert pool.note_account_throttle("db1", reason) == 1800
    now[0] += 45 * 60
    pool = b.BrowserPool(accounts_dir=pool.accounts_dir, db_path=g.config.POOL_DB_PATH)
    assert pool.note_account_throttle("db1", reason) == 7200
    now[0] += 68 * 60
    pool._persist_probe("db1", {"ok": True, "status": "ok", "reason": "豆包登录有效"})
    assert pool.list_accounts()[0]["group"] in pool.BLOCKED_GROUPS
    pool._generate_effective = lambda *a, **kw: pytest.fail("连续拒绝后的暂停期内不应再提交")
    result = _run(pool.test_generate("db1", "p", "9:16", 10, FAST))
    assert not result["ok"] and "上游限流" in result["error"] and not pool.used_today("db1")
    assert pool.note_account_throttle("db1", reason) == 52 * 60
    assert pool._meta("db1")["throttle_streak"] == 2
    now[0] += 53 * 60
    assert pool.list_accounts()[0]["group"] not in pool.BLOCKED_GROUPS
    for seconds in (14400, 28800, 28800):
        assert pool.note_account_throttle("db1", reason) == seconds
        now[0] += seconds + 1
    now[0] += g.config.THROTTLE_ACCOUNT_STREAK_RESET_SECONDS
    assert pool.note_account_throttle("db1", reason) == 1800


@pytest.mark.parametrize("name,first,second,expected", [
    ("db1", "710022004", "710022004", 3000),
    ("db1", "HTTP 429", "710022004", 2000),
    ("db1", "710022004", "710022002", 2000),
    ("db1", "710022004", "17100220040", 2000),
    ("acc1", "710022004", "710022004", 2000),
])
def test_extra_backoff_requires_consecutive_doubao_rejections(tmp_path, monkeypatch, name, first, second, expected):
    b, pool = _pool(tmp_path, monkeypatch)
    now = g.time.time()
    monkeypatch.setattr(g.config, "THROTTLE_ACCOUNT_COOLDOWN_SECONDS", 1000)
    monkeypatch.setattr(g.config, "THROTTLE_ACCOUNT_COOLDOWN_MAX_SECONDS", 3000)
    assert pool.note_account_throttle(name, first) == 1000
    monkeypatch.setattr(b.time, "time", lambda: now + 1100)
    assert pool.note_account_throttle(name, second) == expected


def test_classify_rejection_and_notification():
    from dola_pool.scheduling.browser_pool import classify_upstream_failure as classify
    assert classify("2191 提交失败: 710022004: rate limited") == "transient"
    assert classify("17100220040") == "other"
    assert not ratio_note("手机弹出微信收款横幅通知", "9:16")
    assert ratio_note("横幅构图，手机弹出横幅通知", "9:16")
    assert g.doubao_video._offer_ratio_matches("手机弹出横幅通知，比例 9:16", "9:16")
    assert not g.doubao_video._offer_ratio_matches("横幅构图，比例 9:16", "9:16")


def sample(name, success):
    r = dict(expected=4, agent="普通助手", tool="", has_video=False, binding="pending")
    if success:
        r.update(agent="Agent-Creation", tool="image_to_video", has_video=True,
                 model="Seedance 2.0 Fast", binding="verified")
    return dict(status="completed" if success else "failed",
                attempt_history=json.dumps([dict(account=name, doubao_receipt=r)]))


def test_prefer_three_verified_over_two_misses_without_starving_new_account(tmp_path, monkeypatch):
    _, pool = _pool(tmp_path, monkeypatch, dola=())
    stats = receipts.route_stats([sample("db1", False)]*2 + [sample("db2", True)]*3)

    async def generate(name, *args, **kwargs):
        return {"local_path": "v.mp4", "account": name}

    pool._generate_effective = generate
    def pick(images, routes):
        return _run(pool.generate_video("分镜", "9:16", 11, FAST, reference_image_paths=images,
                                        fast_routes=routes))["account"]
    pool._claim("db2", 1)
    assert pick(["a"], stats) == "db2"
    assert pick(["a"], {"db2": stats["db2"]}) == "db1"
    assert pick([], stats) == "db1"
    pool._conn.execute("UPDATE accounts_meta SET preferred=1 WHERE name='db1'")
    assert pick(["a"], stats) == "db1"


@pytest.mark.parametrize("split", [False, True])
def test_generic_sparse_parent_and_matching_child_across_polls(tmp_path, monkeypatch, split):
    start = STARTED.replace("已开始制作", "已开始生成").replace("4 张", "5 张").replace("14 秒", "15 秒")
    end = FINISHED.replace("已按", "已按照").replace("4 张", "5 张").replace("14 秒", "15 秒")
    main, child = generic_receipts(start=start, finish=end)
    offer = chain(bot(10, OFFER.replace("4 张", "5 张").replace("11 秒", "15 秒")))
    dp = Flow([offer, offer, main, chain()] if split else [offer, offer, main],
              [chain(), child] if split else [child])
    result = run(dp, tmp_path, monkeypatch, duration=15, count=5)
    assert not result["validation_error"] and result["doubao_receipt"]["binding"] == "unknown"
    assert dp.submits == 1 and dp.replies == ["确认生成"] and len(dp.downloaded) == 1


@pytest.mark.parametrize("issue", ["different_thread", "subset", "replaced", "task", "unconfirmed",
                                  "wrong_duration", "wrong_ratio", "wrong_direction", "parent_denies"])
def test_cross_poll_success_must_not_mask_conflicts(tmp_path, monkeypatch, issue):
    main, good = generic_receipts()
    later, card = generic_receipts()
    if issue == "different_thread":
        main["messages"][0]["content_block"][0]["content"]["complex_task_block"]["thread_id"] = "other"
        later = chain(parent())
    elif issue == "subset":
        later, _ = generic_receipts(start=STARTED.replace("4 张", "3 张"))
    elif issue == "replaced":
        _, card = generic_receipts(finish=FINISHED + "已替换参考图。")
    elif issue == "task":
        _, card = generic_receipts(task_id="other")
    elif issue == "wrong_duration":
        _, card = generic_receipts(finish=FINISHED.replace("14 秒", "12 秒"))
    elif issue == "wrong_ratio":
        later, _ = generic_receipts(start=STARTED.replace("9:16", "16:9"))
    elif issue == "wrong_direction":
        _, card = generic_receipts(finish=FINISHED.replace("竖屏", "横屏"))
    elif issue == "parent_denies":
        later, _ = generic_receipts(start="尚未按顺序绑定全部4张参考图。")
    else:
        _, card = generic_receipts(finish="尚未按4张参考图生成视频。")
    offer = chain(bot(10, OFFER.replace("11 秒", "14 秒")))
    dp = Flow([offer, offer, main, later, main], [chain(), card, good])
    result = run(dp, tmp_path, monkeypatch, duration=14)
    assert "待核验" in result["validation_error"]
    assert result["doubao_receipt"]["binding_reason"]
    assert dp.submits == 1 and len(dp.downloaded) == 1


@pytest.mark.parametrize("last", [TimeoutError(), chain(dict(parent(), conversation_id="another"))])
def test_successful_early_check_cannot_mask_final_read_failure(tmp_path, monkeypatch, last):
    main, child = generic_receipts()
    offer = chain(bot(10, OFFER.replace("11 秒", "14 秒")))
    dp = Flow([offer, offer] + [main] * 5 + [last], [child])
    result = run(dp, tmp_path, monkeypatch, duration=14)
    assert "待核验" in result["validation_error"] and dp.submits == 1
    assert result["doubao_receipt"]["binding_reason"] in ("different_target", "recheck_failed")


def test_generic_video_cannot_change_creation_between_checks(tmp_path, monkeypatch):
    main, child = generic_receipts()
    _, other = generic_receipts(task_id="456")
    block = other["messages"][0]["content_block"][0]["content"]
    block["rich_media_layout_block"]["media"][0]["creation"]["id"] = "456"
    offer = chain(bot(10, OFFER.replace("11 秒", "14 秒")))
    dp = Flow([offer, offer, main], [child, other, child])
    result = run(dp, tmp_path, monkeypatch, duration=14)
    assert "待核验" in result["validation_error"] and dp.submits == 1


def test_slow_query_reports_only_stage_and_time(monkeypatch):
    ticks = iter([1, 8, 8, 23.5])
    monkeypatch.setattr(g, "monotonic", lambda: next(ticks))
    events = []
    for name in ("提交请求", "查询原会话"):
        with g._timed_request(name, lambda _, **kw: events.append(kw)):
            pass
    assert len(events) == 1 and "查询原会话耗时 15.5 秒" in str(events)


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("late_video", [False, True])
def test_code_less_tool_failure_needs_confirmation(tmp_path, monkeypatch, resume, late_video):
    card = chain(bot(17, "我暂时无法生成你要求的内容，请尝试输入其他要求。",
                     tools=[dict(status=5, tool_name="image_to_video", failure_reason="tool_failed")]))
    offer = chain(bot(10, OFFER))
    dp = Flow([chain(parent())] if resume else [offer, offer, chain(parent())],
              [card, chain(bound_video()) if late_video else card])
    if resume:
        res = recover(dp, tmp_path, monkeypatch)
        assert bool(res["local_path"]) == late_video
        assert res["final"] != late_video
    elif late_video:
        assert run(dp, tmp_path, monkeypatch)["local_path"]
    else:
        with pytest.raises(UpstreamReplyError) as e:
            run(dp, tmp_path, monkeypatch)
        assert not e.value.allow_account_retry and "tool_failed" in str(e.value.upstream_error)
    assert len(dp.thread_reads) == 2
    assert dp.submits == int(not resume) and dp.replies == ([] if resume else ["确认生成"])


def test_recovery_checks_late_handoff_read_only(tmp_path, monkeypatch):
    dp = Flow([chain(bot(10, CAPABILITY, agent="豆包")), chain(parent())], [chain(bound_video())])
    result = recover(dp, tmp_path, monkeypatch)
    assert result["local_path"] and not dp.replies and not dp.submits


@pytest.mark.parametrize("case", ["new_task", "new_reply", "parallel_tool"])
def test_changed_or_incomplete_failure_is_not_final(tmp_path, monkeypatch, case):
    def failure(key):
        return chain(bot(17, "生成失败", tools=[dict(status=5, task_id=key, tool_name="video_generation")]))

    if case == "new_reply":
        dp = Flow([chain(bot(i, CAPABILITY, agent="豆包")) for i in (10, 11)], [])
    elif case == "parallel_tool":
        active = chain(bot(18, tools=[dict(status=2, tool_name="image_to_video")]))
        other = dict(parent(thread="second"), message_id="m14", index_in_conv=14)
        dp = Flow([chain(parent(), other)], [active, failure("a")] * 2)
    else:
        dp = Flow([chain(parent())], [failure("a"), failure("b")])
    result = recover(dp, tmp_path, monkeypatch)
    assert result["status"] == "pending" and not result["final"] and not dp.replies and not dp.submits


def test_confirmed_throttle_keeps_conversation_and_never_retries(tmp_path, monkeypatch):
    _, pool = _pool(tmp_path, monkeypatch)
    dp = Flow([], [])
    dp.submit_chat_completion = lambda *a, **kw: SimpleNamespace(
        conversation_id="conv1", error_code=710022004, error="rate limited secret")
    saved = []

    async def generate(name, *a, **kw):
        return run(dp, tmp_path, monkeypatch, on_conversation_id=lambda _, conv, __: saved.append(conv))

    pool._generate_effective = generate
    with pytest.raises(TimeoutError) as e:
        _run(pool.generate_video("p", "9:16", 11, FAST, max_attempts=2))
    assert saved == ["conv1"] and "secret" not in str(e.value)
    assert upstream_error.failure_fields(e.value)["failure_code"] == "710022004"
    assert pool._meta("db1")["throttle_streak"] == 1 and not pool.used_today("db1")


@pytest.mark.parametrize("scope", ["account", "egress"])
def test_fixed_account_respects_active_pause(tmp_path, monkeypatch, scope):
    _, pool = _pool(tmp_path, monkeypatch)
    monkeypatch.setattr(g.config, "EGRESS_THROTTLE_MIN_ACCOUNTS", 1)
    monkeypatch.setattr(g.config, "EGRESS_THROTTLE_SECONDS", 60)
    if scope == "account":
        pool.note_account_throttle("db1", "710022004")
    else:
        pool.note_egress_throttle("db2", "710022004")
        pool.clear_egress_throttle("acc1")
        pool.clear_egress_throttle("db1")
    pool._generate_effective = lambda *a, **kw: pytest.fail("限流中不应提交")
    result = _run(pool.test_generate("db1", "p", "9:16", 11, FAST))
    assert not result["ok"] and "上游限流" in result["error"] and not pool.used_today("db1")


def test_reload_stats_after_queue_and_check_pause_after_probe(tmp_path, monkeypatch):
    _, pool = _pool(tmp_path, monkeypatch, dola=())
    checked = []

    def stats():
        assert pool.semaphore.active == 1
        return {"db2": dict(samples=3, verified_creator=3, delivered=3)}

    async def probe(name, **kw):
        checked.append(name)
        if name == "db2":
            pool.note_account_throttle(name, "710022004")
        return {"ok": True}

    async def generate(name, *args, **kwargs):
        return {"local_path": "video.mp4", "account": name}

    pool.probe_hello_async = probe
    pool._generate_effective = generate
    res = _run(pool.generate_video("p", "9:16", 11, FAST, reference_image_paths=["a"], fast_routes=stats))
    assert checked == ["db2", "db1"] and res["account"] == "db1"


def test_fast_failure_stages_are_scoped_and_do_not_change_status(tmp_path, monkeypatch):
    from test_auto_recover import _server
    from dola_pool.dialogue.generation_errors import WorkVideoMismatchError
    server = _server(tmp_path, monkeypatch, None)
    monkeypatch.setattr(server, "_auth", lambda _: {"api_key_hash": None})

    def query(**kwargs):
        server.store.update("video_t1", **kwargs)
        result = _run(server.get_video("video_t1"))
        assert result.status == "failed" and result.reference_binding is None
        assert "conv1" not in result.model_dump_json()
        return result.failure_stage

    attempt = dict(account="acc1", conversation_id="conv1", doubao_receipt={"agent": "普通助手"})
    assert query(model=FAST, execution_mode="chat", error="视频创作智能体未接管",
                 attempt_history=json.dumps([attempt])) == "acceptance_unconfirmed"
    assert query(recover_state="watching") == "recovering"
    assert query(recover_state="gave_up", conversation_id="other") is None
    assert query(error="【提交受限】", failure_code="710022004") == "rate_limited"
    assert query(error="上游生成失败", failure_code=None, conversation_id="conv1",
                 upstream_error=json.dumps({"ai_creation_tool_list": [{"status": 5}]})) == "generation_failed"
    attempt["doubao_receipt"] = {"has_video": True, "binding": "unknown"}
    reason = "参考图绑定待核验：缺少全部 5 张原图的绑定凭据"
    assert query(attempt_history=json.dumps([attempt]), validation_status="failed",
                 validation_error=reason, upstream_error=None) == "binding_review"
    assert WorkVideoMismatchError(reason, {}).category == "成片待核验"
    assert query(validation_error=reason + "; 时长不符") == "delivery_validation"
    assert query(execution_mode="work") is None


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("source,text", [
    ("parent", "未使用上传的参考图。"), ("child", "我没有使用参考图。"),
    ("child", "上传的参考图没有被用于生成视频。"),
])
def test_denial_between_two_matching_receipts_blocks_delivery(tmp_path, monkeypatch, resume, source, text):
    main, child = generic_receipts()
    other, changed = generic_receipts(**{"start" if source == "parent" else "finish": text})
    offer = chain(bot(10, OFFER.replace("11 秒", "14 秒")))
    main["messages"].insert(0, attached(*(f"ref{i}" for i in range(4))))
    dp = Flow(([] if resume else [offer, offer]) + [main, other, main], [child, changed, child])
    if resume:
        watch = g.doubao_threads.Delegation()
        watch.confirmed = True
        watch.receipt.restore({"submitted_count": 4})
        result = recover(dp, tmp_path, monkeypatch, duration=14, ratio="9:16", reference_count=4, delegation=watch)
    else:
        result = run(dp, tmp_path, monkeypatch, duration=14)
    assert result["validation_error"] and result["local_path"]
    assert result["doubao_receipt"]["binding"] == "mismatch"
    assert dp.submits == int(not resume) and len(dp.downloaded) == 1
    assert dp.replies == ([] if resume else ["确认生成"])
    # 恢复后只返回完整且正常的父子卡，先前否认也不能被清除。
    restored = g.doubao_threads.Delegation()
    restored.confirmed = True
    restored.receipt.restore(result["doubao_receipt"])
    retry = Flow([main], [child])
    again = recover(retry, tmp_path, monkeypatch, duration=14, ratio="9:16", reference_count=4, delegation=restored)
    assert again["validation_error"] and again["doubao_receipt"]["binding"] == "mismatch"
    assert not retry.submits and not retry.replies


@pytest.mark.parametrize("text", ["如果未使用参考图，请停止。", "未使用参考图之外的任何素材。", "没有使用参考图里的文字。"])
def test_conditional_or_exclusion_is_not_a_denial(text):
    assert not g.reference_failure(text)


@pytest.mark.parametrize("established", [False, True])
@pytest.mark.parametrize("payload,code", [
    ({"error_msg": "当前服务访问频繁，请稍后重试 secret"}, None),
    ({"error_msg": "710022004: rate limited secret"}, "710022004"),
    ({"error_code": 710022004}, "710022004"),
])
def test_sse_throttle_without_one_field_stops_at_first_submission(
        tmp_path, monkeypatch, capsys, payload, code, established):
    from protocol import dola_pure_api as dp_api
    monkeypatch.setattr(dp_api, "SITE", "doubao")
    _, pool = _pool(tmp_path, monkeypatch, dola=())
    dp, saved = Flow([], []), []
    def submit(*a, **kw):
        dp.submits += 1
        lines = ['event: SSE_ACK', 'data: {"ack_client_meta":{"conversation_id":"conv1"}}', ''] if established else []
        lines += ["event: STREAM_ERROR", "data: " + json.dumps(payload), ""]
        response = SimpleNamespace(iter_lines=lambda **kw: iter(lines))
        conv, error, number, events = dp_api.parse_sse(response, 5)
        result = dp_api.submit_result_from_events(events, conversation_id=conv)
        assert result.error_code == number and result.error == error
        if "error_code" in payload:
            assert number == str(payload["error_code"])
        return result
    dp.submit_chat_completion = submit

    async def generate(name, *a, **kw):
        return run(dp, tmp_path, monkeypatch, on_conversation_id=lambda _, conv, __: saved.append(conv))

    pool._generate_effective = generate
    with pytest.raises(TimeoutError if established else UpstreamReplyError) as e:
        _run(pool.generate_video("p", "9:16", 11, FAST, max_attempts=2))
    assert upstream_error.failure_fields(e.value)["failure_code"] == code
    assert saved == (["conv1"] if established else []) and dp.submits == 1
    assert pool._meta("db1")["throttle_streak"] == 1 and not pool.used_today("db1")
    assert "secret" not in str(e.value) + capsys.readouterr().out


def test_earlier_rate_limit_frame_survives_later_message_on_confirmation(tmp_path, monkeypatch):
    offer = chain(bot(10, OFFER))
    dp = Flow([offer], [])
    submit = dp.submit_chat_completion
    confirmations = []
    def respond(*a, **kw):
        if not kw.get("conversation_id"):
            return submit(*a, **kw)
        confirmations.append(kw["conversation_id"])
        return SimpleNamespace(conversation_id="conv1", error="another error secret", error_code=1,
                               events=[{"data": {"error_code": 710022004}}, {"data": {"error_code": 1}}])
    dp.submit_chat_completion = respond
    with pytest.raises(UpstreamReplyError) as e:
        run(dp, tmp_path, monkeypatch)
    assert e.value.reply_throttled and not e.value.allow_account_retry
    assert upstream_error.failure_fields(e.value)["failure_code"] == "710022004"
    assert dp.submits == 1 and confirmations == ["conv1"] and "secret" not in str(e.value)
