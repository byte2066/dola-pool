"""豆包官网独立登录窗口及扫码登录。"""
import asyncio
import base64
import hashlib
import inspect
import os
import re
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from .login.interaction import LoginCancelled, LoginTimeout
from .login.platforms import DOUBAO
from .login.runtime import login_window


def proxy_kwargs_for(name):
    from dola_pool.automation import browser
    return browser.proxy_kwargs_for(name, site=DOUBAO.key)


DOUBAO_CHAT = DOUBAO.chat_url
LOGIN_SECONDS = 300
OPEN_DIALOG_SECONDS = 90
FIRST_RESPONSE_SECONDS = 15
QR_POLL_SECONDS = 2.0
SETTLE_MIN_SECONDS = 1.5
SETTLE_MAX_SECONDS = 4.5
_SETTLE_COOKIES = ("sessionid", "sessionid_ss", "s_v_web_id", "ttwid")
MAX_QR_BYTES = 512 * 1024
_INTERRUPTED = ("ERR_EMPTY_RESPONSE", "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_RESET",
                "ERR_NETWORK_CHANGED")
_EXPIRED_RE = re.compile("二维码已过期|二维码已失效|点击刷新|重新获取")
_REFRESH_BTN_RE = re.compile("刷新|重新获取|重试")
_SCANNED_RE = re.compile("扫码成功|请在手机上确认|已扫描")
_GET_QRCODE_PATH = "/passport/web/get_qrcode"
_CHECK_QRCODE_PATH = "/passport/web/check_qrconnect"


def _normalize_qr_data_url(raw: str) -> str | None:
    """校验官方 get_qrcode 返回的 Base64 PNG，统一输出 data:image/png;base64,...。"""
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("data:image/"):
        if "," not in text:
            return None
        text = text.split(",", 1)[1].strip()
    try:
        decoded = base64.b64decode(text, validate=True)
    except Exception:
        return None
    if not decoded.startswith(b"\x89PNG\r\n\x1a\n") or len(decoded) > MAX_QR_BYTES:
        return None
    return "data:image/png;base64," + base64.b64encode(decoded).decode("ascii")


def use_headless() -> bool:
    """默认无头运行，使无桌面 Linux 服务器也能直接向网页管理面板推送二维码。"""
    raw = os.getenv("DOLA_DOUBAO_QR_HEADLESS", "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    return True


def _is_closed_error(exc: Exception) -> bool:
    return "Target page, context or browser has been closed" in str(exc)


async def _safe_visible(locator) -> bool:
    try:
        return bool(await locator.is_visible())
    except Exception as exc:
        if _is_closed_error(exc):
            raise
        return False


async def _find_login_dialog(page):
    """避免 Patchright 中 .or_(filter(...)) 在页面加载期触发 expected boolean 异常。"""
    primary = page.locator('[data-testid="login_content"]:visible').first
    if await _safe_visible(primary):
        return primary
    fallback = page.locator('[role="dialog"]:visible').filter(
        has_text=re.compile("手机号登录|扫码登录|飞书一键登录")
    ).first
    if await _safe_visible(fallback):
        return fallback
    return None


def _login_dialog(page):
    return page.locator('[data-testid="login_content"]:visible').first


class DoubaoLoginError(RuntimeError):
    """仅向面板返回固定提示，避免暴露浏览器请求内容。"""


class ProxyOpenTimeout(DoubaoLoginError):
    """仅代表走代理打开首页时的首响超时，不包含短信请求或后续页面操作。"""


class WindowClosed(DoubaoLoginError, LoginCancelled):
    pass


async def _open_login(page, stage, *, via_proxy: bool):
    """等待主文档响应，页面脚本和登录入口在下一阶段异步加载。"""
    route = "当前代理" if via_proxy else "当前网络"
    suggestion = "请检查该节点能否访问豆包，或选择其他可用代理" if via_proxy else "请检查本机网络"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + FIRST_RESPONSE_SECONDS
    for attempt in range(2):
        try:
            remaining = max(1, int((deadline - loop.time()) * 1000))
            response = await page.goto(DOUBAO_CHAT, wait_until="commit", timeout=remaining)
            break
        except Exception as exc:
            # 只处理主文档首响前的错误，登录开始后不刷新页面、不改变出口。
            detail = str(exc)
            interrupted = next((code for code in _INTERRUPTED if code in detail), None)
            if interrupted:
                if not attempt and deadline - loop.time() >= 3:
                    stage(f"{route}访问豆包时连接中断，正在用原线路重试一次")
                    continue
                raise DoubaoLoginError(
                    f"{route}访问豆包时连接中断，未收到网页内容（{interrupted}）。{suggestion}"
                ) from None
            if (isinstance(exc, TimeoutError) or getattr(exc, "name", None) == "TimeoutError"
                    or "ERR_TIMED_OUT" in detail or "ERR_CONNECTION_TIMED_OUT" in detail):
                error = ProxyOpenTimeout if via_proxy else DoubaoLoginError
                raise error(
                    f"{route}等待豆包首页响应超时（上限 {FIRST_RESPONSE_SECONDS} 秒）。{suggestion}"
                ) from None
            if "ERR_NAME_NOT_RESOLVED" in detail:
                raise DoubaoLoginError(f"无法加载豆包登录页，{route}解析豆包域名失败") from None
            if "ERR_CERT_" in detail or "ERR_SSL_" in detail:
                raise DoubaoLoginError(f"{route}与豆包建立 HTTPS 安全连接失败。{suggestion}") from None
            raise
    if response and response.status >= 400:
        if via_proxy and response.status == 504:
            raise ProxyOpenTimeout(f"代理等待豆包首页超时（HTTP 504）。{suggestion}")
        if response.status == 407:
            raise DoubaoLoginError("代理认证失败，请检查代理凭据或出口 IP 白名单")
        raise DoubaoLoginError(f"豆包登录页返回 HTTP {response.status}。{suggestion}")


async def _try_login_dialog(page, *, click_login: bool, prefer_qr: bool = True):
    """只操作官网的下载提示、登录入口和扫码切换，不点击协议或授权按钮。"""
    from patchright.async_api import TimeoutError as BrowserTimeout

    dialogs = page.locator('[role="dialog"]:visible')
    promo = dialogs.filter(has_text=re.compile("立即下载|下载电脑版")).first
    try:
        if await _safe_visible(promo):
            close = promo.get_by_role("button", name=re.compile("^(关闭|close)$", re.I)).first
            if await _safe_visible(close):
                await close.click(timeout=1500)
        login = await _find_login_dialog(page)
        if login is None:
            if not click_login:
                return False
            button = page.locator('[data-testid="to_login_button"]:visible').first
            if not await _safe_visible(button):
                button = page.get_by_role("button", name=re.compile(r"^登录(?:\s*[/／]\s*注册)?$")).first
            if not await _safe_visible(button):
                return False
            await button.click(timeout=3000)
            # 首屏的登录入口可能先于事件绑定出现。短信流程只重查入口，不重试发码按钮。
            await page.locator('[data-testid="login_content"]:visible').first.wait_for(
                state="visible", timeout=8000
            )
            login = await _find_login_dialog(page)
            if login is None:
                return False
    except BrowserTimeout:
        return False
    except Exception as exc:
        if _is_closed_error(exc):
            raise
        return False

    if not prefer_qr:
        return await _safe_visible(login) and not await _safe_visible(promo)
    # 窄窗口默认只显示手机号登录，扫码入口在弹窗右上角。
    switch = login.locator('[data-testid="qrcode_switcher"]:visible').first
    qr = login.locator('[data-testid="qrcode_image"]:visible').first
    if await _safe_visible(switch) and not await _safe_visible(qr):
        try:
            # 入口是右上角的三角折页，矩形中心落在下层表单上。
            box = await switch.bounding_box(timeout=1500)
            if box:
                await switch.click(position={"x": box["width"] * 0.8, "y": box["height"] * 0.2},
                                   timeout=2500)
                await qr.wait_for(state="visible", timeout=4000)
        except BrowserTimeout:
            pass  # 登录选择框已显示，保留用户手动切换的机会。
        except Exception as exc:
            if _is_closed_error(exc):
                raise
    return await _safe_visible(login) and not await _safe_visible(promo)


async def _capture_qr_image(page) -> bytes | None:
    """回退抓取：仅读取 [data-testid="qrcode_image"] 内原始图片 src 或精确截图，绝不误截侧边栏。"""
    login = await _find_login_dialog(page)
    if login is None:
        return None
    target = login.locator('[data-testid="qrcode_image"]:visible').first
    try:
        if not await _safe_visible(target):
            return None
        # 优先直接读取内部 <img src="data:image/png;base64,...">，避免动画/遮罩导致截图模糊。
        img = target.locator('img[src^="data:image/"]:visible').first
        if await _safe_visible(img):
            src = await img.get_attribute("src", timeout=1000)
            normalized = _normalize_qr_data_url(src or "")
            if normalized:
                return base64.b64decode(normalized.split(",", 1)[1])
        box = await target.bounding_box(timeout=1000)
        if not box or box["width"] < 80 or box["height"] < 80:
            return None
        raw = await target.screenshot(type="png", timeout=3000)
        if raw and len(raw) <= MAX_QR_BYTES:
            return raw
    except Exception:
        return None
    return None


async def _refresh_qr(page, *, force: bool = False) -> str:
    """刷新过期二维码或响应手动刷新请求。返回 '' / 'clicked' / 'reloaded'。"""
    login = await _find_login_dialog(page)
    if login is not None:
        expired = login.get_by_text(_EXPIRED_RE).first
        if not force and not await _safe_visible(expired):
            return ""
        triggers = (
            login.locator('[data-testid*="refresh"]:visible, [data-testid*="reload"]:visible').first,
            login.get_by_role("button", name=_REFRESH_BTN_RE).first,
            expired,
        )
        for trigger in triggers:
            try:
                if await _safe_visible(trigger):
                    await trigger.click(timeout=1500)
                    return "clicked"
            except Exception:
                continue
    elif not force:
        return ""
    if force:
        try:
            await page.reload(wait_until="commit", timeout=FIRST_RESPONSE_SECONDS * 1000)
            return "reloaded"
        except Exception:
            return ""
    return ""


async def _is_qr_scanned(page) -> bool:
    login = await _find_login_dialog(page)
    if login is None:
        return False
    return await _safe_visible(login.get_by_text(_SCANNED_RE).first)


def _is_doubao_cookie(cookie: dict) -> bool:
    host = str(cookie.get("domain") or "").lower().lstrip(".")
    return host == "doubao.com" or host.endswith(".doubao.com")


async def _read_doubao_cookies(context) -> list[dict]:
    """优先读取上下文全部 Cookie 并过滤豆包域，回退到首页 URL 范围。"""
    try:
        all_cookies = await context.cookies()
    except TypeError:
        all_cookies = await context.cookies(DOUBAO_CHAT)
    filtered = [c for c in all_cookies if isinstance(c, dict) and _is_doubao_cookie(c)]
    return filtered or [c for c in all_cookies if isinstance(c, dict)]


async def _collect_settled_cookies(context, page, initial_cookies: list[dict], notify=None) -> list[dict]:
    """检测到 sessionid 后等待登录跳转与关键 Cookie（s_v_web_id/ttwid/sessionid_ss）落齐。"""
    if page is None or not hasattr(page, "wait_for_load_state"):
        return initial_cookies
    if notify:
        notify("已确认登录，正在同步完整登录态")
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=3000)
    except Exception:
        pass
    clock = asyncio.get_running_loop().time
    started = clock()
    best = initial_cookies
    while True:
        try:
            current = await _read_doubao_cookies(context)
            if DOUBAO.signed_in(current):
                best = current
        except Exception:
            break
        elapsed = clock() - started
        names = {str(c.get("name") or "") for c in best if c.get("value")}
        if elapsed >= SETTLE_MAX_SECONDS:
            break
        if elapsed >= SETTLE_MIN_SECONDS and all(k in names for k in _SETTLE_COOKIES):
            break
        await asyncio.sleep(0.5)
    return best


def _invalidate_qr(state, invalidate_qr):
    state.update(epoch=state.get("epoch", 0) + 1, data_url="", status="", awaiting=True,
                 displayed=False, fetching=False)
    if invalidate_qr:
        invalidate_qr()


def _attach_qr_network_hooks(page, qr_state: dict, diagnostics=None, invalidate_qr=None):
    """只传递状态和数字错误码。按请求开始时的代次丢弃刷新前的迟到响应。"""
    if page is None or not hasattr(page, "on"):
        return
    pending = set()
    epochs = {}

    def on_request(request):
        if _GET_QRCODE_PATH in request.url or _CHECK_QRCODE_PATH in request.url:
            if _GET_QRCODE_PATH in request.url:
                if qr_state.get("data_url") or qr_state.get("displayed"):
                    _invalidate_qr(qr_state, invalidate_qr)
                else:
                    qr_state["epoch"] = qr_state.get("epoch", 0) + 1
                qr_state.update(network=True, fetching=True, awaiting=False, status="")
                if diagnostics:
                    diagnostics(qr_check=None, qr_get=None, qr_scan=None)
            epochs[id(request)] = qr_state.get("epoch", 0)

    async def handle_response(response, epoch, is_get):
        http = response.status
        try:
            payload = await response.json()
        except Exception:
            payload = None
        if epoch != qr_state.get("epoch", 0) or qr_state.get("awaiting"):
            return
        payload = payload if isinstance(payload, dict) else {}
        data = payload.get("data")
        data = data if isinstance(data, dict) else {}
        code = str(data.get("error_code", payload.get("error_code", payload.get("code", ""))))
        result = {"http": http}
        if re.fullmatch(r"-?[0-9]{1,10}", code):
            result["code"] = code
        if diagnostics:
            diagnostics(**{"qr_get" if is_get else "qr_check": result})
        if is_get:
            qr_state["fetching"] = False
        if http != 200:
            return
        if is_get:
            qr_url = _normalize_qr_data_url(str(data.get("qrcode") or ""))
            if qr_url:
                qr_state["data_url"] = qr_url
                if not qr_state.get("status"):
                    qr_state["status"] = "waiting"
        else:
            status = str(data.get("status") or "")
            if status in {"1", "2", "3", "4", "5"}:
                qr_state["status"] = status
                if diagnostics:
                    diagnostics(qr_scan=status)

    def on_response(response):
        url = getattr(response, "url", "") or ""
        if _GET_QRCODE_PATH not in url and _CHECK_QRCODE_PATH not in url:
            return
        epoch = epochs.pop(id(getattr(response, "request", None)), qr_state.get("epoch", 0))
        task = asyncio.create_task(handle_response(response, epoch, _GET_QRCODE_PATH in url))
        pending.add(task)
        task.add_done_callback(pending.discard)

    def request_failed(request):
        epoch = epochs.pop(id(request), None)
        if epoch != qr_state.get("epoch", 0) or qr_state.get("awaiting"):
            return
        is_get = _GET_QRCODE_PATH in request.url
        if is_get:
            qr_state["fetching"] = False
        if diagnostics:
            diagnostics(qr_request_failed="get" if is_get else "check")

    page.on("requestfailed", request_failed)
    page.on("request", on_request)
    page.on("response", on_response)


async def _wait_for_login(context, page=None, stage=None, *, on_qr=None, refresh_requested=None, qr_state=None,
                          invalidate_qr=None):
    clock = asyncio.get_running_loop().time
    started = clock()
    opened = page is None
    last_message = ""
    published = set()
    last_qr_check = 0.0
    can_inspect = page is not None and hasattr(page, "locator")
    qr_state = qr_state if qr_state is not None else {}

    def notify(message: str):
        nonlocal last_message
        if stage and message != last_message:
            stage(message)
            last_message = message

    def push_qr_url(data_url: str):
        if not on_qr or not data_url:
            return
        digest = hashlib.sha256(data_url.encode("ascii", errors="ignore")).digest()
        if digest not in published:
            published.add(digest)
            qr_state["displayed"] = True
            on_qr(data_url)
            notify("请用豆包或飞书 App 扫描下方二维码并确认登录")

    def allow_dom():
        # 监听到请求并不意味着能够读取响应体。无有效原图时保留页面回退。
        return (not qr_state.get("fetching") and not qr_state.get("data_url")
                and not (qr_state.get("network") and qr_state.get("awaiting"))
                and qr_state.get("status") not in ("4", "5"))

    while context.pages:
        # 只使用本次新建的隔离上下文中属于豆包的登录态。
        cookies = await context.cookies(DOUBAO_CHAT)
        if DOUBAO.signed_in(cookies):
            return await _collect_settled_cookies(context, page, cookies, notify=notify)
        manual = refresh_requested and can_inspect and refresh_requested()
        net_status = qr_state.get("status")
        if manual or (net_status == "5" and can_inspect):
            _invalidate_qr(qr_state, invalidate_qr)
            last_qr_check = 0.0
            notify("正在刷新豆包登录二维码" if manual else "二维码已过期，正在自动刷新")
            outcome = await _refresh_qr(page, force=True)
            if outcome == "reloaded":
                opened = False
                started = clock()
        elif net_status == "4":
            if not qr_state.get("awaiting"):
                _invalidate_qr(qr_state, invalidate_qr)
            notify("已在手机端取消授权，请点击刷新二维码重试")
        elif qr_state.get("data_url"):
            push_qr_url(qr_state["data_url"])
        if net_status == "2" and not manual:
            notify("已扫码，请在豆包或飞书 App 上确认登录")
        if not opened:
            elapsed = clock() - started
            if elapsed < 12:
                notify("正在等待豆包页面加载并打开登录选择框")
            elif elapsed < OPEN_DIALOG_SECONDS:
                notify("登录框尚未出现，正在重试。也可以稍候或点击取消重试")
            else:
                notify("登录框加载较慢，请检查代理线路或点击取消后重试")
            opened = await _try_login_dialog(page, click_login=elapsed < OPEN_DIALOG_SECONDS)
            if opened and not on_qr:
                notify("豆包登录框已打开，请在官网窗口扫码确认。若只显示手机号登录，请切换到扫码登录")
        if opened and can_inspect:
            # 先检测过期再刷新，避免点击触发的新响应被当作旧码清除。
            if qr_state.get("network") and not qr_state.get("awaiting") and not manual:
                dialog = await _find_login_dialog(page)
                if dialog and await _safe_visible(dialog.get_by_text(_EXPIRED_RE).first):
                    qr_state["status"] = "5"
            if not qr_state.get("network") and await _refresh_qr(page, force=False):
                _invalidate_qr(qr_state, invalidate_qr)
                last_qr_check = 0.0
                notify("二维码已过期，正在自动刷新")
            elif on_qr and allow_dom():
                now = clock()
                if not last_qr_check or now - last_qr_check >= QR_POLL_SECONDS:
                    last_qr_check = now
                    epoch = qr_state.get("epoch")
                    png = await _capture_qr_image(page)
                    if png and epoch == qr_state.get("epoch") and allow_dom():
                        push_qr_url("data:image/png;base64," + base64.b64encode(png).decode("ascii"))
                    elif not qr_state.get("displayed"):
                        notify("正在加载豆包登录二维码")
            if not manual and net_status not in ("2", "4", "5") and await _is_qr_scanned(page):
                notify("已扫码，请在豆包或飞书 App 上确认登录")
        await asyncio.sleep(0.4 if (not opened or (on_qr and not qr_state.get("displayed"))) and clock() - started < 12 else 1)
    raise WindowClosed("豆包登录窗口已关闭，未添加账号")


async def doubao_login_flow(name: str, stage, *, on_qr=None, refresh_requested=None,
                            diagnostics=None, invalidate_qr=None, relogin=False) -> list[dict]:
    qr_state: dict = {}

    def attach(page):
        _attach_qr_network_hooks(page, qr_state, diagnostics, invalidate_qr)

    async with doubao_page(name, stage, method="扫码", on_page=attach, **({"relogin": True} if relogin else {})) as (context, page):
        return await _wait_for_login(context, page, stage, on_qr=on_qr,
                                     refresh_requested=refresh_requested, qr_state=qr_state,
                                     invalidate_qr=invalidate_qr)


async def _limit_login_media(context, page, *, phone: bool):
    if phone and hasattr(context, "new_cdp_session"):
        # 整页 route 会关闭 HTTP 缓存，并让数百个脚本、样式和接口逐个等待 Python 放行。
        # 在 Chromium 端按资源类型筛选，只把音视频交给 Python，不按文件名猜测。
        try:
            session = await context.new_cdp_session(page)

            async def abort_media(event):
                try:
                    await session.send("Fetch.failRequest", {
                        "requestId": event["requestId"], "errorReason": "Failed",
                    })
                except Exception:
                    pass  # 导航或窗口关闭时，原请求可能已被取消。

            session.on("Fetch.requestPaused", abort_media)
            await session.send("Fetch.enable", {"patterns": [{"resourceType": "Media"}]})
            return
        except Exception as exc:
            if _is_closed_error(exc):
                raise
            # 旧内核不支持此命令时沿用原有的媒体过滤。
    await _route_login_media(page)


async def _route_login_media(page):
    """沿用扫码入口的逐请求过滤。整页路由也会禁用 HTTP 缓存。"""
    if hasattr(page, "route"):
        async def _abort_media(route):
            if route.request.resource_type == "media":
                await route.abort()
            else:
                await route.fallback()
        await page.route("**/*", _abort_media)


@asynccontextmanager
async def doubao_page(name: str, stage, *, method: str, on_page=None, relogin=False, window_timeout=None,
                      worker_proxy=None):
    """登录监听器可返回异步清理函数，在关闭独立浏览器前执行。"""
    if worker_proxy is None and not relogin and (Path("accounts") / name).exists():
        raise DoubaoLoginError("账号资料目录已存在，请使用新的账号名")
    failure = "无法获取豆包登录代理，请检查账号代理配置和可用节点"
    try:
        if worker_proxy is not None:
            if not worker_proxy.get("server"):
                raise DoubaoLoginError("远程登录需要独立账号代理")
            proxy = worker_proxy
        else:
            proxy = await asyncio.to_thread(proxy_kwargs_for, name)
        if relogin and not proxy:
            raise DoubaoLoginError("原代理不可用，请联系管理员")
        failure = f"无法启动豆包{method}登录浏览器，请检查服务主机的 Chromium 安装及运行库"
        window_kwargs = {}
        try:
            if "headless" in inspect.signature(login_window).parameters:
                window_kwargs["headless"] = use_headless()
        except (TypeError, ValueError):
            pass
        phone = method == "手机号"
        if phone:
            stage("正在启动豆包登录浏览器")
        async with login_window(DOUBAO, proxy, **window_kwargs) as context, AsyncExitStack() as cleanup:
            page = await context.new_page()
            await _limit_login_media(context, page, phone=phone)
            if phone:
                stage("正在打开豆包官网")
            if on_page:
                detach = on_page(page)
                if detach:
                    cleanup.push_async_exit(detach)
            failure = "无法加载豆包登录页，请检查服务主机的网络和代理"
            await _open_login(page, stage, via_proxy=bool(proxy))
            failure = f"豆包{method}登录页面发生变化或通信中断，请重新添加"
            try:
                async with window_timeout or asyncio.timeout(None) as limit:
                    limit.reschedule(asyncio.get_running_loop().time() + LOGIN_SECONDS)
                    yield context, page
            except TimeoutError:
                raise LoginTimeout(f"豆包{method}等待超时，请重新添加") from None
    except (DoubaoLoginError, LoginTimeout):
        raise
    except Exception as exc:
        # 浏览器异常可能包含完整 URL 或代理凭据，只识别错误类型，不转发原文。
        detail = str(exc)
        if "Target page, context or browser has been closed" in detail:
            raise WindowClosed("豆包登录窗口已关闭，未添加账号") from None
        if any(code in detail for code in ("ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED",
                                            "ERR_SOCKS_CONNECTION_FAILED", "ERR_NO_SUPPORTED_PROXIES")):
            failure = "代理连接失败，请在代理管理中探测所选国内代理"
        elif "ERR_INVALID_AUTH_CREDENTIALS" in detail:
            failure = "代理认证失败，请检查代理凭据或出口 IP 白名单"
        raise DoubaoLoginError(failure) from None
