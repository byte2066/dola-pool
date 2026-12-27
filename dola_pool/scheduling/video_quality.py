"""Fast 带图任务的上传通路信号，只影响派单顺序，不决定能否重发。"""
import re
import sqlite3

from dola_pool.generation import doubao_receipts

WINDOW = 6 * 3600
# 精确限定在上传器产生的网络异常，不能把文件名、素材校验或模型回复当作网络错误。
_NETWORK_ERROR = re.compile(
    r"参考图上传失败（[^）\r\n]+）: (?:SOCKS)?HTTPS?ConnectionPool\([^\r\n]+\): "
    r"(?:Read timed out\b|Max retries exceeded with url: \S+ \(Caused by "
    r"(?:SSLError|ConnectTimeoutError|ProxyError|NewConnectionError|NameResolutionError)\()"
)


_STAGED_NETWORK = re.compile(
    r"参考图上传失败（第[1-9]\d*张）: (?:prepare|apply|transfer|commit|unknown) "
    r"(?:SSLError(?:\(SSLEOFError\))?|ReadTimeout|ConnectTimeout|ConnectionError|ProxyError)"
)
_LEGACY_TRANSFER = re.compile(
    r"参考图上传失败（[^）\r\n]+）: (?:SOCKS)?HTTPSConnectionPool\(host='[\w.-]+', port=443\): "
    r"Max retries exceeded with url: /upload/v1/\S+ \(Caused by SSLError\(SSLEOFError\("
)


def transfer_eof(attempt):
    if not upload_failure(attempt):
        return False
    error = attempt["error"]
    return bool(_LEGACY_TRANSFER.match(error) or error.endswith(": transfer SSLError(SSLEOFError)"))


def _video_requests(attempt):
    requests = attempt.get("requests")
    if isinstance(requests, list):
        for entry in requests:
            if isinstance(entry, dict) and entry.get("stage") in ("视频提交", "视频确认"):
                yield entry


def _uploaded_at(attempt, end):
    # 成片结束可能比其他号的新故障晚数分钟。视频提交开始前，原图已成功上传。
    start = attempt.get("started_at")
    if not isinstance(start, (int, float)) or not 0 < start <= end:
        return 0
    info = attempt.get("upload_transport")
    if isinstance(info, dict) and info.get("phase") == "uploaded":
        at = info.get("at")
        if isinstance(at, (float, int)) and start <= at <= end:
            return at
    for entry in _video_requests(attempt):
        at = entry.get("started_at")
        if entry.get("stage") == "视频提交" and isinstance(at, (int, float)) and start <= at <= end:
            return at
    return start


def upload_failure(attempt):
    """同一次尝试中出现会话、提交意图或生成回执时，不归因为上传失败。"""
    return (isinstance(attempt, dict) and attempt.get("outcome") == "failed"
            and not any(attempt.get(k) for k in ("conversation_id", "submit_intent_at", "doubao_receipt"))
            and not any(_video_requests(attempt))
            and isinstance(attempt.get("error"), str)
            and bool(_NETWORK_ERROR.match(attempt["error"]) or _STAGED_NETWORK.fullmatch(attempt["error"])))


def select_upload_rows(conn, schema="main", *, through=None):
    """派号和只读统计共用现有 tasks_fast_route 索引及最近 200 单的窗口。"""
    if schema not in ("main", "jobs"):
        raise ValueError("unknown task schema")
    cursor = conn.execute(f"""
        SELECT id,model,task_type,execution_mode,reference_count,status,created_at,finished_at,
               recover_state,account,conversation_id,attempt_history,failure_code,error
        FROM {schema}.tasks WHERE model=? AND reference_count>0 AND execution_mode='chat'
          AND task_type='video' AND id GLOB 'video_*' AND status IN ('failed','completed')
          AND COALESCE(recover_state,'')!='watching' AND (? IS NULL OR finished_at<=?)
        ORDER BY created_at DESC, rowid DESC LIMIT 200
    """, (doubao_receipts.FAST_ID, through, through))
    columns = [item[0] for item in cursor.description]
    return [dict(zip(columns, row)) for row in cursor]


def upload_health(rows, now, *, transport=False):
    """每个账号每个任务记一次。按尝试结束时间恢复，不能因别的账号取回成片给前号清零。"""
    failures, last_ok, transfers, uploaded = {}, {}, {}, {}
    for row in rows:
        task = row.get("id")
        end = row.get("finished_at")
        if (not isinstance(task, str) or not task.startswith("video_")
                or row.get("status") not in ("completed", "failed") or row.get("recover_state") == "watching"
                or row.get("task_type") != "video" or row.get("execution_mode") != "chat"
                or row.get("model") != doubao_receipts.FAST_ID or not row.get("reference_count")
                or not isinstance(end, (int, float)) or not now - WINDOW < end <= now):
            continue
        attempts = doubao_receipts.history(row.get("attempt_history"))
        for item in attempts:
            name = item.get("account")
            at = item.get("finished_at")
            if (not isinstance(name, str) or not name or not isinstance(at, (int, float))
                    or not now - WINDOW < at <= end):
                continue
            last = item is attempts[-1]
            if last and any(row.get(k) and row[k] != item.get(k) for k in ("account", "conversation_id")):
                continue
            if upload_failure(item) and not (last and row["status"] == "completed"):
                if transport and transfer_eof(item):
                    transfers[name] = max(at, transfers.get(name, 0))
                by_task = failures.setdefault(name, {})
                by_task[task] = max(at, by_task.get(task, 0))
            elif item.get("conversation_id") and (item.get("doubao_receipt") or
                                                   (last and row["status"] == "completed")):
                # 带图会话在上传完成后才会建立。后续审核失败也不代表上传通路仍有故障。
                last_ok[name] = max(at, last_ok.get(name, 0))
                if transport and (submitted := _uploaded_at(item, at)):
                    uploaded[name] = max(submitted, uploaded.get(name, 0))

    result = {}
    for name, by_task in failures.items():
        recent = [at for at in by_task.values() if at > last_ok.get(name, 0)]
        if not recent:
            continue
        recent.sort(reverse=True)
        signals = dict(upload_failures=len(recent), last_upload_failure=recent[0])
        if len(recent) >= 2:
            signals["previous_upload_failure"] = recent[1]
        signals["upload_penalty"] = upload_priority(signals, now)
        result[name] = signals
    if transport:
        for name, at in uploaded.items():
            result.setdefault(name, {})["last_upload_ok"] = at
        for name, at in transfers.items():
            if at > uploaded.get(name, 0):
                result.setdefault(name, {})["last_transfer_eof"] = at
    return result


def upload_priority(stats, now, created_at=0):
    """排队期间按当前时刻衰减。只保留两笔时间即可判定重建后的同名号是否重复异常。"""
    latest = stats.get("last_upload_failure", 0)
    if not latest or latest < created_at or not now - WINDOW < latest <= now:
        return 0
    previous = stats.get("previous_upload_failure", 0)
    # 单次只观察 15 分钟。重复异常先避开两小时，再降一级，六小时窗口滚动恢复。
    if previous and previous >= created_at and now - WINDOW < previous <= latest:
        return 2 if now - latest < 7200 else 1
    return int(now - latest < 900)


def with_live_transfers(routes, live, now):
    """快照是终态订单。补充本进程最近 15 分钟已结束的上传尝试，不将整单提前判定为失败。"""
    merged = dict(routes or {})
    for name, (field, at) in live.items():
        if now - 900 < at <= now:
            stats = merged.get(name, {})
            merged[name] = {**stats, field: max(at, stats.get(field, 0))}
    return merged


def static_bindings(conn, *, account=None):
    """仅读取与登录记录相符的静态绑定，忽略缺记录、动态、禁用及变更前的历史。"""
    try:
        account_filter = " AND a.account=?" if account is not None else ""
        rows = conn.execute("""
            SELECT a.account,p.id,MAX(e.logged_in_at,e.current_proxy_changed_at,
                                     COALESCE(p.created_at,0),m.created_at)
            FROM account_proxy a JOIN proxies p ON p.id=a.proxy_id
            JOIN account_login_environment e ON e.account=a.account AND e.login_proxy_id=p.id
            JOIN accounts_meta m ON m.name=a.account
            WHERE p.enabled=1 AND p.mode='static' AND e.login_proxy_mode='static'
              AND e.site='doubao' AND e.logged_in_at>0
        """ + account_filter, (account,) if account is not None else ())
        return {name: (key, since) for name, key, since in rows if key and since}
    except sqlite3.OperationalError as exc:
        # 独立测试库或未初始化代理的实例没有关联表。此处不能为了排序执行建表。
        if not str(exc).startswith(("no such table:", "no such column:")):
            raise
        return {}


def shared_upload_priority(routes, bindings, now):
    """同组二进制上传 EOF 只降序。不同账号共同异常延长观察，后续成功上传立即解除。"""
    failures, recovered = {}, {}
    for name, (key, since) in bindings.items():
        stats = routes.get(name, {})
        ok, eof = stats.get("last_upload_ok", 0), stats.get("last_transfer_eof", 0)
        if since <= ok <= now:
            recovered[key] = max(recovered.get(key, 0), ok)
        if since <= eof <= now and now - eof < 7200:
            failures.setdefault(key, []).append(eof)
    penalties = {}
    for key, times in failures.items():
        recent = [at for at in times if at > recovered.get(key, 0)]
        if len(recent) >= 2:
            penalties[key] = 2
        elif recent and now - recent[0] < 900:
            penalties[key] = 1
    return {name: penalties[key] for name, (key, since) in bindings.items()
            if key in penalties and max(failures[key]) >= since}
