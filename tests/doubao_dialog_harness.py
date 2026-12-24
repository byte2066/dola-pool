"""独立进程中的本地豆包登录布局测试，不请求外部页面。"""
import asyncio
import base64
import json
import os
import sys
from pathlib import Path

from patchright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dola_pool.identity import doubao_login


async def check_sms(browser):
    """所有请求均由本地 HTML 响应，测试号码不会离开进程。"""
    from contextlib import asynccontextmanager
    from unittest.mock import patch

    from patchright.async_api import Error as BrowserError

    from dola_pool.identity import doubao_phone
    from dola_pool.identity.doubao_phone import doubao_phone_flow
    from dola_pool.identity.login.interaction import LoginControl

    html = """
      <button data-testid="to_login_button" onclick="login.hidden=false">登录</button>
      <section id="login" data-testid="login_content" hidden>
        <button data-testid="qrcode_switcher" onclick="this.closest('section').remove()">扫码登录</button>
        <button onclick="phoneForm.hidden=false;this.remove()">手机号登录</button>
        <div id="phoneForm" hidden>
          <div data-testid="login_country_code_select">+86</div>
          <input id="phone" data-testid="login_phone_number_input" placeholder="请输入手机号">
          <button id="agree" role="checkbox" aria-checked="false" data-testid="login_agreement_check"
            onclick="this.setAttribute('aria-checked','true')">已阅读并同意</button>
          <button data-testid="login_next_button" onclick="send()">下一步</button>
        </div>
      </section>
      <script>
        let sent=0;
        function send(){
          if(phone.value!=='10000000000'||agree.getAttribute('aria-checked')!=='true'||++sent!==1){
            login.textContent='发送失败';return;
          }
          login.innerHTML=FORM;
        }
        function verify(){
          const code=Array.from(login.querySelectorAll('input'),i=>i.value).join('');
          if(!['012345','0123'].includes(code)){login.textContent='验证码错误 '+code;return;}
          function complete(){
            document.cookie='sessionid=fake; Path=/';
            login.remove();
          }
          if(login.querySelector('[data-testid=code_input]')){
            // 自动提交与弹窗退场重叠时，通用的“登录”按钮已不可操作。
            login.style.pointerEvents='none';
            setTimeout(complete,250);
          }else complete();
        }
      </script>"""
    single = '验证码将在 60 秒后过期<input maxlength="6" placeholder="请输入验证码"><button onclick="verify()">登录</button>'
    split = '短信验证码' + '<input maxlength="1" oninput="if(this===login.lastElementChild)verify()">' * 4
    # 官网 code_input 组件用一个透明输入框接收键盘事件，显示格只有样式，没有独立输入框。
    official = (
        '短信验证码<div data-testid="code_input" style="position:relative">'
        + '<span class="char-input" style="display:inline-block;width:40px;height:48px"></span>' * 6
        + '<div style="position:absolute;left:0;top:0;opacity:0;pointer-events:none">'
          '<input inputmode="decimal" autofocus oninput="if(this.value.length===6)verify()">'
          '</div></div><button onclick="login.textContent=\'登录失败\'">登录</button>'
    )

    @asynccontextmanager
    async def window(platform, proxy, *, headless):
        context = await browser.new_context(offline=True, service_workers="block")
        try:
            await context.route("**/*", lambda route: route.fulfill(
                content_type="text/html; charset=utf-8", body=html.replace("FORM", json.dumps(form))))
            yield context
        finally:
            await context.close()

    open_page = doubao_login._open_login

    async def local_page(page, stage, *, via_proxy):
        assert not await page.evaluate("navigator.onLine")
        await open_page(page, stage, via_proxy=via_proxy)
        await page.locator("#phoneForm").wait_for(state="attached", timeout=2000)

    def update(**fields):
        challenge = fields.get("challenge")
        if challenge:
            assert challenge["kind"] == "code" and challenge.get("code_length", 6) == len(code)
            control.submit(challenge["id"], code)

    with patch.object(doubao_login, "_open_login", local_page), patch.object(
            doubao_login, "login_window", window), patch.object(
            doubao_login, "proxy_kwargs_for", lambda _: None), patch.object(
            doubao_login, "SETTLE_MAX_SECONDS", 0):
        for form, code, error in [(official, "012345", ""), (single, "012345", ""), (split, "0123", ""),
                                  (single, "654321", "验证码错误"), ("请完成安全验证", "", "额外安全验证")]:
            control = LoginControl(update)
            try:
                cookies = await asyncio.wait_for(doubao_phone_flow("sms_example", "10000000000", control), 6)
            except doubao_login.DoubaoLoginError as exc:
                assert error and error in str(exc) and (not code or code not in str(exc)), str(exc)
            else:
                assert not error and any(c["value"] == "fake" for c in cookies)
            assert not control.challenge_id

        # 官网已开始验证，但浏览器在返回输入结果时遇到导航，不能再向官网提交第二次。
        form, code = official, "012345"
        submit = doubao_phone._verify_sms
        submitted = 0

        async def submit_then_navigate(page, value):
            nonlocal submitted
            submitted += 1
            await submit(page, value)
            raise BrowserError("Execution context was destroyed")

        with patch.object(doubao_phone, "_verify_sms", submit_then_navigate):
            cookies = await asyncio.wait_for(doubao_phone_flow("sms_example", "10000000000", control), 6)
            assert submitted == 1 and any(c["value"] == "fake" for c in cookies)


async def run():
    async with async_playwright() as pw:
        executable = os.environ.get("DOLA_TEST_CHROMIUM")
        if not Path(executable or pw.chromium.executable_path).exists():
            raise SystemExit(77)
        browser = await pw.chromium.launch(headless=True, executable_path=executable,
                                           args=["--disable-background-networking"])
        page = await browser.new_page()
        # 首屏 HTML 已返回，延迟脚本仍未完成时也要开始等待登录入口。
        release = asyncio.Event()

        async def respond(route):
            if route.request.resource_type == "script":
                await release.wait()
                await route.fulfill(content_type="application/javascript", body="")
            else:
                await route.fulfill(content_type="text/html",
                                    body='<script defer src="/slow.js"></script><main>加载中</main>')

        await page.route("**/*", respond)
        await asyncio.wait_for(doubao_login._open_login(page, print, via_proxy=False), timeout=4)
        release.set()
        await page.wait_for_load_state("domcontentloaded", timeout=4000)
        await page.set_content('<main>有什么我能帮你的吗？</main>')
        assert not await doubao_login._try_login_dialog(page, click_login=True)
        await page.set_content("""
            <button data-testid="to_login_button" onclick="document.querySelector('section').hidden=false">登录</button>
            <div role="dialog" style="position:fixed;inset:0">下载电脑版
              <button aria-label="关闭" onclick="this.parentElement.remove()">×</button>
            </div>
            <section role="dialog" data-testid="login_content" hidden>手机号登录
              <div data-testid="qrcode_image" hidden>隐藏占位</div>
              <div data-testid="qrcode_switcher" style="width:56px;height:56px;clip-path:polygon(0 0,100% 0,100% 100%)"
                onclick="this.nextElementSibling.hidden=false"></div>
              <div data-testid="qrcode_image" hidden style="width:160px;height:160px;background:#fff;border:4px solid #000">扫码登录</div>
            </section>
        """)
        assert await doubao_login._try_login_dialog(page, click_login=True)
        assert await page.get_by_text("扫码登录").is_visible()
        assert not await page.get_by_text("下载电脑版").is_visible()
        png = await doubao_login._capture_qr_image(page)
        assert png and png.startswith(b"\x89PNG\r\n\x1a\n")
        # 在真实浏览器中交错两次取码，第一轮的轮询在第二轮之后才返回。
        state, job = {}, {}
        doubao_login._attach_qr_network_hooks(page, state, job.update)
        pending, deliver = asyncio.Event(), asyncio.Event()

        async def qr_response(route):
            if "check_qrconnect" in route.request.url:
                pending.set()
                await deliver.wait()
                await route.fulfill(json={"data": {"status": "5"}})
            else:
                await route.fulfill(json={"data": {"qrcode": base64.b64encode(png).decode()}})

        await page.route("**/passport/web/**", qr_response)
        fetch = "() => fetch('/passport/web/get_qrcode/').then(r => r.json())"
        await page.evaluate(fetch)
        old = asyncio.create_task(page.evaluate("() => fetch('/passport/web/check_qrconnect/').then(r => r.json())"))
        await asyncio.wait_for(pending.wait(), timeout=3)
        doubao_login._invalidate_qr(state, None)
        await page.evaluate(fetch)
        deliver.set()
        await old
        await page.wait_for_load_state()
        assert state["data_url"].startswith("data:image/png;base64,")
        assert job["qr_get"]["http"] == 200 and not job["qr_scan"]
        await check_sms(browser)
        await browser.close()


if __name__ == "__main__":
    asyncio.run(run())
