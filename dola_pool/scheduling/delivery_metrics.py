"""Fast 带图聊天订单的只读交付统计。一次游标读取同一快照，不跨单关联客户或账号。"""
from __future__ import annotations

import math
import sqlite3

from dola_pool.generation import doubao_receipts as receipts
from dola_pool.scheduling.video_quality import transfer_eof, upload_failure

_DAY = 86400
_PAGE = 32
_BINDINGS = ("verified", "unknown", "mismatch", "search", "pending", "missing")
# 2026-12-27 04:44:17.868681 +08，上次归档的真实订单窗口终点，并非推测的重启时间。
BASELINE_END = 1798317857.868681
_UPLOAD_PHASES = ("uploaded", "unknown", "tunnel", "handshake", "write", "response")


def _window(label, start, end):
    return dict(label=label, start=start, end=end, observed_first=None, observed_last=None,
                orders=0, attempts=0, terminal=0, success=0, first_pass=0, one_submit=0,
                followup=0, request_unknown=0, recovered=0,
                upload_eof=0, upload_eof_orders=0, authorization_failed=0, handoff_failed=0,
                binding=dict.fromkeys(_BINDINGS, 0), delivered_binding=dict.fromkeys(_BINDINGS, 0),
                covered=0)


def _failure(row, receipt, last):
    """对齐 Relay pool_diagnostics.category 的权限和接管两类。其他原因不进入这两个计数。"""
    if row["status"] != "failed":
        return None
    trial = receipt.get("trial") or {}
    if not isinstance(trial, dict):
        return None
    stage = receipts.failure_stage(row)
    if stage == "acceptance_unconfirmed":
        return "handoff_failed"
    if stage not in (None, "plan_blocked", "generation_failed", "pre_submission"):
        return None
    error = str(row["error"] or "")
    if stage == "plan_blocked" or error.startswith(("【创作参数未确认】", "【创作未确认】",
                                                    "【创作权限未确认】", "【上游在等待回复】", "【需要补充信息】")):
        review = trial.get("review")
        if trial.get("confirmation_block") == "permission_or_payment" and isinstance(review, dict):
            if review.get("kind") == "unknown_card":
                return None
            if review.get("kind") in ("sensitive", "payment", "authorization", "downgrade"):
                return "authorization_failed"
        if any(s in error for s in ("图号、张数", "逐图用途", "用图清单数量", "附图顺序")):
            return None
        if any(s in error for s in ("验证或敏感信息", "涉及费用", "创作权限未确认")):
            return "authorization_failed"
        return None
    if stage or upload_failure(last) or error.startswith((
        "【本地排队超时】", "【上游·限流】", "【提交受限】", "【确认请求受限】", "【上游·版权/侵权】",
        "【内容拒绝】", "【上游拒绝生成】", "【上游·内容审核】", "【上游·参考图问题】", "【参考图不可用】",
    )):
        return None
    if any(s in error for s in ("未取得有效回执", "被普通对话接走", "视频技能未生效")):
        return "handoff_failed"
    return None


def _evidence(row):
    # 与 Relay 的首次交付规则一致。末次账号或会话不匹配时，不继承尝试记录中的绑定证据。
    history = receipts.history(row["attempt_history"])
    row["attempt_history"] = history
    last = receipts.latest_attempt(row)
    receipt = receipts.latest(row)
    success = row["status"] == "completed" and row["validation_status"] == "passed"
    recovered = success and (row["recover_state"] == "recovered" or bool(row["recovered_at"]))
    covered = bool(last) and len(history) == row["attempt"]
    first_pass = success and covered and len(history) == 1 and not recovered and not row["retry_of"]
    # 单账号首次交付可能包含第二次确认。只有唯一且已结束的提交请求能证明一次直出。
    events = last.get("requests") if first_pass else None
    requests = events if isinstance(events, list) else []
    followup = any(isinstance(e, dict) and e.get("stage") in ("视频确认", "补充确认")
                   for e in requests)
    one_submit = (len(requests) == 1 and isinstance(requests[0], dict)
                  and requests[0].get("stage") == "视频提交" and not requests[0].get("pending")
                  and bool(requests[0].get("finished_at")) and not requests[0].get("exception")
                  and not requests[0].get("errors") and not requests[0].get("parse_failed")
                  and not receipt.get("confirmed"))
    # 仅统计明确的二进制传输 EOF。一次订单可有多次，最终可能在另一尝试成功。
    eof = sum(transfer_eof(item) for i, item in enumerate(history, 1)
              if i < len(history) or (last and not success))
    counts = dict(attempts=len(history), covered=covered, success=success, first_pass=first_pass,
                  one_submit=one_submit, followup=followup, request_unknown=first_pass and not (one_submit or followup),
                  recovered=recovered, upload_eof=eof, upload_eof_orders=bool(eof))
    binding = receipt.get("binding")
    if binding not in _BINDINGS:
        binding = "missing"
    return counts, binding, _failure(row, receipt, last)


def _record(window, at, counts, binding, failure):
    window["orders"] += 1
    window["terminal"] += 1
    window["observed_first"] = min(window["observed_first"] or at, at)
    window["observed_last"] = max(window["observed_last"] or at, at)
    for name, value in counts.items():
        window[name] += value
    window["binding"][binding] += 1
    if counts["success"]:
        window["delivered_binding"][binding] += 1
    if failure:
        window[failure] += 1


def _has_upload_audit(row):
    """真实尝试的审计才可入组。只要有一轮符合，整单所有尝试都计入分母。"""
    history = row["attempt_history"]
    for i, item in enumerate(history, 1):
        info = item.get("upload_transport")
        if not isinstance(info, dict) or info.get("phase") not in _UPLOAD_PHASES:
            continue
        if i == len(history) and not receipts.latest_attempt(row):
            continue
        start = item.get("started_at", row["created_at"])
        end = item.get("finished_at", row["finished_at"])
        at = info.get("at")
        if (all(type(t) in (int, float) for t in (start, at, end))
                and row["created_at"] <= start <= at <= end <= row["finished_at"]):
            return True
    return False


def _compare(comparison, row, evidence, build):
    before, after = comparison["before"], comparison["after"]
    at, created = row["finished_at"], row["created_at"]
    if before["start"] < at <= before["end"]:
        _record(before, at, *evidence)
    elif after["start"] < at <= after["end"]:
        excluded = comparison["excluded"]
        if not isinstance(created, (float, int)) or not 0 < created <= at:
            excluded["invalid_time"] += 1
        elif created <= after["start"]:
            excluded["cross_boundary"] += 1
        else:
            # 本版按派号时的启动指纹认定。无上传记录的早期失败也纳入，混合版本订单不冒充本版。
            if build and evidence[0]["covered"] and all(
                    item.get("video_build") == build for item in row["attempt_history"]):
                _record(comparison["current_build"], at, *evidence)
            if _has_upload_audit(row):
                _record(after, at, *evidence)
            else:
                excluded["unmarked"] += 1


def _comparison_rates(window):
    success = window["success"]
    delivered = window["delivered_binding"]
    verdicts = delivered["verified"] + delivered["mismatch"] + delivered["search"]
    window.update(
        upload_eof_order_rate=window["upload_eof_orders"] / window["terminal"] if window["terminal"] else None,
        upload_eof_attempt_rate=window["upload_eof"] / window["attempts"] if window["attempts"] else None,
        binding_verified_rate=delivered["verified"] / success if success else None,
        binding_verdict_rate=verdicts / success if success else None,
    )


def evaluate(conn: sqlite3.Connection, now: float, *, on_recent=None, comparison_at=BASELINE_END, build=None) -> dict:
    """(start, end] 按完成时间统计正式订单。进行中和原会话查询中是当前快照，不入任一分母。

    每单计入所有符合的窗口。attempts 为实际留存的尝试数，covered 为末次匹配且尝试数齐全的订单数。
    对比沿用归档的 24 小时窗口。后组仅计分界后创建且有上传审计的终态，最多近 30 天。
    比率为 0 到 1，分母为零时为 None。输出仅含固定字段、统计数与窗口时间。
    """
    if not math.isfinite(now) or not math.isfinite(comparison_at):
        raise ValueError("统计时间须为有限时间戳")
    windows = {
        "24h": _window("近 24 小时", now - _DAY, now),
        "prev24h": _window("前 24 小时", now - 2 * _DAY, now - _DAY),
        "7d": _window("近 7 天", now - 7 * _DAY, now),
    }
    before = _window("基线 24 小时", comparison_at - _DAY, comparison_at)
    after = _window("新增有上传审计的订单", max(comparison_at, now - 30 * _DAY), now)
    comparison = dict(cutoff=comparison_at, before=before, after=after,
                      excluded=dict(invalid_time=0, cross_boundary=0, unmarked=0))
    cohorts = [before, after]
    if build:
        comparison["current_build"] = _window("当前版本全部尝试", after["start"], now)
        cohorts.append(comparison["current_build"])
    result = dict(as_of=now, processing=0, watching=0, windows=windows, comparison=comparison)
    # 基线即使早于 7 天仍需统计。两个时间区间中间的历史不读回 Python。
    rolling_start = min(windows["7d"]["start"], after["start"])
    cur = conn.execute("""
        SELECT status, recover_state, created_at, finished_at, validation_status, recovered_at, retry_of,
               attempt, attempt_history, account, conversation_id, model, execution_mode,
               doubao_chat_plan, failure_code, upstream_error, error, doubao_download_vid
        FROM tasks WHERE model=? AND task_type='video' AND execution_mode='chat'
          AND reference_count>0 AND id GLOB 'video_*'
          AND (status IN ('queued','processing') OR recover_state='watching'
               OR (status IN ('failed','completed') AND finished_at>0 AND finished_at<=?
                   AND (finished_at>? OR (finished_at>? AND finished_at<=?))))
    """, (receipts.FAST_ID, now, rolling_start, before["start"], before["end"]))
    columns = [c[0] for c in cur.description]
    while batch := cur.fetchmany(_PAGE):
        for values in batch:
            row = dict(zip(columns, values))
            if row["recover_state"] == "watching":
                result["watching"] += 1
            elif row["status"] in ("queued", "processing"):
                result["processing"] += 1
            else:
                at = row["finished_at"]
                evidence = _evidence(row)
                _compare(comparison, row, evidence, build)
                if on_recent is not None and windows["24h"]["start"] < at:
                    on_recent(row)
                for window in windows.values():
                    if window["start"] < at <= window["end"]:
                        _record(window, at, *evidence)
    for window in cohorts:
        _comparison_rates(window)
    for window in (*windows.values(), *cohorts):
        n = window["terminal"]
        for count, rate in (("success", "success_rate"), ("first_pass", "first_pass_rate"), ("covered", "coverage_rate"),
                            ("one_submit", "one_submit_rate")):
            window[rate] = window[count] / n if n else None
        if window["request_unknown"]:
            # 缺请求审计的早期订单不能算作确认过，也不能让未知值显示成零成功率。
            window["one_submit_rate"] = None
    return result
