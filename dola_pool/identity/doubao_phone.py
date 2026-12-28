"""本人在管理面板发起并完成一次豆包官网短信登录。"""
import asyncio
import re
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from . import doubao_login as official
from .doubao_login import DoubaoLoginError, WindowClosed
from .login.interaction import LoginControl
from .login.phone_mfa import PhoneMfa
from .login.platforms import DOUBAO

if TYPE_CHECKING:
    from patchright.async_api import Locator

_FORM_RECHECK_MS = 5000
_FORM_ERRORS = {
    "country": "官网当前区号不是 +86，未发送短信",
    "empty": "豆包页面未保留手机号，未发送短信，请重新添加",
    "mismatch": "豆包页面中的手机号与提交号码不一致，未发送短信，请重新添加",
    "agreement": "豆包官网未确认协议，未发送短信",
    "missing": "未找到唯一的豆包「下一步」按钮，未发送短信，请检查页面提示",
    "disabled": "豆包「下一步」按钮仍不可用，未发送短信，请稍后重试",
    "blocked": "无法操作豆包「下一步」按钮，未发送短信，请检查页面提示",
}


def _check_page(page):
    if page.is_closed():
        raise WindowClosed("豆包登录窗口已关闭，未添加账号")
    if not page.url.startswith("https://www.doubao.com/"):
        raise DoubaoLoginError("登录页已离开豆包官网，已停止手机号登录")


async def _wait_for_phone_controls(dialog):
    # 区号选择器可先显示默认 +86，随后才通知父表单。此时输入会把尚未同步的区号和
    # 号码一起写回；号码显示正确，按钮却一直禁用。给页面完整的渲染和任务处理机会，
    # 并确认期间没有换掉控件。首次进入和重新打开都必须在输入前完成此检查。
    async with asyncio.timeout(3):
        while True:
            stable = await dialog.evaluate("""async form => {
                const find = key => form.querySelector('[data-testid="login_' + key + '"]');
                const field = find('phone_number_input'), country = find('country_code_select');
                const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
                // 单次 rAF 仍在首帧绘制之前。跨过一帧，再让出一个任务给页面提交状态。
                await frame();
                await frame();
                await new Promise(resolve => setTimeout(resolve, 0));
                return form.isConnected && field && country &&
                    field === find('phone_number_input') && country === find('country_code_select') &&
                    field.getClientRects().length > 0 && country.getClientRects().length > 0;
            }""")
            if stable:
                return


async def _open_phone_form(page):
    """只打开登录入口并核对区号。此阶段不接触手机号、协议和发送按钮。"""
    deadline = time.monotonic() + official.OPEN_DIALOG_SECONDS
    while True:
        _check_page(page)
        if await official._try_login_dialog(page, click_login=True, prefer_qr=False):
            dialog = await official._find_login_dialog(page)
            if dialog is not None:
                break
        if time.monotonic() >= deadline:
            raise DoubaoLoginError("未找到豆包登录框，请检查网络或改用扫码登录")
        await asyncio.sleep(0.5)
    _check_page(page)
    field = dialog.get_by_test_id("login_phone_number_input")
    if not await field.is_visible():
        await dialog.get_by_role("button", name="手机号登录", exact=True).click(timeout=5000)
    await field.wait_for(state="visible", timeout=5000)
    await _wait_for_phone_controls(dialog)
    country = dialog.get_by_test_id("login_country_code_select")
    if (await country.inner_text(timeout=3000)).strip() != "+86":
        raise DoubaoLoginError(_FORM_ERRORS["country"])
    return dialog, field


async def _form_state(dialog, phone, *, separate=False):
    # 在同一帧核对当前表单，不向日志或任务返回输入值。官网可能按 3-4-4 分组显示。
    return await dialog.evaluate(r"""(form, [phone, separate]) => {
        const item = key => {
            const matches = form.querySelectorAll('[data-testid="login_' + key + '"]');
            return matches.length === 1 ? matches[0] : null;
        };
        // 独立发码步骤可能已卸载整个表单。只要原控件还在，就必须重新核对。
        if (separate && !form.querySelector('[data-testid=login_phone_number_input],'
            + '[data-testid=login_country_code_select],[data-testid=login_agreement_check]')) return 'ready';
        if (item('country_code_select')?.innerText.trim() !== '+86') return 'country';
        const value = item('phone_number_input')?.value.replace(/[\s-]/g, '');
        if (!value) return 'empty';
        if (value !== phone) return 'mismatch';
        const agreement = item('agreement_check');
        if (!(agreement?.checked || agreement?.getAttribute('aria-checked') === 'true')) return 'agreement';
        if (separate) return 'ready';
        const next = item('next_button');
        if (!next) return 'missing';
        return next.matches(':disabled,[aria-disabled=true]') ? 'disabled' : 'ready';
    }""", [phone, separate], timeout=2000)


async def _prepare_sms(page, dialog, field, phone, control, can_send):
    from patchright.async_api import TimeoutError as BrowserTimeout

    trace = control.phone_trace
    entry = "fill"
    for attempt in range(2):
        _check_page(page)
        if not can_send():
            return None
        agreement = dialog.get_by_test_id("login_agreement_check")
        button = dialog.get_by_test_id("login_next_button")
        if entry in ("fill", "reopen"):
            await field.fill(phone, timeout=3000)
        elif entry == "keyboard":
            # 只在首次点击前修复一次受控输入。已有值必须先清空，不能拼接号码。
            await field.fill("", timeout=2000)
            if await field.input_value(timeout=2000):
                raise DoubaoLoginError(_FORM_ERRORS["mismatch"])
            await field.press_sequentially(phone, delay=45, timeout=3000)
        # 仅在面板提交 terms_accepted=true 时同步官网协议选项。
        if not await agreement.is_checked(timeout=3000):
            await agreement.click(timeout=3000)
        # trial 只等待可操作，不点击。等待后再核对，避免勾选协议或表单重绘清空了输入。
        try:
            await button.click(trial=True, timeout=_FORM_RECHECK_MS)
            actionable = True
        except BrowserTimeout:
            actionable = False
        _check_page(page)
        if not can_send():
            return None
        await _check_errors(page)
        state = await _form_state(dialog, phone)
        if state == "ready" and not actionable:
            state = "blocked"
        if trace:
            trace.record("phone_form", entry=entry, state=state)
        if state == "ready":
            return button
        if attempt:
            break
        if state == "disabled":
            # 号码、区号和协议均正确，重填会打断官网校验。只在首次点击之前、尚未发码时
            # 用原窗口和原线路重新加载一次。固定 GET 官网入口，不能重放当前页的表单请求。
            if await _code_boxes(dialog) or not can_send():
                return None
            await official._route_login_media(page)
            _check_page(page)
            if not can_send():
                return None
            control.stage("豆包按钮未启用，正在原线路重新加载登录页")
            response = await page.goto(official.DOUBAO_CHAT, wait_until="commit",
                                       timeout=official.FIRST_RESPONSE_SECONDS * 1000)
            _check_page(page)
            if response and response.status >= 400:
                raise DoubaoLoginError(f"豆包登录页重新加载失败（HTTP {response.status}），未发送短信")
            await _check_errors(page)
            dialog, field = await _open_phone_form(page)
            entry = "reopen"
        elif state in ("empty", "mismatch"):
            entry = "keyboard"
        elif state == "blocked":
            entry = "wait"
        else:
            break
    raise DoubaoLoginError(_FORM_ERRORS[state])


async def _request_sms(page, phone: str, control: LoginControl, *, can_send) -> bool:
    """只点一次下一步。结果不明时，禁止继续点击。"""
    from patchright.async_api import Error as BrowserError

    control.stage("正在打开豆包手机号登录页")
    try:
        dialog, field = await _open_phone_form(page)
        control.stage("正在核对手机号与登录协议")
        button = await _prepare_sms(page, dialog, field, phone, control, can_send)
    except (BrowserError, TimeoutError) as exc:
        if page.is_closed() or official._is_closed_error(exc):
            raise WindowClosed("豆包登录窗口已关闭，未添加账号") from None
        if control.phone_trace:
            control.phone_trace.record("interrupted", source="form")
        if not can_send():
            return False
        raise DoubaoLoginError("豆包手机号表单未就绪，未发送短信，请检查页面提示") from None
    _check_page(page)
    if button is None or not can_send():
        return False
    # 远端必须在首次可能触发短信的点击前取得主机许可。失联的旧任务无法继续发码。
    if gate := getattr(control, "before_sms", None):
        await gate()
        _check_page(page)
        if not can_send():
            return False
    control.stage("正在向豆包官网请求短信验证码")
    try:
        await button.click(timeout=5000)
    except BrowserError as exc:
        if page.is_closed() or official._is_closed_error(exc):
            raise WindowClosed("豆包登录窗口已关闭，未添加账号") from None
        if control.phone_trace:
            control.phone_trace.record("interrupted", source="send")
        # 点击可能已生效。只等待验证码页，禁止再点任何发送按钮。
        return False
    return True


async def _check_errors(page, *, allow_wrong=False):
    # 仅识别已知提示，不把可能带有手机号或验证码的网页原文写入任务。
    if await page.locator('#captcha_container:visible, iframe[src*="captcha"]:visible').count() or (
            await page.get_by_text(re.compile("请完成安全验证|请完成下列验证|拖动滑块|请依次点击")).first.is_visible()):
        raise DoubaoLoginError("豆包要求额外安全验证，请在官网完成验证或改用扫码登录")
    messages = (
        ("操作频繁|过于频繁|次数已达上限|次数过多|尝试次数过多", "豆包限制了本次操作，请稍后再试"),
        ("手机号.*(?:错误|不正确|无效)|请输入正确的手机号", "请检查手机号后重新添加"),
        ("验证码(?:错误或|有误或)?(?:已|已经)?(?:失效|过期|无效)", "短信验证码已失效或过期，请重新添加"),
        ("发送失败|获取验证码失败|登录失败", "豆包未能完成短信登录，请稍后再试"),
    )
    for pattern, message in messages:
        if await page.get_by_text(re.compile(pattern)).first.is_visible():
            raise DoubaoLoginError(message)
    wrong = await page.get_by_text(re.compile("验证码(?:输入)?(?:错误|有误|不正确|不匹配)")).first.is_visible()
    if wrong and not allow_wrong:
        raise DoubaoLoginError("短信验证码错误，请重新添加")
    return wrong


@dataclass(frozen=True)
class _CodeForm:
    inputs: "Locator"
    length: int | None
    auto_submit: bool = False


async def _code_boxes(dialog) -> _CodeForm | None:
    # 仅在登录弹窗的验证码步骤查找单框或分格输入框，排除手机号、密码等输入项。
    if dialog is None:
        return None
    # 官网的六格组件只有一个透明的键盘输入框，填满后由组件直接验证。
    component = dialog.locator('[data-testid="code_input"]:visible')
    if await component.count():
        field = component.locator('input:enabled:not([readonly], [type="hidden"], [type="password"])')
        if await field.count() != 1:
            return None
        length = await component.locator(".char-input").count()
        return _CodeForm(field, length if length in (4, 5, 6) else 6, auto_submit=True)
    marked = dialog.locator('input[placeholder*="验证码"]:visible, input[autocomplete="one-time-code"]:visible')
    if not await marked.count() and not await dialog.get_by_text(re.compile("验证码")).first.is_visible():
        return None
    selector = ('input:visible:is(:not([type]), [type="text"], [type="tel"], [type="number"], [placeholder*="验证码"], '
                '[autocomplete="one-time-code"]):not([data-testid="login_phone_number_input"], '
                '[placeholder*="手机号"], [readonly], [disabled])')
    inputs = dialog.locator(selector)
    count = await inputs.count()
    if count == 1:
        limit = await inputs.first.get_attribute("maxlength", timeout=2000)
        return _CodeForm(inputs, int(limit) if limit in ("4", "5", "6") else None)
    if count in (4, 5, 6) and await dialog.locator(selector + '[maxlength="1"]').count() == count:
        return _CodeForm(inputs, count)
    return None


def _is_doubao_post(request, endpoints):
    if request.method != "POST":
        return False
    url = urlsplit(request.url)
    return (url.scheme == "https" and (url.hostname or "").endswith(".doubao.com")
            and url.path.rstrip("/").rsplit("/", 1)[-1] in endpoints)


async def _start_sms(page, phone, control):
    # 部分布局在「下一步」时直接发码。即使按钮仍在，也不能再发一次。
    allow_send = True

    def can_send():
        return allow_send

    def observe(request):
        nonlocal allow_send
        if _is_doubao_post(request, ("send_code", "send_sms")):
            allow_send = False

    page.on("request", observe)
    try:
        if not await _request_sms(page, phone, control, can_send=can_send):
            allow_send = False
        return await _wait_for_sms(page, phone, can_send=can_send, trace=control.phone_trace)
    finally:
        page.remove_listener("request", observe)


async def _wait_for_sms(page, phone, *, can_send, trace):
    from patchright.async_api import Error as BrowserError

    deadline = time.monotonic() + 30
    clicked = False
    while time.monotonic() < deadline:
        _check_page(page)
        await _check_errors(page)
        dialog = await official._find_login_dialog(page)
        if dialog is not None:
            # 部分页面在「下一步」后单独显示首次发送按钮。永不点击重新发送或倒计时。
            send = dialog.get_by_role("button", name=re.compile("^(获取|发送)(短信)?验证码$")).first
            if not clicked and can_send() and await send.is_visible() and await send.is_enabled():
                state = await _form_state(dialog, phone, separate=True)
                _check_page(page)
                if not can_send():
                    continue  # 核对时已收到发码请求
                if trace:
                    trace.record("phone_form", entry="separate", state=state)
                if state != "ready":
                    raise DoubaoLoginError(_FORM_ERRORS[state])
                clicked = True
                try:
                    # can_send 为真要求上一步已取得许可并成功点击，整次任务只申请一次许可。
                    await send.click(timeout=3000)
                except BrowserError as exc:
                    if page.is_closed() or official._is_closed_error(exc):
                        raise WindowClosed("豆包登录窗口已关闭，未添加账号") from None
                    if trace:
                        trace.record("interrupted", source="send")
            else:
                boxes = await _code_boxes(dialog)
                if boxes:
                    return boxes.length
        await asyncio.sleep(0.4)
    if clicked or not can_send():
        raise DoubaoLoginError("豆包短信请求结果未确认，未自动重发，请先检查手机短信")
    raise DoubaoLoginError("豆包未进入短信验证页，请检查网络或改用扫码登录")


async def _verify_sms(page, code: str, *, retry=False):
    _check_page(page)
    await _check_errors(page, allow_wrong=retry)
    dialog = await official._find_login_dialog(page)
    boxes = await _code_boxes(dialog)
    if not boxes or (boxes.length and boxes.length != len(code)):
        raise DoubaoLoginError("豆包验证码页面已变化，请重新添加")
    inputs = boxes.inputs
    if boxes.auto_submit:
        # 不点击组件背后的登录按钮，也不在官网跳转时重复提交。
        if await inputs.input_value(timeout=2000):
            if not retry:
                raise DoubaoLoginError("豆包验证码输入框已有内容，请重新添加")
            await inputs.fill("", timeout=2000)
            if await inputs.input_value(timeout=2000):
                raise DoubaoLoginError("无法清空上一次验证码，请重新添加")
        _check_page(page)
        await inputs.press_sequentially(code, delay=45, timeout=3000)
        return
    if await inputs.count() == 1:
        await inputs.first.fill(code, timeout=3000)
    else:
        for index, digit in enumerate(code):
            await inputs.nth(index).fill(digit, timeout=3000)
    # 分格表单通常在最后一位输入时自动提交，不再按回车或重试。
    submit = dialog.get_by_role("button", name=re.compile(r"^(登录|验证|确认登录|下一步|登录\s*[/／]\s*注册)$")).first
    if await submit.is_visible() and await submit.is_enabled(timeout=1000):
        await submit.click(timeout=3000)


class _SmsReply:
    """只识别本轮用户输入产生的校验请求。旧提示未消失时不能误判下一轮。"""

    def __init__(self):
        self.request = self.response = None
        self.wrong = False
        self.unconfirmed_2046 = False

    def sent(self, request):
        if _is_doubao_post(request, ("sms_login", "sms_login_only")):
            self.request = request

    def received(self, response):
        if self.request is not None and response.request is self.request:
            self.response = response

    async def rejected(self):
        if self.response is not None:
            response, self.response = self.response, None
            try:
                payload = await asyncio.wait_for(response.json(), 1.5)
                data = payload.get("data") or {}
                code = str(data.get("error_code")) if response.status == 200 else ""
                self.wrong = code == "1202"
                self.unconfirmed_2046 = code == "2046"
            except Exception:
                self.wrong = False
        return self.wrong


async def _wait_for_result(context, page, control: LoginControl, interrupted: str, reply, retry, window_timeout):
    mfa = PhoneMfa(control)
    try:
        return await _confirm(context, page, control, interrupted, reply, retry, window_timeout, mfa)
    finally:
        mfa.clear()


async def _confirm(context, page, control, interrupted, reply, retry, window_timeout, mfa):
    from patchright.async_api import Error as BrowserError

    control.stage("正在等待豆包确认登录")
    until = time.monotonic() + (8 if interrupted else 30)
    previous = None
    fresh = not retry
    while time.monotonic() < until:
        try:
            cookies = await context.cookies(DOUBAO.chat_url)
            if control.phone_trace:
                keys = [key for key in official._SETTLE_COOKIES
                        if any(c.get("name") == key and c.get("value") for c in cookies)]
                if keys != previous:
                    control.phone_trace.record("cookies", present=keys)
                    previous = keys
            if DOUBAO.signed_in(cookies):
                mfa.clear()
                return await official._collect_settled_cookies(context, page, cookies, notify=control.stage)
            _check_page(page)
            wrong = await _check_errors(page, allow_wrong=True)
            if not wrong:
                fresh = True
            if await reply.rejected() or (wrong and fresh and reply.request is None):
                if await _code_boxes(await official._find_login_dialog(page)):
                    return None
                raise DoubaoLoginError("短信验证码错误，验证页面已关闭，请重新添加")
            if reply.unconfirmed_2046 and await mfa.poll(page):
                # 只在首次识别到官网扫码验证组件时延长一次。刷新码图不重置期限。
                until = time.monotonic() + official.LOGIN_SECONDS
                window_timeout.reschedule(asyncio.get_running_loop().time() + official.LOGIN_SECONDS
                                          + official.SETTLE_MAX_SECONDS + 4)
        except BrowserError as exc:
            if page.is_closed() or official._is_closed_error(exc):
                raise WindowClosed("豆包登录窗口已关闭，未添加账号") from None
            # 重新加载期间 DOM 可能暂时不可读。只继续查询，绝不重填或重发。
            if control.phone_trace and not interrupted:
                control.phone_trace.record("interrupted", source="confirm")
            interrupted = "核对登录结果时豆包页面暂时不可用"
        await asyncio.sleep(1.2 if mfa.state else 0.4)
    if mfa.state:
        raise official.LoginTimeout("豆包新设备扫码验证超时，未确认登录，请重新添加")
    # 没有匹配的验证组件时，仍以实际登录态为准，不切换为普通扫码登录。
    if reply.unconfirmed_2046:
        raise DoubaoLoginError("豆包短信登录返回 2046，未确认登录，请在官网查看提示或改用扫码登录")
    if interrupted:
        raise DoubaoLoginError(f"{interrupted}，未确认登录，请重新添加或改用扫码登录")
    raise DoubaoLoginError("豆包未确认登录，请重新添加或改用扫码登录")


async def doubao_phone_flow(name: str, phone: str, control: LoginControl, *, relogin=False) -> list[dict]:
    from patchright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout

    trace = control.phone_trace
    replace_proxy = control.replace_phone_proxy
    control.replace_phone_proxy = None
    async with AsyncExitStack() as stack:
        window_timeout = asyncio.timeout(None)

        async def open_page():
            return await stack.enter_async_context(official.doubao_page(
                name, control.stage, method="手机号", on_page=trace.attach if trace else None, relogin=relogin,
                window_timeout=window_timeout,
                **({"worker_proxy": control.worker_proxy} if hasattr(control, "worker_proxy") else {})))

        # 只在进入浏览器上下文、等待首页首响时换一次。整个发码流程在异常捕获范围之外。
        try:
            context, page = await open_page()
        except official.ProxyOpenTimeout:
            if relogin or not replace_proxy:
                raise
            if trace:
                trace.record("proxy_open_timeout")
            control.stage("代理打开豆包首页超时，正在更换代理重试，尚未发送短信")
            replacement = await replace_proxy()
            if trace:
                trace.proxy_switched(replacement)
            try:
                context, page = await open_page()
            except official.ProxyOpenTimeout:
                if trace:
                    trace.record("proxy_open_timeout")
                raise DoubaoLoginError("更换代理后访问豆包首页仍超时，未发送短信，请稍后重试") from None

        deadline = time.monotonic() + official.LOGIN_SECONDS
        length = await _start_sms(page, phone, control)
        if trace:
            trace.record("code_form", digits=length)
        retry = False
        while True:
            # 每次仅受理一次人工输入。继续使用原窗口、原短信和原到期时间。
            task = asyncio.current_task()

            def closed(*_):
                task.cancel()

            page.on("close", closed)
            try:
                prompt = "验证码错误，请重新输入本次短信验证码" if retry else "请输入本人手机收到的豆包短信验证码"
                code = await control.ask("code", prompt, deadline - time.monotonic(), code_length=length)
            finally:
                page.remove_listener("close", closed)
            if retry:
                control.update(code_retry=False, screenshot=None)
            control.stage("正在向豆包提交短信验证码")
            reply = _SmsReply()
            page.on("request", reply.sent)
            page.on("response", reply.received)
            try:
                interrupted = ""
                try:
                    if retry:
                        await _verify_sms(page, code, retry=True)
                    else:
                        await _verify_sms(page, code)
                except BrowserTimeout:
                    interrupted = "豆包验证码输入或提交超时"
                except BrowserError:
                    interrupted = "提交验证码时豆包页面已切换或连接中断"
                finally:
                    code = ""
                if trace:
                    if interrupted:
                        trace.record("interrupted", source="submit", timeout="超时" in interrupted)
                    else:
                        trace.record("input_complete")
                result = await _wait_for_result(context, page, control, interrupted, reply, retry, window_timeout)
            finally:
                page.remove_listener("request", reply.sent)
                page.remove_listener("response", reply.received)
            if result is not None:
                return result
            if trace:
                trace.record("wrong_code", source="sms_login" if reply.wrong else "page")
                await trace.snapshot(retry=True)
                control.update(screenshot=trace.screenshot, screenshot_index=trace.screenshot_index)
            del reply
            _check_page(page)
            control.update(code_retry=True)
            retry = True
