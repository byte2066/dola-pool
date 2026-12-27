"""Admin-only diagnostics for Doubao generation attempts. Does not make routing decisions."""
from __future__ import annotations

import ipaddress
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import ContextVar
from threading import BoundedSemaphore

import requests

import config
from dola_pool.dialogue import doubao_plan
from dola_pool.generation import video_trace
from dola_pool.network.account_transport import redact_error


# asyncio.to_thread copies the current context. A timed-out worker keeps its original
# attempt, never the next account's. Only the existing task writer persists history.
_current = ContextVar("doubao_request_attempt", default=None)
_probes = ThreadPoolExecutor(max_workers=6, thread_name_prefix="exit-audit")
_slots = BoundedSemaphore(6)


@asynccontextmanager
async def task_scope():
    token = _current.set(None)
    try:
        with video_trace.scope():
            yield
    finally:
        _current.reset(token)


def bind(attempt):
    _current.set(attempt)


def _probe(proxy):
    # Separate, empty client. No user cookies, headers, prompt or account identifier.
    with requests.Session() as client:
        client.trust_env = False
        if proxy:
            client.proxies.update({"http": proxy, "https": proxy})
        with client.get("https://api64.ipify.org", allow_redirects=False,
                        timeout=(1.5, 1.5), stream=True) as response:
            if response.status_code != 200:
                return None
            raw = response.raw.read(65)
            if len(raw) > 64 or b"%" in raw:
                return None
            address = ipaddress.ip_address(raw.decode("ascii").strip())
            if address.is_global and not address.is_multicast:
                return str(address)
    return None


def _start_probe(session, entry):
    # Use exactly the route resolved for this generation. Never look up a new
    # binding, fill from a previous measurement, or try direct after proxy failure.
    proxies = getattr(session, "proxies", None)
    if not isinstance(proxies, dict) or getattr(session, "trust_env", True):
        return None
    proxy = proxies.get("https")
    if proxies and not proxy:
        return None
    entry["route"] = "proxy" if proxy else "direct"
    if not config.DOUBAO_EXIT_PROBE:
        entry["probe"] = "disabled"
        return None
    if not _slots.acquire(blocking=False):
        entry["probe"] = "busy"
        return None
    try:
        future = _probes.submit(_probe, proxy)
    except Exception:
        _slots.release()
        raise
    future.add_done_callback(lambda _: _slots.release())
    return future


def message(value):
    """Only error text. Never serialize response objects, raw frames or HTTP bodies."""
    if not isinstance(value, str):
        return ""
    text = value[:4096]
    if re.search(r"(?i)(?:bearer\s|auth(?:orization)?\s*[:=]|cookie|token|password|secret|sessionid|"
                 r"signature|api[_-]?key|data:|[^\s/@:]+:[^\s/@]+@)", text):
        return "〔敏感错误已隐藏〕"
    return doubao_plan.review_text(redact_error(text, limit=1500))


def _errors(result):
    """SSE may carry a throttle followed by a different terminal error."""
    errors = []

    def add(code, text):
        code = str(code or "")
        code = code if re.fullmatch(r"[0-9]{1,32}", code) and code != "0" else ""
        text = text if isinstance(text, str) else ""
        if not code and not text:
            return
        if not code and (match := re.search(r"(?<!\d)(71002200[24])(?!\d)", text)):
            code = match[1]
        item = {"code": code, "message": message(text)}
        if code in ("710022002", "710022004", "429"):
            item["throttle_scope"] = "unknown"
        if item not in errors:
            errors.append(item)

    for frame in getattr(result, "events", None) or ():
        data = frame.get("data") if isinstance(frame, dict) else None
        if isinstance(data, dict):
            add(data.get("error_code"), data.get("error_msg"))
    add(getattr(result, "error_code", None), getattr(result, "error", None))
    return errors


def _exception(exc):
    text = str(exc)
    http = re.match(r"(?:chat/completion HTTP |豆包视频提交返回 HTTP )(\d{3})\b", text)
    if not http:
        return {"exception": type(exc).__name__}
    item = {"code": http[1], "message": ""}
    raw = text[http.end():].lstrip(": ")
    try:
        body = json.loads(raw)
        if isinstance(body, dict):
            item["message"] = message(body.get("error_msg") or body.get("message"))
            code = str(body.get("error_code") or "")
            if re.fullmatch(r"[1-9][0-9]{0,31}", code):
                item["code"] = code
    except ValueError:
        # Plain-text HTTP errors are useful, but never save HTML, partial JSON or headers.
        if text.startswith("chat/completion") and re.fullmatch(r"[^<>\[\]{}\r\n]{1,300}", raw):
            item["message"] = message(raw)
    if http[1] == "429" or item["code"] in ("710022002", "710022004", "429"):
        item["throttle_scope"] = "unknown"
    return {"http_status": int(http[1]), "errors": [item]}


def submit(stage, dp, session, *args, **kwargs):
    """One observation per generation submission, including confirmations and retries."""
    attempt = _current.get()
    if attempt is None or attempt.get("outcome") != "running":
        return dp.submit_chat_completion(session, *args, **kwargs)
    entry = {"stage": stage, "started_at": time.time(), "route": "unknown",
             "exit_ip": None, "probe": "unknown"}
    future = None
    try:
        future = _start_probe(session, entry)
    except Exception:
        entry["probe"] = "failed"
    # Store a separate pending snapshot for a cancellation while the worker
    # still has the socket. A late result must not update a finished attempt.
    events = attempt.setdefault("requests", [])
    index = len(events)
    events.append({**entry, "pending": True})
    result = None
    video = stage in ("视频提交", "视频确认", "补充确认")
    if video:
        video_trace.record("发起请求", request=stage, references=len(kwargs.get("images") or []),
                           followup=bool(kwargs.get("conversation_id")), last_index=kwargs.get("last_message_index"),
                           short_confirm=kwargs.get("prompt") == "确认生成")
        if "video_ability" in kwargs or "payload_hook" in kwargs:
            hook = video_trace.payload_hook(kwargs.get("payload_hook"), stage)
            if hook:
                kwargs["payload_hook"] = hook
    try:
        result = dp.submit_chat_completion(session, *args, **kwargs)
    except Exception as exc:
        try:
            entry.update(_exception(exc))
        except Exception:
            entry["exception"] = type(exc).__name__
        raise
    else:
        try:
            entry["errors"] = _errors(result)
        except Exception:
            entry["parse_failed"] = True
        return result
    finally:
        entry["finished_at"] = time.time()
        if future is not None:
            try:
                # Bound the extra wait even when DNS stalls. No retry or route fallback.
                entry["exit_ip"] = future.result(timeout=max(0, 2 - (time.time() - entry["started_at"])))
                entry["probe"] = "observed" if entry["exit_ip"] else "failed"
            except Exception:
                entry["probe"] = "failed"
        if attempt.get("outcome") == "running":
            events[index] = entry
            if video:
                video_trace.response(entry, result, kwargs.get("conversation_id"))


def note_confirmation_guard(reason):
    """仅保存有限类别，不复制对话、卡片或验证码。"""
    attempt = _current.get()
    if (isinstance(attempt, dict) and attempt.get("outcome") == "running"
            and reason in ("payment_card", "consent_card", "interactive", "transaction", "identity",
                           "consent", "other_action", "not_generation")):
        attempt["confirmation_guard"] = reason


def note_upload_trial(account, tag, reason):
    """只在本次调用已绑定的尝试中保存验证来源，不使用上一个订单的账号信息。"""
    attempt = _current.get()
    if (isinstance(attempt, dict) and attempt.get("outcome") == "running" and attempt.get("account") == account
            and tag and reason in ("watch", "probed", "expired")):
        attempt["upload_trial"] = dict(tag=tag, reason=reason)


def upload_transport(session, exc=None):
    """与尝试共用现有写入事务。只记录整批上传的结果，绝不额外请求出口服务。"""
    from dola_pool.network.upload_probe import failure_phase, transfer_metadata, transport_tag

    attempt = _current.get()
    if not isinstance(attempt, dict) or attempt.get("outcome") != "running":
        return
    proxies = getattr(session, "proxies", None)
    tag = transport_tag(proxies.get("https")) if isinstance(proxies, dict) else ""
    phase = failure_phase(exc) if exc is not None else "uploaded"
    metadata = transfer_metadata(exc)
    if attempt.get("outcome") == "running":
        attempt["upload_transport"] = dict(tag=tag, at=time.time(), phase=phase, **metadata)
