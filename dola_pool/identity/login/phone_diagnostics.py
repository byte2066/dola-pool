"""短信登录取证。只允许固定枚举、计数、耗时和业务错误码落盘。"""
import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .diagnostic_log import append_diagnostic
from .phone_screenshot import capture

logger = logging.getLogger(__name__)

# 只输出命中的固定短语。未知文案只标识存在，避免页面、异常或响应回显验证码和凭据。
_HINTS = (
    "验证码错误", "验证码有误", "验证码输入错误", "验证码不正确", "验证码已失效", "验证码已过期",
    "验证码过期", "验证码无效", "验证码不匹配", "重新获取", "重新发送", "发送失败", "登录失败",
    "验证失败", "验证成功", "验证超时", "操作频繁", "过于频繁", "次数过多", "次数已达上限",
    "稍后再试", "稍后重试", "请求超时", "网络异常", "网络错误", "网络连接", "系统繁忙", "服务异常",
    "安全验证", "滑块", "依次点击", "完成验证", "完成下列验证", "身份验证", "实名认证", "人脸识别",
    "风险", "环境异常", "账号异常", "账号被封", "限制登录", "冻结", "封禁", "手机号格式", "手机号无效",
    "未注册", "绑定手机", "选择账号", "选择帐号", "切换账号", "确认登录", "手机确认", "扫码验证",
    "该账号存在风险", "当前设备", "更换设备", "当前网络", "手机号已绑定", "未绑定", "注册失败",
    "验证码输入有误", "验证码失效", "手机验证码", "请重新获取", "请重新输入", "已达上限", "尝试次数",
    "验证码已发送", "扫码登录", "完成认证", "登录受限", "账号选择", "设备验证", "请在手机上", "异常行为",
    "设置密码", "输入密码", "同意并继续", "请先同意", "登录成功", "登录已失效", "未确认登录",
    "未进入短信验证页", "未找到豆包登录框", "无法确认登录状态", "已入池", "代理连接失败",
    "代理认证失败", "登录等待超时", "登录窗口已关闭", "输入或提交超时", "页面已变化",
    "captcha", "invalid code", "incorrect code", "expired", "too many", "rate limit", "timeout",
    "network error", "access denied", "forbidden", "blocked", "risk", "success", "error",
)
_NET_ERRORS = (
    "ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED", "ERR_INVALID_AUTH_CREDENTIALS",
    "ERR_SOCKS_CONNECTION_FAILED", "ERR_TIMED_OUT", "ERR_CONNECTION_TIMED_OUT", "ERR_NAME_NOT_RESOLVED",
    "ERR_CONNECTION_RESET", "ERR_CONNECTION_REFUSED", "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_ABORTED",
    "ERR_EMPTY_RESPONSE", "ERR_ABORTED", "ERR_FAILED", "ERR_NETWORK_CHANGED", "ERR_INTERNET_DISCONNECTED",
    "ERR_HTTP2_PROTOCOL_ERROR", "ERR_BLOCKED_BY_CLIENT", "ERR_TOO_MANY_REDIRECTS", "ERR_SSL_PROTOCOL_ERROR",
    "ERR_CERT_AUTHORITY_INVALID", "ERR_ADDRESS_UNREACHABLE", "ERR_CONTENT_LENGTH_MISMATCH",
)
_STAGES = {
    "正在准备豆包登录线路": "route", "正在启动豆包登录浏览器": "launch",
    "正在打开豆包官网": "open", "正在打开豆包手机号登录页": "dialog",
    "正在核对手机号与登录协议": "form",
    "正在向豆包官网请求短信验证码": "send", "正在向豆包提交短信验证码": "submit",
    "正在等待豆包确认登录": "confirm", "已确认登录，正在同步完整登录态": "settle",
    "正在验证豆包登录态": "verify", "保存账号": "save",
}


def _hints(text):
    text = text[:4096].lower() if isinstance(text, str) else ""
    matches = [h for h in _HINTS if h in text]
    return [h for h in matches if not any(h != other and h in other for other in matches)]


def _network_error(text):
    return next((key for key in _NET_ERRORS if key in (text or "")), "other")


def _summary(payload):
    if not isinstance(payload, dict):
        return {"format": "other"}
    result = {"format": "json"}
    for prefix, data in (("", payload), ("data.", payload.get("data")), ("error.", payload.get("error"))):
        if not isinstance(data, dict):
            continue
        for key in ("error_code", "status_code", "code", "err_no", "ret", "status"):
            value = data.get(key)
            if type(value) not in (int, str):
                continue
            value = str(value)
            # 通用 code 字段可能是短信码。只保留短状态、明确的业务错误码及固定状态词。
            if (re.fullmatch(r"-?[0-9]{1,3}", value)
                    or (key in ("error_code", "status_code", "err_no") and re.fullmatch(r"-?[0-9]{4,5}", value))
                    or value in ("ok", "success", "fail", "error", "failed")):
                result[prefix + key] = value
        for key in ("success", "is_new_user", "need_verify", "need_captcha", "is_login", "is_login_success"):
            if type(data.get(key)) is bool:
                result[prefix + key] = data[key]
        for key in ("captcha", "verify_center_decision_conf", "verify_ticket", "redirect_url", "verify_url"):
            if data.get(key):
                result[prefix + "has_" + key] = True
        messages = [data[k] for k in ("description", "message", "msg", "error_msg", "error", "detail", "status_msg")
                    if isinstance(data.get(k), str) and data[k]]
        if messages:
            result[prefix + "hints"] = sorted({h for msg in messages for h in _hints(msg)}) or ["unknown"]
    return result


def _endpoint(url):
    parts = urlsplit(url)
    host = parts.hostname or ""
    if not (host == "doubao.com" or host.endswith(".doubao.com")):
        return "external"
    path = parts.path.lower()
    for key in ("send_code", "send_sms", "sms_login", "sms_verify", "quick_login", "mobile/login",
                "check_code", "verify_code", "login_by", "captcha", "verify_center", "passport", "login"):
        if key in path:
            return key
    return "doubao"


# 不读输入值，不返回原文。记录弹窗、错误区域和验证码组件是否仍在。
_SAMPLE = """hints => {
  const visible = e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  const has = s => Array.from(document.querySelectorAll(s)).some(visible);
  const nodes = Array.from(document.querySelectorAll(
    '[data-testid=login_content],[role=dialog],[role=alert],[role=status],[aria-live],'
    + '[class*=toast i],[class*=error i],[class*=notice i],[class*=message i]'
  )).filter(visible).slice(0, 24);
  const text = nodes.map(e => e.innerText || '').join(' ').slice(0,8192).toLowerCase();
  return {
    dialog:has('[data-testid=login_content],[role=dialog]'),
    phone:has('[data-testid=login_phone_number_input]'),
    code:has('[data-testid=code_input],input[autocomplete=one-time-code],input[placeholder*=验证码]'),
    captcha:has('#captcha_container,iframe[src*=captcha i]'),
    alert:has('[role=alert],[class*=toast i],[class*=error i]'),
    password:has('input[type=password]'),
    hints:hints.filter(h => text.includes(h))
  };
}"""


class PhoneDiagnostics:
    def __init__(self, phone, proxy_id=None, *, employee=False, relogin=False, attempt=None):
        self.attempt = attempt or uuid.uuid4().hex
        self.screenshot = "no_page"
        self.phone_check = "not_checked"
        self.screenshot_index = 0
        self.tail = phone[-4:] if re.fullmatch(r"[0-9]{11}", phone) else None
        self.start = time.monotonic()
        self.stage = "pending"
        self.warned = False
        self.page = self.sampler = self.last_sample = None
        self.pending = set()
        self.requests = {}
        self.sequence = self.events = self.dropped = 0
        self.listeners = {}
        self.record("start", employee=employee, relogin=relogin,
                    proxy=hashlib.sha256(proxy_id.encode()).hexdigest()[:12] if proxy_id else None)

    def proxy_switched(self, proxy_id):
        self.last_sample = None
        self.record("proxy_switched", proxy=hashlib.sha256(proxy_id.encode()).hexdigest()[:12])

    def record(self, event, **fields):
        if self.warned:
            return
        critical = event in ("finish", "stage", "final_page", "cookies", "interrupted", "screenshot",
                             "phone_form", "phone_mfa")
        login_api = event == "result" or fields.get("endpoint") not in (None, "doubao", "external")
        if not critical and self.events >= (260 if login_api else 200):
            self.dropped += 1
            return
        self.events += 1
        try:
            append_diagnostic("phone_diagnostics", {
                "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "attempt": self.attempt, "tail": self.tail, "event": event, "stage": self.stage,
                "elapsed_ms": round((time.monotonic() - self.start) * 1000), **fields,
            })
        except Exception as exc:
            self.warned = True
            logger.warning("短信诊断未写入 (%s)", type(exc).__name__)

    def observe(self, fields):
        stage = _STAGES.get(fields.get("stage"), fields.get("phase"))
        if stage and stage != self.stage and stage in (*_STAGES.values(), "initializing", "pending", "waiting_user"):
            self.stage = stage
            self.record("stage")

    def finish(self, job):
        if job["status"] == "failed" and self.screenshot and job["phase"] != "duplicate":
            job.update(screenshot=self.screenshot, screenshot_index=self.screenshot_index)
        else:
            job.pop("screenshot", None)
            job.pop("screenshot_index", None)
        job.pop("code_retry", None)
        extra = {}
        if self.phone_check in ("partial_match", "full_match", "mismatch", "unavailable"):
            extra["phone_check"] = self.phone_check
        if job["phase"] == "duplicate":
            extra["duplicate_account_nos"] = job["duplicate_account_nos"]
            extra["duplicate_basis"] = "session_uid"
        self.record("finish", outcome=job["phase"], verified=job.get("verified"), screenshot=job.get("screenshot"),
                    hints=_hints(job.get("error")), dropped=self.dropped, **extra)

    def attach(self, page):
        self.page = page
        self.listeners = {"request": self._request, "requestfailed": self._failed, "response": self._response,
                          "pageerror": lambda err: self.record("page_error", hints=_hints(str(err))),
                          "crash": lambda *_: self.record("crash")}
        try:
            for event, callback in self.listeners.items():
                page.on(event, callback)
            self.sampler = asyncio.create_task(self._sample_loop())
        except Exception:
            self.record("hook_error")
        return self.detach

    async def _sample(self, final=False):
        try:
            state = await asyncio.wait_for(self.page.evaluate(_SAMPLE, list(_HINTS)), 0.6)
            if final or state != self.last_sample:
                self.last_sample = state
                self.record("final_page" if final else "page",
                            hints=[h for h in _HINTS if h in state["hints"]],
                            **{k: state.get(k) is True for k in
                               ("dialog", "phone", "code", "captcha", "alert", "password")})
        except Exception:
            if final:
                self.record("page_unavailable")

    async def _sample_loop(self):
        while True:
            # 首页首响前无需在空白页执行 DOM 检查。只计事件循环唤醒延迟，不含网页执行时间。
            if self.stage != "open":
                await self._sample()
            started = time.monotonic()
            await asyncio.sleep(0.45)
            lag = time.monotonic() - started - 0.45
            if lag >= 1:
                self.record("loop_lag", delay_ms=round(lag * 1000))

    async def snapshot(self, *, retry=False):
        if self.screenshot in ("saved", "layout_only"):
            self.screenshot_index += 1
        try:
            self.screenshot = await capture(self.page, self.attempt, _HINTS, self.screenshot_index)
        except TimeoutError:
            self.screenshot = "capture_timeout"
        except OSError:
            self.screenshot = "write_failed"
        except Exception as exc:
            self.screenshot = "capture_timeout" if type(exc).__name__ == "TimeoutError" else "capture_failed"
        self.record("screenshot", status=self.screenshot, index=self.screenshot_index, retry=retry)

    async def detach(self, exc_type=None, exc=None, tb=None):
        if self.page is None:
            return
        for event, callback in self.listeners.items():
            with suppress(Exception):
                self.page.remove_listener(event, callback)
        if self.sampler:
            self.sampler.cancel()
        try:
            if not self.page.is_closed():
                await self._sample(final=True)
                if isinstance(exc, Exception):
                    await self.snapshot()
                else:
                    # 正常交回登录态后才开始验证、判重和保存。后续错误没有浏览器故障现场。
                    self.screenshot = None
            else:
                self.screenshot = "closed"
            if self.pending:
                await asyncio.wait(tuple(self.pending), timeout=0.4)
            if self.requests or self.pending:
                self.record("incomplete", requests=len(self.requests), bodies=len(self.pending))
        except Exception:
            self.record("cleanup_error")
        finally:
            tasks = list(self.pending)
            if self.sampler:
                tasks.append(self.sampler)
            for task in tasks:
                task.cancel()
            self.requests.clear()
            self.page = None
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    def _request(self, request):
        with suppress(Exception):
            endpoint = _endpoint(request.url)
            # 页面更新后即使接口改名，提交期仍可追踪未分类请求的 HTTP 状态。
            if endpoint in ("doubao", "external") and request.resource_type != "document":
                if self.stage not in ("send", "submit", "confirm") or request.resource_type not in ("xhr", "fetch"):
                    return
            if self.sequence >= 120 or (self.sequence >= 60 and endpoint in ("doubao", "external")):
                self.dropped += 1
                return
            self.sequence += 1
            self.requests[request] = self.sequence, time.monotonic()
            self.record("request", seq=self.sequence, endpoint=endpoint,
                        resource=request.resource_type if request.resource_type in ("document", "xhr", "fetch") else "other",
                        method=request.method if request.method in ("GET", "POST", "OPTIONS") else "other")

    def _timing(self, request):
        seq, start = self.requests.pop(request, (None, None))
        return {"seq": seq, "duration_ms": round((time.monotonic() - start) * 1000) if start else None}

    def _failed(self, request):
        with suppress(Exception):
            if request.resource_type == "media":
                return  # 登录窗口主动阻止媒体下载。
            self.record("network_error", endpoint=_endpoint(request.url), reason=_network_error(request.failure),
                        **self._timing(request))

    def _response(self, response):
        with suppress(Exception):
            timing = self._timing(response.request)
            if not timing["seq"] and response.status < 400:
                return
            endpoint = _endpoint(response.url)
            self.record("response", endpoint=endpoint, http=response.status, **timing)
            if (timing["seq"] and endpoint not in ("doubao", "external")
                    and response.request.resource_type in ("fetch", "xhr") and len(self.pending) < 8):
                task = asyncio.create_task(self._body(response, timing["seq"]))
                self.pending.add(task)
                task.add_done_callback(self.pending.discard)

    async def _body(self, response, seq):
        try:
            if int(response.headers.get("content-length", "0")) > 131072:
                self.record("result", seq=seq, format="large")
                return
            body = await asyncio.wait_for(response.body(), 2)
            if len(body) > 131072:
                self.record("result", seq=seq, format="large")
                return
            self.record("result", seq=seq, **_summary(json.loads(body)))
        except ValueError:
            self.record("result", seq=seq, format="non_json")
        except Exception:
            self.record("result", seq=seq, format="unavailable")
