"""封闭测试：两个进程、两条回环线路、合成验证码。禁止使用真实上游和真实账号。"""
import asyncio
import re
from contextlib import asynccontextmanager
from contextvars import ContextVar

from dola_pool.identity import doubao_phone as phone
from dola_pool.identity.login.platforms import DOUBAO
from dola_pool.identity.login.runtime import login_window

_expected_tag = ContextVar("expected_tag")

FORM = """<!doctype html><meta charset="utf-8"><div data-testid="login_content">
<span data-testid="login_country_code_select">+86</span>
<input data-testid="login_phone_number_input">
<input type="checkbox" data-testid="login_agreement_check">
<button data-testid="login_next_button" onclick="window.openCode()">下一步</button></div>
<script>
const box=document.querySelector('div');
function openCode(){
  const number=box.querySelector('input').value;
  if(!box.querySelector('[type=checkbox]').checked) return;
  if(number.endsWith('1') && !box.dataset.extra) {
    box.dataset.extra='1';
    const next=box.querySelector('button');
    next.innerText='发送验证码';
    return;
  }
  box.innerHTML='<input autocomplete="one-time-code" maxlength="6" placeholder="验证码"><button>登录</button>';
  box.querySelector('button').onclick=()=>{
    if(box.querySelector('input').value === number.slice(-6)){
      document.cookie='sessionid=pilot-'+number.slice(-4)+'; path=/; Secure';
      box.remove();
    }
  }
}
</script>"""


@asynccontextmanager
async def local_proxy(number):
    if not re.fullmatch(r"10000[0-9]{6}", number):
        raise ValueError("仅限模拟号码")
    tag = number[-4:]

    async def proxy(reader, writer):
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 4)
            if request.startswith(b"GET http://worker.invalid/ "):
                body = tag.encode()
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\n" + body)
            else:
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError, TimeoutError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(proxy, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        token = _expected_tag.set(tag)
        try:
            yield {"server": f"http://127.0.0.1:{port}"}, port
        finally:
            _expected_tag.reset(token)


@asynccontextmanager
async def simulated_window(platform, proxy, *, headless):
    # 仅在 --pilot 的测试进程中替代窗口工厂。所有网络请求走不转发的回环代理。
    if platform != DOUBAO or not headless or not re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]+", proxy["server"]):
        raise ValueError("仅限隔离测试窗口")
    async with login_window(platform, proxy, headless=True) as context:
        probe = await context.new_page()
        await probe.goto("http://worker.invalid/", timeout=15000)
        if (await probe.locator("body").inner_text()).strip() != _expected_tag.get():
            raise RuntimeError("代理隔离检查失败")
        await probe.close()
        if await context.cookies(DOUBAO.chat_url):
            raise RuntimeError("新窗口有残留状态")
        await context.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=FORM))
        yield context


@asynccontextmanager
async def fixture(number):
    async with local_proxy(number) as (proxy, port), simulated_window(DOUBAO, proxy, headless=True) as context:
        page = await context.new_page()
        await page.goto(DOUBAO.chat_url, timeout=15000)
        yield context, page, port


async def exercise(number, control):
    async with local_proxy(number) as (proxy, port):
        control.worker_proxy = proxy
        cookies = await phone.doubao_phone_flow("pilot", number, control)
        if not any(c["name"] == "sessionid" and c["value"] == "pilot-" + number[-4:] for c in cookies):
            raise RuntimeError("模拟验证码或身份不匹配")
        return cookies, port


async def offline():
    import psutil
    from .agent import RemoteControl

    ready = asyncio.Barrier(2)
    processes = set()
    ports = set()

    async def check(number):
        def respond(message):
            if message["op"] == "gate":
                control.grant.set()
            if message["op"] == "ask":
                control.submit(message["challenge"], number[-6:])

        control = RemoteControl(respond, {})
        async with fixture(number) as (context, page, port):
            ports.add(port)
            length = await phone._start_sms(page, number, control)
            await asyncio.wait_for(ready.wait(), 25)
            for p in psutil.Process().children(recursive=True):
                try:
                    if "headless" in p.name().lower() and not any(s.startswith("--type=") for s in p.cmdline()):
                        processes.add(p.pid)
                except psutil.Error:
                    pass
            code = await control.ask("code", "模拟", 5, code_length=length)
            await phone._verify_sms(page, code)
            cookies = await context.cookies(DOUBAO.chat_url)
            if not any(c["name"] == "sessionid" and c["value"] == "pilot-" + number[-4:] for c in cookies):
                raise RuntimeError("隔离检查失败")

    await asyncio.gather(check("10000123456"), check("10000654321"))
    if len(processes) != 2 or len(ports) != 2:
        raise RuntimeError(f"processes={len(processes)},ports={len(ports)}")
    return dict(ok=True, browser_pids=sorted(processes), loopback_ports=sorted(ports), identities=2)
