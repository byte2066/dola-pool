"""豆包纯 API 视频诊断。只收结构化信号，离线页面从不打开上游或加载业务凭据。"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from threading import BoundedSemaphore, Lock

from dola_pool.dialogue import doubao_plan, upstream_error

log = logging.getLogger("dola.video_trace")
_current = ContextVar("video_trace", default=None)
_lock = Lock()
_renderer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="video-evidence")
_slots = BoundedSemaphore(8)
_FILES = {"events": ".json", "failure": ".failure.png", "recovery": ".recovery.png"}
_MAX_EVENTS = 80
_LOG_RESERVE = 128 * 1024**2
_SCREEN_RESERVE = 512 * 1024**2


def root(store):
    return Path(store.db_path).absolute().parent / "debug" / "video"


def path(store, attempt, kind):
    key = attempt.get("video_trace")
    if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key) or kind not in _FILES:
        return None
    return root(store) / (key + _FILES[kind])


@contextmanager
def scope(store=None, attempt=None):
    target = path(store, attempt, "events") if attempt else None
    token = _current.set((target, None) if target else None)
    try:
        yield
    finally:
        _current.reset(token)


def begin(store, attempt):
    _current.set(None)
    if not getattr(store, "db_path", None):
        return
    try:
        key = uuid.uuid4().hex
        target = root(store) / (key + ".json")
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if shutil.disk_usage(target.parent).free < _LOG_RESERVE:
            log.warning("video_trace init_skipped=low_disk")
            return
        _atomic(target, b'{"events":[],"omitted":0}')
        attempt["video_trace"] = key
        _current.set((target, attempt))
    except Exception as exc:
        log.warning("video_trace init_failed=%s", type(exc).__name__)


def finish(store, attempt, status):
    if attempt.get("video_trace"):
        with scope(store, attempt):
            record("生成尝试结束", status=status, capture="failure" if status != "completed" else None)


def _atomic(target, data):
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.close()
            os.replace(tmp.name, target)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def _write(target, attempt, event):
    # 仅持有本地文件锁，不跨网络请求。重启后仍可按原尝试接续。
    with _lock:
        # 超时取消后原工作线程可能还在跑。仅后台 scope 能续写已结束的尝试。
        if attempt is not None and attempt.get("outcome", "running") != "running":
            return
        if not target.is_file() or target.is_symlink():
            return
        if shutil.disk_usage(target.parent).free < _LOG_RESERVE:
            return
        doc = json.loads(target.read_bytes())
        rows = doc["events"]
        rows.append(event)
        if len(rows) > _MAX_EVENTS:
            del rows[24]  # 保留首次提交、确认和最后的现场
            doc["omitted"] += 1
        _atomic(target, json.dumps(doc, ensure_ascii=False, indent=2).encode())
        return rows


def record(stage, *, capture=None, **signals):
    """调用方只传固定枚举、布尔、计数和耗时，不传请求体、报错原文或账号。"""
    current = _current.get()
    if current is None:
        return
    target, attempt = current
    try:
        event = {"at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "stage": stage, **signals}
        rows = _write(target, attempt, event)
        if capture and rows:
            log.warning("video_trace=%s stage=%s status=%s", target.stem, stage, signals.get("status"))
            _enqueue(target.with_suffix(_FILES[capture]), rows)
    except Exception as exc:
        log.warning("video_trace=%s record_failed=%s", target.stem, type(exc).__name__)


def _number(value):
    return int(value) if re.fullmatch(r"[0-9]{1,9}", str(value)) else None


def _ability(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    return _number(raw.get("ability_type")) if isinstance(raw, dict) else None


def payload_hook(hook, stage):
    if _current.get() is None:
        return hook

    def observe(payload):
        if hook:
            hook(payload)
        try:
            option = payload.get("option") or {}
            record("请求构造", request=stage, ability=_ability(payload.get("chat_ability")),
                   agent_mode=_number(option.get("agent_mode")), messages=len(payload.get("messages") or []),
                   hidden=any(m.get("message_status") == 1 for m in payload.get("messages") or []))
        except Exception:
            record("请求结构未识别")
    return observe


def response(entry, result, conversation):
    if _current.get() is None:
        return
    try:
        frames = getattr(result, "events", None) or []
        cid = getattr(result, "conversation_id", None)
        record("请求返回", request=entry["stage"], ms=int(1000 * (entry["finished_at"] - entry["started_at"])),
               route=entry["route"], http=entry.get("http_status"), exception=entry.get("exception"),
               codes=[_number(e.get("code")) for e in entry.get("errors", [])[:8]],
               frames=len(frames), warnings=len(getattr(result, "pre_handle_warnings", None) or []),
               conversation=bool(cid), same_conversation=cid == conversation if conversation else None,
               ack=bool(cid and doubao_plan.acknowledged(frames, conversation or cid)))
    except Exception:
        record("响应结构未识别")


def input_skill(raw):
    """仅保留协议已知的技能编号，不记录技能参数或其它扩展字段。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return None
    value = raw.get("skill_type") if isinstance(raw, dict) else None
    return int(value) if str(value) in ("0", "3", "17") else None


def _turn(m, section, creator_reply):
    role = m["agent_name"] if m["bot"] else "user"
    return dict(index=_number(m["index"]), role=role if role in ("user", "豆包", "Agent-GeneralTask",
                "Agent-Creation") else "other", seed_main=m["agent_intention"] == "seed_main",
                multi_agent=m["agent_intention"] == "multi_agent", input_skill=m.get("input_skill"),
                creator_confirm=not m["bot"] and bool(creator_reply) and m["text"] == creator_reply,
                same_section=m["section"] == section if section else None,
                thread=m["thread_id"] not in ("", "0"), ability=_ability(m["chat_ability"]),
                finished=m["finished"], preflight=m["clarifying"], refs=m["references"],
                short_confirm=not m["bot"] and m["text"] == "确认生成",
                buttons=len(m["buttons"]), usage=bool(m["usage_model"]), generating=m["generating"],
                tools=[t["status"] for t in m["tools"][:8]], videos=len(m["vids"]),
                codes=upstream_error.normalize(m["upstream_error"]))


def snapshot(stage, msgs, receipt, *, creator_reply=None):
    if _current.get() is None:
        return
    try:
        record(stage, count=len(msgs), turns=[_turn(m, msgs[0]["section"], creator_reply) for m in msgs[-8:]],
               confirmed=receipt.get("confirmed"), delegated=receipt.get("delegated"),
               binding=receipt.get("binding"), matched=receipt.get("matched"), expected=receipt.get("expected"),
               tool=bool(receipt.get("tool")), model=bool(receipt.get("model")), video=bool(receipt.get("has_video")))
    except Exception:
        record("回执结构未识别")


def _page(rows, key):
    def line(row):
        fields = {k: v for k, v in row.items() if k not in ("at", "stage", "turns")}
        detail = json.dumps(fields, ensure_ascii=False)
        if row["stage"] == "会话回执":
            seen = [label for k, label in (("confirmed", "确认"), ("delegated", "委派"), ("tool", "工具"),
                                           ("model", "模型用量"), ("video", "视频")) if fields.get(k)]
            detail = (f'{row["count"]} 条消息 · 已观察到的信号：{"、".join(seen) or "无"}'
                      f' · 原图绑定 {row.get("matched")}/{row.get("expected")}（{row.get("binding")}）')
        elif row["stage"] == "请求返回":
            ack = "同会话 ACK" if row["ack"] else "未核实 ACK"
            detail = (f'{row["request"]} · {row["ms"]} ms · {row["frames"]} 帧 · {ack}'
                      f' · HTTP {row["http"] or "未记录"} · 错误码 {row["codes"] or "无"}'
                      f' · 异常 {row["exception"] or "无"}')
        return (f'<div><time>{html.escape(row["at"][11:23])}</time><b>{html.escape(row["stage"])}</b>'
                f'<span>{html.escape(detail)}</span></div>')

    last = next((r for r in reversed(rows) if r.get("turns")), {})
    turns = []
    for t in last.get("turns", []):
        flags = " · ".join(k for k in ("seed_main", "multi_agent", "preflight", "short_confirm", "creator_confirm",
                                      "usage", "generating", "thread", "finished") if t.get(k))
        if t.get("input_skill") is not None:
            flags += f' · skill={t["input_skill"]}'
        cells = [t["index"], t["role"], t["ability"], t["refs"], flags, t["tools"], t["videos"],
                 json.dumps(t["codes"], ensure_ascii=False)]
        turns.append("<tr>" + "".join(f"<td>{html.escape(str(c)) if c is not None else '—'}</td>"
                                      for c in cells) + "</tr>")
    return """<!doctype html><meta charset=utf-8><style>
    body{background:#101929;color:#dae4f3;font:15px system-ui;margin:32px}
    h2{margin:22px 0 8px;color:white}small,time{color:#a9b8d1}
    table{width:100%;border-collapse:collapse;background:#172339}
    th,td{padding:10px;text-align:left;border-bottom:1px solid #35425b;overflow-wrap:anywhere}
    div{display:grid;grid-template-columns:125px 184px auto;gap:8px;padding:9px;border-bottom:1px solid #35425b}
    b,th{color:#68dec9}span{font:14px/1.45 monospace;overflow-wrap:anywhere}
    div:last-child{background:#452536}</style>""" + (
        f'<h2>豆包视频 · API 回执诊断</h2><small>{key}　{rows[-1]["at"][:10]} UTC　'
        '离线诊断页截图，仅展示脱敏信号</small><h2>最近一次非空会话</h2>'
        '<table><tr><th>序号</th><th>角色</th><th>能力</th><th>附件</th><th>信号</th>'
        '<th>工具状态</th><th>视频数</th><th>回执码</th></tr>' + "".join(turns) +
        '</table><h2>最近事件</h2>' + "".join(map(line, rows[-14:])))


def _render(target, rows):
    from patchright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, timeout=10000)
        try:
            page = browser.new_page(offline=True, java_script_enabled=False, viewport={"width": 1280, "height": 640})
            page.set_content(_page(rows, target.name.split(".")[0]), timeout=5000)
            data = page.screenshot(full_page=True, timeout=5000)
        finally:
            browser.close()
    with _lock:
        if target.with_suffix("").with_suffix(".json").exists():
            _atomic(target, data)


def _enqueue(target, rows):
    def render():
        try:
            _render(target, rows)
        except Exception as exc:
            log.warning("video_trace=%s screenshot_failed=%s", target.name, type(exc).__name__)
        finally:
            _slots.release()

    if shutil.disk_usage(target.parent).free < _SCREEN_RESERVE:
        log.warning("video_trace=%s screenshot_skipped=low_disk", target.name)
        record("截图未生成", status="low_disk")
        return
    if not _slots.acquire(blocking=False):
        log.warning("video_trace=%s screenshot_busy", target.name)
        record("截图未生成", status="busy")
        return
    try:
        _renderer.submit(render)
    except Exception:
        _slots.release()
        raise


def remove(store, attempts):
    for attempt in attempts:
        for kind in _FILES:
            target = path(store, attempt, kind)
            if target:
                try:
                    with _lock:
                        target.unlink(missing_ok=True)
                except OSError:
                    log.warning("video_trace=%s cleanup_failed", target.name)


def prune(store):
    cutoff = time.time() - 7 * 86400
    for target in root(store).glob("*"):
        if re.fullmatch(r"[a-f0-9]{32}\.(?:json|(?:failure|recovery)\.png)", target.name):
            try:
                with _lock:
                    if target.stat().st_mtime < cutoff:
                        target.unlink()
            except OSError:
                pass
