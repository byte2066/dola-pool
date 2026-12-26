"""本人在管理面板发起并完成一次豆包官网短信登录。"""
import asyncio
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import doubao_login as official
from .doubao_login import DoubaoLoginError, WindowClosed
from .login.interaction import LoginControl
from .login.platforms import DOUBAO

if TYPE_CHECKING:
    from patchright.async_api import Locator


def _check_page(page):
    if page.is_closed():
        raise WindowClosed("豆包登录窗口已关闭，未添加账号")
    if not page.url.startswith("https://www.doubao.com/"):
        raise DoubaoLoginError("登录页已离开豆包官网，已停止手机号登录")


async def _request_sms(page, phone: str, control: LoginControl):
    control.stage("正在打开豆包手机号登录页")
    deadline = time.monotonic() + official.OPEN_DIALOG_SECONDS
    while not await official._try_login_dialog(page, click_login=True, prefer_qr=False):
        _check_page(page)
        if time.monotonic() >= deadline:
            raise DoubaoLoginError("未找到豆包登录框，请检查网络或改用扫码登录")
        await asyncio.sleep(0.5)
    _check_page(page)
    dialog = await official._find_login_dialog(page)
    field = dialog.get_by_test_id("login_phone_number_input")
    if not await field.is_visible():
        await dialog.get_by_role("button", name="手机号登录", exact=True).click(timeout=5000)
    await field.wait_for(state="visible", timeout=5000)
    country = dialog.get_by_test_id("login_country_code_select")
    if (await country.inner_text(timeout=3000)).strip() != "+86":
        raise DoubaoLoginError("官网当前区号不是 +86，未发送短信")
    _check_page(page)
    await field.fill(phone, timeout=3000)
    # 仅在面板提交 terms_accepted=true 时同步官网协议选项。
    agreement = dialog.get_by_test_id("login_agreement_check")
    if not await agreement.is_checked(timeout=3000):
        await agreement.click(timeout=3000)
    if not await agreement.is_checked(timeout=3000):
        raise DoubaoLoginError("豆包官网未确认协议，未发送短信")
    _check_page(page)
    control.stage("正在向豆包官网请求短信验证码")
    await dialog.get_by_test_id("login_next_button").click(timeout=5000)


async def _check_errors(page):
    # 仅识别已知提示，不把可能带有手机号或验证码的网页原文写入任务。
    if await page.locator('#captcha_container:visible, iframe[src*="captcha"]:visible').count() or (
            await page.get_by_text(re.compile("请完成安全验证|请完成下列验证|拖动滑块|请依次点击")).first.is_visible()):
        raise DoubaoLoginError("豆包要求额外安全验证，请在官网完成验证或改用扫码登录")
    messages = (
        ("操作频繁|过于频繁|次数已达上限", "豆包限制了本次操作，请稍后再试"),
        ("手机号.*(?:错误|不正确|无效)|请输入正确的手机号", "请检查手机号后重新添加"),
        ("验证码(?:输入|已|已经)?(?:错误|有误|失效|过期|不正确)", "短信验证码错误或已失效，请重新添加"),
        ("发送失败|获取验证码失败|登录失败", "豆包未能完成短信登录，请稍后再试"),
    )
    for pattern, message in messages:
        if await page.get_by_text(re.compile(pattern)).first.is_visible():
            raise DoubaoLoginError(message)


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


async def _wait_for_sms(page):
    deadline = time.monotonic() + 30
    requested = False
    while time.monotonic() < deadline:
        _check_page(page)
        await _check_errors(page)
        dialog = await official._find_login_dialog(page)
        if dialog is not None:
            # 部分页面在「下一步」后单独显示首次发送按钮。永不点击重新发送或倒计时。
            send = dialog.get_by_role("button", name=re.compile("^(获取|发送)(短信)?验证码$")).first
            if not requested and await send.is_visible() and await send.is_enabled():
                requested = True
                await send.click(timeout=3000)
            else:
                boxes = await _code_boxes(dialog)
                if boxes:
                    return boxes.length
        await asyncio.sleep(0.4)
    raise DoubaoLoginError("豆包未进入短信验证页，请检查网络或改用扫码登录")


async def _verify_sms(page, code: str):
    _check_page(page)
    await _check_errors(page)
    dialog = await official._find_login_dialog(page)
    boxes = await _code_boxes(dialog)
    if not boxes or (boxes.length and boxes.length != len(code)):
        raise DoubaoLoginError("豆包验证码页面已变化，请重新添加")
    inputs = boxes.inputs
    if boxes.auto_submit:
        # 不点击组件背后的登录按钮，也不在官网跳转时重复提交。
        if await inputs.input_value(timeout=2000):
            raise DoubaoLoginError("豆包验证码输入框已有内容，请重新添加")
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


async def _wait_for_result(context, page, control: LoginControl, interrupted: str):
    from patchright.async_api import Error as BrowserError

    control.stage("正在等待豆包确认登录")
    until = time.monotonic() + (8 if interrupted else 30)
    while time.monotonic() < until:
        try:
            cookies = await context.cookies(DOUBAO.chat_url)
            if DOUBAO.signed_in(cookies):
                return await official._collect_settled_cookies(context, page, cookies, notify=control.stage)
            _check_page(page)
            await _check_errors(page)
        except BrowserError as exc:
            if page.is_closed() or official._is_closed_error(exc):
                raise WindowClosed("豆包登录窗口已关闭，未添加账号") from None
            # 重新加载期间 DOM 可能暂时不可读。只继续查询，绝不重填或重发。
            interrupted = "核对登录结果时豆包页面暂时不可用"
        await asyncio.sleep(0.4)
    if interrupted:
        raise DoubaoLoginError(f"{interrupted}，未确认登录，请重新添加或改用扫码登录")
    raise DoubaoLoginError("豆包未确认登录，请重新添加或改用扫码登录")


async def doubao_phone_flow(name: str, phone: str, control: LoginControl, *, relogin=False) -> list[dict]:
    from patchright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout

    async with official.doubao_page(name, control.stage, method="手机号", **({"relogin": True} if relogin else {})) as (context, page):
        deadline = time.monotonic() + official.LOGIN_SECONDS
        await _request_sms(page, phone, control)
        length = await _wait_for_sms(page)
        # 有头模式关闭官网窗口时，立即结束等待并释放加号队列。
        task = asyncio.current_task()

        def closed(*_):
            task.cancel()

        page.on("close", closed)
        try:
            code = await control.ask("code", "请输入本人手机收到的豆包短信验证码",
                                     deadline - time.monotonic(), code_length=length)
        finally:
            page.remove_listener("close", closed)
        control.stage("正在向豆包提交短信验证码")
        # 输完最后一位就可能发生导航。即便输入或按钮操作因此中断，也要先核实官网结果。
        interrupted = ""
        try:
            await _verify_sms(page, code)
        except BrowserTimeout:
            interrupted = "豆包验证码输入或提交超时"
        except BrowserError:
            interrupted = "提交验证码时豆包页面已切换或连接中断"
        finally:
            code = ""
        return await _wait_for_result(context, page, control, interrupted)
