"""只用隔离的内存任务库，测试面板评估不需真实会话、账号或材料。"""
import json
import sqlite3

import pytest

from dola_pool.generation.doubao_receipts import FAST_ID
from dola_pool.scheduling.delivery_metrics import evaluate
from dola_pool.tasks.store import TaskStore

NOW = 1800000000
DAY = 86400
PRIVATE = "not-for-metrics"
TRANSFER = "参考图上传失败（第1张）: transfer SSLError(SSLEOFError)"


@pytest.fixture
def db():
    conn = TaskStore(":memory:")._conn
    try:
        yield conn
    finally:
        conn.close()


def attempt(binding="verified", **extra):
    row = dict(account=PRIVATE, conversation_id=PRIVATE, doubao_receipt=dict(binding=binding))
    row.update(extra)
    return row


def add(db, key, *history, **changes):
    history = history or [attempt()]
    row = dict(id="video_" + str(key), model=FAST_ID, execution_mode="chat", task_type="video",
               reference_count=2, status="completed", validation_status="passed", finished_at=NOW,
               account=PRIVATE, conversation_id=PRIVATE, prompt=PRIVATE, api_key_name=PRIVATE,
               attempt=len(history), attempt_history=json.dumps(history))
    row.update(changes)
    db.execute(f"INSERT INTO tasks ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
               tuple(row.values()))


def fail(db, key, *history, **changes):
    changes.setdefault("validation_status", "")
    add(db, key, *history, status="failed", **changes)


def test_pending_and_empty_are_distinct_from_no_success(db):
    add(db, "queued", status="queued", finished_at=None)
    add(db, "active", status="processing", finished_at=NOW - DAY)
    fail(db, "watch", recover_state="watching", finished_at=NOW - 10 * DAY)
    add(db, "both", status="processing", recover_state="watching")
    for i, excluded in enumerate([
        dict(model="other"), dict(reference_count=0), dict(task_type="image"), dict(execution_mode="work"),
        dict(id="test_video_1"), dict(id="videoXtest"), dict(finished_at=NOW + 1), dict(finished_at=None),
        dict(finished_at=NOW - 7 * DAY), dict(status="cancelled"),
    ]):
        add(db, i, **excluded)
    value = evaluate(db, NOW)
    assert value["processing"] == value["watching"] == 2
    for window in value["windows"].values():
        assert window["orders"] == window["terminal"] == window["attempts"] == 0
        assert window["coverage_rate"] is window["success_rate"] is window["first_pass_rate"] is None
        assert window["observed_first"] is window["observed_last"] is None
    fail(db, "failed", error=PRIVATE)
    latest = evaluate(db, NOW)["windows"]["24h"]
    assert latest["success_rate"] == latest["first_pass_rate"] == 0


def test_rolling_windows_use_completion_time_across_pages_read_only(db):
    for n in range(90):
        add(db, n, created_at=NOW - 9 * DAY, finished_at=NOW - n)
    add(db, "yesterday", finished_at=NOW - DAY)
    fail(db, "earlier", finished_at=NOW - 2 * DAY)
    add(db, "retained", finished_at=NOW - 7 * DAY + 1)
    db.commit()
    db.execute("PRAGMA query_only=ON")
    db.row_factory = None
    columns = set()

    def observe(action, table, column, *_):
        if action == sqlite3.SQLITE_READ:
            columns.add((table, column))
        return sqlite3.SQLITE_OK

    db.set_authorizer(observe)
    data = evaluate(db, NOW)
    assert not db.in_transaction and db.row_factory is None
    assert ("tasks", "attempt_history") in columns
    assert not {c for _, c in columns} & {"prompt", "api_key_hash", "api_key_name", "video_url", "reference_images"}
    recent, prev, week = (data["windows"][name] for name in ("24h", "prev24h", "7d"))
    assert recent["terminal"] == 90 and prev["terminal"] == 1 and week["terminal"] == 93
    assert prev["end"] == recent["start"] == prev["observed_last"]
    assert week["observed_first"] == NOW - 7 * DAY + 1
    assert recent["observed_last"] == NOW
    assert week["first_pass_rate"] == week["success_rate"] == 92 / 93
    assert week["coverage_rate"] == 1


def test_first_pass_requires_valid_identity_and_no_prior_recovery_or_retry(db):
    add(db, "straight")
    add(db, "new_request", retry_of=PRIVATE)
    add(db, "manual_recovery", recovered_at=NOW - 10)
    add(db, "automatic_recovery", recover_state="recovered")
    add(db, "changed", attempt(), attempt("unknown"))
    add(db, "failed_validation", validation_status="failed")
    add(db, "missing_validation", validation_status=None)
    add(db, "wrong_account", account="someone-else")
    add(db, "wrong_conversation", conversation_id="changed")
    add(db, "wrong_count", attempt=2)
    add(db, "corrupt", attempt_history="{bad")
    v = evaluate(db, NOW)["windows"]["24h"]
    assert v["success"] == 9 and v["recovered"] == 2
    assert v["orders"] == v["attempts"] == 11
    assert v["first_pass"] == 1 and v["first_pass_rate"] == 1 / 11
    assert v["covered"] == 7 and v["coverage_rate"] == 7 / 11
    assert v["binding"]["missing"] == 3 and v["delivered_binding"]["missing"] == 3


def test_counts_uploads_once_per_attempt_and_once_per_order(db):
    def upload(error=TRANSFER, **changes):
        return dict(account=PRIVATE, outcome="failed", error=error, **changes)

    legacy = ("参考图上传失败（test）: HTTPSConnectionPool(host='files.invalid', port=443): "
              "Max retries exceeded with url: /upload/v1/test (Caused by SSLError(SSLEOFError(8,")
    add(db, "second", upload(), upload(legacy), attempt("unknown"))
    fail(db, "later", upload(), conversation_id=None)
    fail(db, "other", upload(TRANSFER.replace("transfer", "commit")), conversation_id=None)
    fail(db, "submitted", upload(requests=[dict(stage="视频提交")]), conversation_id=None)
    fail(db, "changed", upload(), account="different", conversation_id=None)
    add(db, "impossible", upload(), conversation_id=None)
    v = evaluate(db, NOW)["windows"]["24h"]
    assert v["upload_eof"] == 3 and v["upload_eof_orders"] == 2
    assert v["attempts"] == 8 and v["orders"] == 6


def test_authorization_and_handoff_are_terminal_only_and_never_disclose_content(db):
    def trial(key, kind):
        note = dict(confirmation_block="permission_or_payment", review=dict(kind=kind, text=PRIVATE))
        receipt = dict(binding="pending", trial=note)
        fail(db, key, attempt(doubao_receipt=receipt, doubao_strategy="dialogue_specs"),
             doubao_chat_plan="dialogue_specs_v3", error="【创作参数未确认】" + PRIVATE)

    trial("unknown", "unknown_card")
    trial("payment", "payment")
    fail(db, "auth", attempt("search"), error="【创作权限未确认】" + PRIVATE)
    fail(db, "handoff", attempt(doubao_receipt=dict(binding="mismatch", agent="Agent-Creation")),
         error="确认回复被普通对话接走" + PRIVATE)
    fail(db, "legacy", attempt(PRIVATE), error="未取得有效回执")
    fail(db, "reference", attempt("pending"), error="【参考图不可用】未取得有效回执")
    fail(db, "validation", attempt("pending"), validation_status="failed", error="视频技能未生效")
    add(db, "late", attempt("unknown"), recover_state="recovered", error="【创作权限未确认】")
    add(db, "success", attempt("verified"), error="未取得有效回执")
    result = evaluate(db, NOW)
    assert PRIVATE not in json.dumps(result, allow_nan=False)
    v = result["windows"]["24h"]
    assert v["handoff_failed"] == v["authorization_failed"] == 2
    assert v["binding"] == dict(verified=1, unknown=1, mismatch=1, search=1, pending=4, missing=1)
    assert v["delivered_binding"] == dict(verified=1, unknown=1, mismatch=0, search=0, pending=0, missing=0)


def test_single_request_never_assumed_from_one_account(db):
    sent = dict(stage="视频提交", finished_at=NOW-1)
    add(db, "direct", attempt(requests=[sent]))
    add(db, "confirmed", attempt(requests=[sent, dict(stage="视频确认")]))
    add(db, "followup", attempt(requests=[sent, dict(stage="补充确认")]))
    add(db, "unknown")
    add(db, "pending", attempt(requests=[dict(stage="视频提交", pending=True)]))
    add(db, "inconsistent", attempt(requests=[sent], doubao_receipt={"confirmed": True}))
    add(db, "recovered", attempt(requests=[sent]), recover_state="recovered")
    window = evaluate(db, NOW)["windows"]["24h"]
    assert window["one_submit"] == 1 and window["one_submit_rate"] is None
    assert window["first_pass"] == 6 and window["request_unknown"] == 3 and window["followup"] == 2


def test_complete_first_pass_request_history_has_valid_direct_rate(db):
    add(db, "first", attempt(requests=[dict(stage="视频提交", finished_at=NOW)]))
    add(db, "confirmed", attempt(requests=[dict(stage="视频提交"), dict(stage="视频确认")]))
    fail(db, "unrelated")
    window = evaluate(db, NOW)["windows"]["24h"]
    assert window["one_submit_rate"] == 1/3 and not window["request_unknown"]


def test_fixed_baseline_and_bounded_comparison_survive_window_rollover(db):
    cutoff = NOW - 90 * DAY
    boundary = NOW - 30 * DAY
    marker = dict(phase="uploaded", at=boundary + 10, tag="secret-route")
    add(db, "old", finished_at=cutoff - DAY)
    add(db, "before", finished_at=cutoff - DAY + 1, created_at=cutoff - 2 * DAY)
    fail(db, "baseline-end", finished_at=cutoff)
    add(db, "gap", finished_at=boundary, created_at=boundary - DAY)
    add(db, "late", attempt(upload_transport=marker), created_at=boundary)
    add(db, "new", attempt(upload_transport=marker), created_at=boundary + 1, finished_at=boundary + 11)
    add(db, "untagged", created_at=NOW - 10)
    add(db, "invalid", created_at=NOW + 1)
    add(db, "future", created_at=NOW, finished_at=NOW + 1)
    fail(db, "watch", recover_state="watching", created_at=NOW - 3600)
    add(db, "processing", status="processing", created_at=NOW - 3600)
    recent = []
    db.commit()
    db.execute("PRAGMA query_only=ON")
    result = evaluate(db, NOW, comparison_at=cutoff, on_recent=lambda row: recent.append(row["finished_at"]))
    assert result["watching"] == result["processing"] == 1
    assert recent == [NOW, NOW, NOW]
    assert result["windows"]["7d"]["terminal"] == 3
    comparison = result["comparison"]
    before, after = comparison["before"], comparison["after"]
    assert before["start"] == cutoff - DAY and before["end"] == comparison["cutoff"] == cutoff
    assert before["terminal"] == 2 and before["success"] == 1
    assert after["start"] == boundary and after["end"] == NOW
    assert after["terminal"] == after["success"] == 1
    assert after["observed_last"] == boundary + 11
    assert comparison["excluded"] == dict(cross_boundary=1, unmarked=1, invalid_time=1)
    assert "secret-route" not in json.dumps(result, allow_nan=False)


def test_post_cutoff_requires_consistent_transport_evidence(db):
    cutoff = NOW - 1000
    for i, info in enumerate([
        None, {}, "uploaded", dict(phase="unknown"), dict(at=NOW),
        dict(phase="uploaded", at="123"), dict(phase="other", at=NOW),
        dict(phase="uploaded", at=NOW + 1), dict(phase="write", at=NOW - 31),
    ]):
        add(db, i, attempt(upload_transport=info), created_at=NOW - 30)
    for i, extra in enumerate([dict(account="other"), dict(conversation_id="other"),
                               dict(started_at=NOW), dict(finished_at=NOW - 2)]):
        add(db, "bad" + str(i), attempt(upload_transport=dict(at=NOW - 1, phase="unknown"), **extra),
            created_at=NOW - 60)
    add(db, "cross", attempt(upload_transport=dict(at=NOW - 1, phase="uploaded")), created_at=cutoff)
    add(db, "inflight", status="processing", created_at=cutoff + 1)
    result = evaluate(db, NOW, comparison_at=cutoff)
    c = result["comparison"]
    assert c["excluded"] == dict(cross_boundary=1, unmarked=13, invalid_time=0)
    assert c["after"]["start"] == cutoff
    assert result["processing"] == 1
    assert result["windows"]["24h"]["terminal"] == 14
    for w in (c["before"], c["after"]):
        assert w["terminal"] == w["attempts"] == 0
        assert w["success_rate"] is w["first_pass_rate"] is w["one_submit_rate"] is None
        assert w["binding_verified_rate"] is w["binding_verdict_rate"] is None
        assert w["upload_eof_order_rate"] is w["upload_eof_attempt_rate"] is None


def test_post_cutoff_comparison_keeps_all_attempts_and_counts_eof_per_order(db):
    def audit(phase):
        return dict(phase=phase, at=NOW - 10, trial=True, verdict="private-verdict")

    def broken(phase):
        return dict(account=PRIVATE, outcome="failed", error=TRANSFER, upload_transport=audit(phase))

    m = dict(created_at=NOW - 60)
    add(db, "restored", broken("unknown"), broken("handshake"), attempt("unknown"), **m)
    fail(db, "dropped", broken("write"), conversation_id=None, **m)
    add(db, "normal", attempt(upload_transport=audit("uploaded"),
                              requests=[dict(stage="视频提交", finished_at=NOW)]), **m)
    add(db, "conflict", attempt("mismatch", upload_transport=audit("uploaded"),
                                requests=[dict(stage="视频确认")]), **m)
    result = evaluate(db, NOW, comparison_at=NOW - DAY)
    w = result["comparison"]["after"]
    assert w["terminal"] == 4 and w["attempts"] == 6
    assert w["upload_eof_orders"] == 2 and w["upload_eof_order_rate"] == 2 / 4
    assert w["upload_eof"] == 3 and w["upload_eof_attempt_rate"] == 3 / 6
    assert w["success"] == 3 and w["success_rate"] == 3 / 4
    assert w["first_pass"] == 2 and w["first_pass_rate"] == 2 / 4
    assert w["one_submit"] == 1 and w["one_submit_rate"] == 1 / 4
    assert w["binding_verified_rate"] == 1 / 3 and w["binding_verdict_rate"] == 2 / 3
    assert "private-verdict" not in json.dumps(result, allow_nan=False)


def test_default_comparison_zero_is_different_from_no_sample(db):
    from dola_pool.scheduling.delivery_metrics import BASELINE_END

    fail(db, "baseline", finished_at=BASELINE_END)
    fail(db, "new", dict(account=PRIVATE, outcome="failed",
                         upload_transport=dict(phase="tunnel", at=BASELINE_END + .5)),
         created_at=BASELINE_END + .1, finished_at=BASELINE_END + 1, conversation_id=None)
    c = evaluate(db, BASELINE_END + 1)["comparison"]
    assert c["cutoff"] == 1798317857.868681
    for w in (c["before"], c["after"]):
        assert w["terminal"] == 1 and not w["success"]
        assert w["first_pass_rate"] == w["success_rate"] == 0
        assert w["upload_eof_order_rate"] == w["upload_eof_attempt_rate"] == 0
        assert w["binding_verified_rate"] is w["binding_verdict_rate"] is None
