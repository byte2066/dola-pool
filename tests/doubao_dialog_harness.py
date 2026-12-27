"""独立进程中的本地豆包登录布局测试，不请求外部页面。"""
import asyncio
import base64
import json
import os
import sys
import tempfile
from pathlib import Path

from patchright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dola_pool.identity import doubao_login


async def check_phone_media_filter(browser):
    """浏览器应直接复用缓存，而且按请求类型拦截没有扩展名的视频。"""
    hits = []

    async def respond(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            hits.append(headers.split(b" ")[1])
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n"
                         b"Connection: close\r\nCache-Control: public, max-age=60\r\n\r\nok")
            await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        page = await browser.new_page()
        try:
            await doubao_login._limit_login_media(page.context, page, phone=True)
            await page.goto(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/")
            await page.evaluate("""async () => {
              for (let i = 0; i < 2; i++) await fetch('/login.js').then(r => r.text());
              const video = document.createElement('video');
              await new Promise(resolve => {
                video.onerror = resolve;
                video.src = '/clip';
                video.load();
              });
            }""")
            assert hits.count(b"/login.js") == 1 and b"/clip" not in hits, hits
        finally:
            await page.close()


async def check_sms(browser):
    """所有请求均由本地 HTML 响应，测试号码不会离开进程。"""
    from contextlib import asynccontextmanager
    from unittest.mock import patch

    from patchright.async_api import Error as BrowserError

    from dola_pool.identity import doubao_phone
    from dola_pool.identity.doubao_phone import doubao_phone_flow
    from dola_pool.identity.login.interaction import LoginControl
    from dola_pool.identity.login.phone_diagnostics import PhoneDiagnostics
    from dola_pool.network import proxy_store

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
            if "tryCode()" in form:
                await context.route("**/passport/web/sms_login/", login_response)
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

    with tempfile.TemporaryDirectory() as tmp, patch.object(
            proxy_store, "DB_PATH", Path(tmp) / "pool.db"), patch.object(
            doubao_login, "_open_login", local_page), patch.object(
            doubao_login, "login_window", window), patch.object(
            doubao_login, "proxy_kwargs_for", lambda _: None), patch.object(
            doubao_login, "SETTLE_MAX_SECONDS", 0):
        for form, code, error in [(official, "012345", ""), (single, "012345", ""), (split, "0123", ""),
                                  (single, "654321", "验证码错误"), ("请完成安全验证", "", "额外安全验证")]:
            control = LoginControl(update)
            control.phone_trace = PhoneDiagnostics("10000000000")
            try:
                cookies = await asyncio.wait_for(doubao_phone_flow("sms_example", "10000000000", control), 6)
            except doubao_login.DoubaoLoginError as exc:
                assert error and error in str(exc) and (not code or code not in str(exc)), str(exc)
            else:
                assert not error and any(c["value"] == "fake" for c in cookies)
            assert not control.challenge_id
            assert control.phone_trace.page is None and control.phone_trace.sampler.done()
            png = Path(tmp) / "phone_diagnostics" / (control.phone_trace.attempt + ".png")
            if error:
                assert control.phone_trace.screenshot == "saved"
                assert png.read_bytes().startswith(b"\x89PNG") and png.stat().st_mode & 0o077 == 0
            else:
                assert not png.exists()
        log = next((Path(tmp) / "phone_diagnostics").glob("*.log"))
        events = [json.loads(line) for line in log.read_text().splitlines()]
        assert sum(e["event"] == "final_page" for e in events) == 5
        assert any(e.get("present") == ["sessionid"] for e in events)
        assert any("验证码错误" in e.get("hints", []) for e in events)
        assert any("安全验证" in e.get("hints", []) for e in events)
        assert all(secret not in log.read_text() for secret in ("10000000000", "fake", '"012345"', '"654321"'))

        # 点击协议时受控组件重建输入框。旧实现只等灰色的“下一步”超时。
        original_html = html
        form, code = single, "012345"
        html = original_html + """
        <script>
          const nextBtn=document.querySelector('[data-testid=login_next_button]');
          agree.addEventListener('click',()=>{
            phone.replaceWith(phone.cloneNode());
            phone.value='';
            nextBtn.disabled=true;
          });
          phoneForm.oninput=e=>{
            if(e.data?.length===1 && phone.value.length===11) nextBtn.disabled=false;
          };
        </script>"""
        control = LoginControl(update)
        control.phone_trace = PhoneDiagnostics("10000000000")
        cookies = await asyncio.wait_for(doubao_phone_flow("sms_example", "10000000000", control), 9)
        assert any(c["value"] == "fake" for c in cookies)
        events = [json.loads(line) for line in log.read_text().splitlines()]
        assert [(e["entry"], e["state"]) for e in events if e["attempt"] == control.phone_trace.attempt
                and e["event"] == "phone_form"] == [("fill", "empty"), ("keyboard", "ready")]
        html = original_html

        # 按钮可点也不能发送到错误号码或区号。持续禁用不能强制点，诊断不记录号码。
        async with window(None, None, headless=True) as context:
            page = await context.new_page()
            # 页面需要 1 秒校验完整号码。首次输入正确时不可在 700ms 主动清空打断校验。
            await page.goto(doubao_login.DOUBAO_CHAT)
            await page.add_script_tag(content="""
              const nextBtn=phoneForm.lastElementChild;
              nextBtn.disabled=true;
              window.edits=0;
              phone.oninput=()=>{
                if (++window.edits===1) setTimeout(()=>nextBtn.disabled=false,1000);
              };
            """)
            assert await asyncio.wait_for(doubao_phone._start_sms(
                page, "10000000000", LoginControl(update)), 4) == 6
            assert await page.evaluate("[window.edits,sent]", isolated_context=False) == [1, 1]

            # 区号控件先显示默认 +86，父表单随后才收到区号。过早输入会把空区号和号码
            # 一起写回，按钮一直禁用。若首帧替换了控件，新控件也要等待自己的初始化。
            delayed_region = """
            <script>
              const nextBtn=phoneForm.lastElementChild;
              nextBtn.disabled=true;
              let region, early=false;
              window.edits=0;
              function mount(){
                phone.focus();
                requestAnimationFrame(()=>requestAnimationFrame(()=>setTimeout(()=>{
                  if(!early) region='+86';
                },0)));
              }
              document.querySelector('button[onclick*="phoneForm.hidden"]').addEventListener('click',()=>{
                if(REPLACE) requestAnimationFrame(()=>{phone.replaceWith(phone.cloneNode());mount()});
                else mount();
              });
              phoneForm.oninput=()=>{
                window.edits++;
                if(!region) early=true;
                phone.defaultValue=phone.value;
                nextBtn.disabled=!(region&&phone.value);
              };
            </script>"""
            for replace in (False, True):
                html = original_html + delayed_region.replace("REPLACE", json.dumps(replace))
                await page.goto(doubao_login.DOUBAO_CHAT)
                stages = []
                control = LoginControl(lambda **kw: stages.append(kw.get("stage")))
                with patch.object(doubao_phone, "_FORM_RECHECK_MS", 300):
                    assert await asyncio.wait_for(doubao_phone._start_sms(
                        page, "10000000000", control), 4) == 6
                assert await page.evaluate("[early,window.edits,sent]", isolated_context=False) == [False, 1, 1]
                assert not any("重新加载" in stage for stage in stages)
            html = original_html

            # 首次页面的按钮卡死，号码、协议仍然正确。只允许在发码前重开一次。
            await page.goto(doubao_login.DOUBAO_CHAT)
            await page.add_script_tag(content="phoneForm.lastElementChild.disabled=true")
            control = LoginControl(update)
            control.phone_trace = PhoneDiagnostics("10000000000")
            with patch.object(doubao_phone, "_FORM_RECHECK_MS", 250):
                assert await asyncio.wait_for(doubao_phone._start_sms(page, "10000000000", control), 5) == 6
            assert await page.evaluate("sent", isolated_context=False) == 1
            events = [json.loads(line) for line in log.read_text().splitlines()]
            assert [(e["entry"], e["state"]) for e in events if e["attempt"] == control.phone_trace.attempt
                    and e["event"] == "phone_form"] == [("fill", "disabled"), ("reopen", "ready")]

            # 已开始发码或已显示安全提醒时，不能刷新丢失现场或发起第二次申请。
            for request_sent in (True, False):
                await page.goto(doubao_login.DOUBAO_CHAT)
                await page.add_script_tag(content="""
                  phoneForm.lastElementChild.disabled=true;
                  agree.addEventListener('click',()=>{
                    if (SENT) fetch('/passport/web/send_code/',{method:'POST'}).then(()=>{
                      phoneForm.insertAdjacentHTML('afterend','<input placeholder="短信验证码" maxlength="6">');
                    });
                    else login.insertAdjacentHTML('afterbegin','<div>请完成安全验证</div>');
                  });
                """.replace("SENT", json.dumps(request_sent)))
                with patch.object(doubao_phone, "_FORM_RECHECK_MS", 250):
                    try:
                        assert await asyncio.wait_for(doubao_phone._start_sms(
                            page, "10000000000", LoginControl(update)), 4) == 6
                    except doubao_login.DoubaoLoginError as exc:
                        assert not request_sent and "额外安全验证" in str(exc), str(exc)
                    else:
                        assert request_sent
                assert await page.evaluate("sent", isolated_context=False) == 0
                assert await page.locator("#phoneForm").is_visible()

            for script, reason in [
                ("phone.oninput=()=>{phone.value='13900000000'}", "不一致"),
                ("agree.addEventListener('click',()=>phoneForm.firstElementChild.innerText='+1')", "区号"),
                ("agree.onclick=()=>{}", "未确认协议"),
                ("phoneForm.lastElementChild.remove()", "未找到唯一"),
                ("phoneForm.lastElementChild.disabled=true", "仍不可用"),
            ]:
                # 同样的故障在重新打开入口后依然存在。
                html = original_html + "<script>" + script + "</script>"
                await page.goto(doubao_login.DOUBAO_CHAT)
                stages = []
                control = LoginControl(lambda **data: stages.append(data.get("stage")))
                control.phone_trace = PhoneDiagnostics("10000000000")
                with patch.object(doubao_phone, "_FORM_RECHECK_MS", 200):
                    try:
                        await doubao_phone._start_sms(page, "10000000000", control)
                    except doubao_login.DoubaoLoginError as exc:
                        assert reason in str(exc) and "未发送短信" in str(exc), str(exc)
                    else:
                        raise AssertionError("unsafe phone form accepted")
                assert not any("请求短信" in stage for stage in stages)
                assert sum("重新加载" in stage for stage in stages) == int(reason == "仍不可用")
                assert await page.evaluate("sent", isolated_context=False) == 0
            html = original_html
            assert all(number not in log.read_text() for number in ("13900000000", "10000000000"))

            # 「下一步」直接发码或点击回执中断时，都只能读验证码页。用额外按钮检测重复点击。
            from patchright.async_api import Locator
            click = Locator.click

            async def interrupted_click(locator, *args, **kwargs):
                await click(locator, *args, **kwargs)
                if not kwargs.get("trial") and "login_next_button" in str(locator):
                    raise BrowserError("Execution context was destroyed")

            form = single + '<button onclick="login.textContent=\'发送失败\'">发送验证码</button>'
            for interrupt in (False, True):
                await page.goto(doubao_login.DOUBAO_CHAT)
                if not interrupt:
                    await page.add_script_tag(content="""
                      phoneForm.lastElementChild.onclick=()=>{
                        fetch('/passport/web/send_code/',{method:'POST'}).then(()=>send());
                      };
                    """)
                with patch.object(Locator, "click", interrupted_click if interrupt else click):
                    length = await asyncio.wait_for(doubao_phone._start_sms(
                        page, "10000000000", LoginControl(update)), 4)
                assert length == 6 and await page.evaluate("sent", isolated_context=False) == 1
            form = single
            # 独立的首次发送步骤可能保留原表单。切换步骤后号码变化时必须停止。
            for mode in ("changed", "retained", "unmounted"):
                await page.goto(doubao_login.DOUBAO_CHAT)
                await page.add_script_tag(content="""
                  window.clicks=0;
                  phoneForm.lastElementChild.onclick=()=>{
                    if (MODE==='changed') phone.value='13900000000';
                    const b=document.createElement('button');
                    b.textContent='获取短信验证码';
                    b.onclick=()=>{
                      window.clicks++;
                      if (MODE==='unmounted') login.innerHTML='<input maxlength="6" placeholder="验证码">';
                      else send();
                    };
                    if (MODE==='unmounted') login.replaceChildren(b);
                    else phoneForm.appendChild(b);
                  };
                """.replace("MODE", json.dumps(mode)))
                changed = mode == "changed"
                try:
                    length = await asyncio.wait_for(doubao_phone._start_sms(
                        page, "10000000000", LoginControl(update)), 4)
                except doubao_login.DoubaoLoginError as exc:
                    assert changed and "不一致" in str(exc), str(exc)
                else:
                    assert not changed and length == 6
                assert await page.evaluate("window.clicks", isolated_context=False) == int(not changed)

        # 断网 Chromium 内模拟同一登录流程的 HTTP 200 业务拒绝和连接重置。
        async with window(None, None, headless=True) as context:
            page = await context.new_page()
            await page.goto(doubao_login.DOUBAO_CHAT)

            async def respond(route):
                if "send_code" in route.request.url:
                    await route.abort("connectionreset")
                else:
                    await route.fulfill(json={"message": "error", "data": {
                        "error_code": 1009, "description": "验证码已过期 private-token 13800000000",
                        "sessionid": "private-cookie", "code": "654321", "verify_ticket": "private-ticket"}})

            await page.route("**/passport/**", respond)
            trace = PhoneDiagnostics("13800000000", "private-proxy")
            trace.attach(page)
            await page.evaluate("""async () => {
              await fetch('/passport/web/send_code/?ticket=private-key').catch(() => {});
              await fetch('/passport/web/mobile/login/?ticket=private-key',
                         {method:'POST',body:'private-value'}).then(r => r.json());
            }""")
            await trace.detach()
            assert trace.screenshot is None
            # 浏览器已正常交回登录态。后续账号校验出错也不应误报登录窗口被关闭。
            rejected = dict(status="failed", phase="failed", error="暂时无法确认登录状态")
            trace.finish(rejected)
            assert "screenshot" not in rejected
            lines = [json.loads(line) for line in log.read_text().splitlines()]
            events = [e for e in lines if e["attempt"] == trace.attempt]
            assert any(e.get("reason") == "ERR_CONNECTION_RESET" for e in events), events
            result = next(e for e in events if e["event"] == "result")
            assert result["data.error_code"] == "1009" and result["data.has_verify_ticket"]
            assert "验证码已过期" in result["data.hints"]
            assert any(e.get("seq") == result["seq"] and e.get("http") == 200 for e in events)
            assert all(secret not in log.read_text() for secret in ("private-", "13800000000", '"654321"'))

        # 验证码输入完成后没有响应和 sessionid，模拟跨过 30 秒确认期限。
        # 只改变敏感内容，保存的两张 PNG 应逐字节相同。
        from types import SimpleNamespace
        wait_for_result = doubao_phone._wait_for_result

        async def expire(*args):
            ticks = iter((0, 1, 31))
            with patch.object(doubao_phone, "time", SimpleNamespace(monotonic=lambda: next(ticks))):
                return await wait_for_result(*args)

        shots = []
        with patch.object(doubao_phone, "_wait_for_result", expire):
            for code in ("123456", "987654"):
                form = ('<div role="alert">安全提示 1380000' + code[:4] + '</div>'
                        '<input maxlength="6" placeholder="请输入验证码"><button>登录</button>')
                control = LoginControl(update)
                control.phone_trace = PhoneDiagnostics("10000000000")
                try:
                    await doubao_phone_flow("sms_example", "10000000000", control)
                except doubao_login.DoubaoLoginError as exc:
                    assert str(exc).startswith("豆包未确认登录")
                else:
                    raise AssertionError("missing login failure")
                shots.append((log.parent / (control.phone_trace.attempt + ".png")).read_bytes())
        assert shots[0] == shots[1]

        # 真实回执 1202，保留六格组件与旧错误提示。错误两次再更正，不重发短信。
        form = official.replace("verify()", "tryCode()") + (
            '<div style="-webkit-text-fill-color:red!important">13800001111</div>'
            '<div id="feedback" role="alert"></div>')
        attempts = []
        challenges = []
        received = []
        html = html.replace("function verify(){", """
          async function tryCode(){
            const r=await fetch('/passport/web/sms_login/',{method:'POST'});
            const json=await r.json();
            if(json.data.error_code===2046) return;
            if(json.data.error_code===1202){
              document.getElementById('feedback').textContent='验证码错误，请重新输入';
            }else{
              setTimeout(()=>{document.cookie='sessionid=fake; Path=/';login.remove()},250);
            }
          }
          function verify(){""")

        async def login_response(route):
            attempts.append(True)
            await route.fulfill(json={"data": {"error_code": 1202 if len(attempts) <= 2 else 0}})

        def supply(**fields):
            if fields.get("screenshot"):
                received.append(fields["screenshot"])
            if challenge := fields.get("challenge"):
                if challenges:
                    assert "重新输入" in fields["stage"]
                    assert abs(challenge["expires_at"] - challenges[0]["expires_at"]) < 0.1
                    try:
                        control.submit(challenges[-1]["id"], "111111")
                    except ValueError:
                        pass
                    else:
                        raise AssertionError("stale challenge accepted")
                challenges.append(challenge)
                control.submit(challenge["id"], ("123456", "234567", "012345")[len(challenges)-1])

        control = LoginControl(supply)
        control.phone_trace = PhoneDiagnostics("10000000000")
        cookies = await asyncio.wait_for(doubao_phone_flow("sms_example", "10000000000", control), 10)
        assert len(challenges) == len(attempts) == 3 and received == ["saved", "saved"]
        assert any(c["value"] == "fake" for c in cookies)
        assert len(list(log.parent.glob(control.phone_trace.attempt + "*.png"))) == 2
        records = [json.loads(line) for line in log.read_text().splitlines()]
        reasons = [r["source"] for r in records if r["event"] == "wrong_code"]
        assert reasons == ["sms_login", "sms_login"], reasons
        control = LoginControl(update)

        # 只有 2046，没有二次验证。不能取普通扫码登录的二维码，也不能视为成功。
        async def unconfirmed(route):
            await route.fulfill(json={"data": {"error_code": 2046, "description": "private text"}})

        with patch.object(doubao_phone, "_wait_for_result", expire):
            login_response = unconfirmed
            code = "012345"
            form += '<div data-testid="qrcode_image"><canvas width="208" height="208"></canvas></div>'
            try:
                await doubao_phone_flow("sms_example", "10000000000", control)
            except doubao_login.DoubaoLoginError as exc:
                assert "2046" in str(exc) and "private" not in str(exc), str(exc)
            else:
                raise AssertionError("2046 without a session was accepted")

        # 同一离线窗口收到 2046 后，等待扫码、刷新失效码和手机确认。仅模拟时间跳过 31 秒。
        original_html = html
        html = html.replace("if(json.data.error_code===2046) return;", """
          if(json.data.error_code===2046){
            login.dataset.sent=String(sent);
            login.innerHTML='<main><section><h1>新设备登录验证</h1>'+
              '<div>使用已登录豆包账号 <span>测试账号</span> 的设备扫码</div>'+
              '<div id="tile"><svg width="208" height="208"><rect width="208" height="208"/></svg></div></section></main>'+
              '<div data-testid="qrcode_image"><canvas width="208" height="208"></canvas></div>';
            return;
          }""")
        import time
        offset = 0
        updates = []

        def observe(**fields):
            update(**fields)
            updates.append(fields)

        async def seen(state):
            async with asyncio.timeout(5):
                # 旧帧在刷新期间也可能短暂进入 checking，只接受当前发布的状态。
                while next((f["phone_mfa"] for f in reversed(updates) if "phone_mfa" in f), None) != state:
                    if flow.done():
                        await flow
                    await asyncio.sleep(0.03)

        clock = SimpleNamespace(monotonic=lambda: time.monotonic() + offset)
        with patch.object(doubao_phone, "time", clock):
            # 断言失败也要在临时诊断目录恢复前取消并回收所有浏览器任务。
            async with asyncio.TaskGroup() as tasks:
                for cancel in (False, True):
                    updates.clear()
                    control = LoginControl(observe)
                    control.phone_trace = PhoneDiagnostics("10000000000")
                    flow = tasks.create_task(doubao_phone_flow("sms_example", "10000000000", control))
                    await seen("scan")
                    image = next(f["qr_image"] for f in updates if f.get("phone_mfa") == "scan")
                    assert image.startswith("data:image/png;base64,") and image not in log.read_text()
                    assert not control.challenge_id
                    if cancel:
                        flow.cancel()
                        try:
                            await flow
                        except asyncio.CancelledError:
                            pass
                        else:
                            raise AssertionError("cancelled MFA continued")
                    else:
                        offset += 31
                        page = control.phone_trace.page
                        await page.evaluate("""() => {
                          window.refreshes=0;
                          tile.innerHTML+='<button><span>二维码失效</span><span>点击刷新</span></button>';
                          tile.querySelector('button').onclick=()=>{
                            window.refreshes++;tile.lastChild.remove();
                            tile.querySelector('rect').setAttribute('fill','blue');
                          }
                        }""")
                        await seen("expired")
                        async with asyncio.timeout(5):
                            while next((f["qr_image"] for f in reversed(updates) if "qr_image" in f), None) in (None, image):
                                await asyncio.sleep(0.03)
                        assert await page.evaluate("window.refreshes === 1 && login.dataset.sent === '1'")
                        # 同一个账号出现普通扫码入口或页面切换时，不能继续展示上一张码。
                        await page.evaluate("document.querySelector('main').hidden=true")
                        await seen("checking")
                        assert not [f for f in updates if "qr_image" in f][-1]["qr_image"]
                        await page.evaluate("document.querySelector('main').hidden=false")
                        await page.evaluate("tile.innerHTML='<div>扫码成功，等待确认</div>'")
                        await seen("scanned")
                        assert not flow.done() and not next(f for f in updates if f.get("phone_mfa") == "scanned")["qr_image"]
                        await page.evaluate("document.cookie='sessionid=fake; Path=/';login.remove()")
                        cookies = await asyncio.wait_for(flow, 5)
                        assert any(c["value"] == "fake" for c in cookies)
                        assert len({f["mfa_expires_at"] for f in updates if f.get("phone_mfa")}) == 1
                    assert not [f for f in updates if "qr_image" in f][-1]["qr_image"]
                    assert not control.phone_trace.page and "data:image" not in log.read_text()
        html = original_html
        control = LoginControl(update)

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
        await check_phone_media_filter(browser)
        await check_sms(browser)
        await browser.close()


if __name__ == "__main__":
    asyncio.run(run())
