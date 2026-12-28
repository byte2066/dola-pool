"""主机只分配员工手机任务。WebSocket 监听器与管理面板完全分离。"""
import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
import ipaddress
import logging
import secrets
import socket
import time
from urllib.parse import urlsplit

from aiohttp import web

from dola_pool.identity.doubao_login import DoubaoLoginError, ProxyOpenTimeout, _normalize_qr_data_url
from dola_pool.identity.doubao_phone import _FORM_ERRORS
from dola_pool.identity.login.phone_mfa import _MESSAGES as MFA_MESSAGES
from dola_pool.identity.login.interaction import LoginTimeout
from .agent import DEAD, VERSION
from .devices import Devices, server_context


# Windows 端不向员工页面转发原始异常、网页文案或任意诊断字段。
_STAGES = {
    "正在启动豆包登录浏览器", "正在打开豆包官网", "正在打开豆包手机号登录页",
    "正在核对手机号与登录协议", "正在向豆包官网请求短信验证码", "正在向豆包提交短信验证码",
    "正在等待豆包确认登录", "已确认登录，正在同步完整登录态", "正在等待授权结果",
    "豆包按钮未启用，正在原线路重新加载登录页", "当前代理访问豆包时连接中断，正在用原线路重试一次",
}
_ERRORS = {
    *_FORM_ERRORS.values(), "未找到豆包登录框，请检查网络或改用扫码登录",
    "豆包限制了本次操作，请稍后再试", "豆包要求额外安全验证，请在官网完成验证或改用扫码登录",
    "请检查手机号后重新添加", "短信验证码已失效或过期，请重新添加", "短信验证码错误，请重新添加",
    "豆包未能完成短信登录，请稍后再试", "豆包未进入短信验证页，请检查网络或改用扫码登录",
    "豆包短信请求结果未确认，未自动重发，请先检查手机短信", "豆包未确认登录，请重新添加或改用扫码登录",
    "豆包手机号表单未就绪，未发送短信，请检查页面提示", "豆包登录窗口已关闭，未添加账号",
    "无法加载豆包登录页，请检查服务主机的网络和代理", "代理连接失败，请在代理管理中探测所选国内代理",
    "代理认证失败，请检查代理凭据或出口 IP 白名单",
}


class BeforeSendDisconnect(Exception):
    """Mac 尚未许可发码，失效连接无法再取得许可。"""


@dataclass
class Connection:
    ws: web.WebSocketResponse
    relayed: bool = False
    seen: float = field(default_factory=time.monotonic)
    cpu: int = 0
    memory: int = 0
    paused: bool = True
    active: int = 0


@dataclass
class Assignment:
    device: str
    connection: Connection
    inbox: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(100))
    granted: bool = False
    completed: bool = False
    disconnected: float | None = None
    retry: bool = False


def remote_proxy(address):
    """回环、链路本地和未指定地址在另一台机器上不再代表原代理。"""
    if address.scheme not in ("http", "https") or not address.hostname:
        return False
    host = address.hostname.rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            # 识别浏览器也接受的缩写和数字 IPv4，不做 DNS 查询。
            ip = ipaddress.ip_address(socket.inet_aton(host))
        except OSError:
            return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not (ip.is_loopback or ip.is_unspecified or ip.is_link_local)


def percent(value):
    if type(value) != int or not 0 <= value <= 100:
        raise ValueError("invalid metric")
    return value


async def send(ws, **packet):
    async with asyncio.timeout(4):
        await ws.send_json(packet)


class Hub:
    def __init__(self, directory, *, pilot=False):
        self.directory = Path(directory)
        self.registry = Devices(directory)
        self.pilot = pilot
        self.prefix = ""
        self.connections = {}
        self.tasks = {}
        self.local_active = 0
        self.proxies = set()
        self.wake = asyncio.Event()
        self.closing = False
        self.runner = None
        self.relay_port = None
        self.relay_count = 0
        self.test_ports = set()

    async def start(self, host, port, *, relay=False):
        context, fingerprint = server_context(self.directory, host)
        app = web.Application(client_max_size=1048576)
        app.router.add_get("/v1/phone", self.handle)
        self.runner = web.AppRunner(app, access_log=None, shutdown_timeout=3)
        await self.runner.setup()
        bind = "127.0.0.1" if relay else host
        site = web.TCPSite(self.runner, bind, port, ssl_context=context)
        try:
            await site.start()
            port = self.runner.addresses[0][1]
            if relay:
                self.relay_port = port
                if host != bind:
                    try:
                        await web.TCPSite(self.runner, host, port, ssl_context=context).start()
                    except OSError:
                        logging.getLogger(__name__).warning("局域网地址不可用，保留上号中转")
                        host = bind
        except BaseException:
            await self.runner.cleanup()
            raise
        self.prefix = f"{host}|{port}|{fingerprint}"
        self.watch = asyncio.create_task(self._watch())

    async def close(self):
        self.closing = True
        self.wake.set()
        if self.runner:
            self.watch.cancel()
            await asyncio.gather(self.watch, return_exceptions=True)
            await asyncio.gather(*(c.ws.close() for c in list(self.connections.values())), return_exceptions=True)
            await self.runner.cleanup()

    async def _watch(self):
        while True:
            await asyncio.sleep(1)
            for device, c in list(self.connections.items()):
                if time.monotonic() - c.seen > DEAD:
                    self._drop(device, c)
                    with suppress(Exception):
                        await asyncio.wait_for(c.ws.close(), 2)
            for a in list(self.tasks.values()):
                if a.disconnected and time.monotonic() - a.disconnected >= DEAD and not a.completed:
                    a.completed = True
                    a.inbox.put_nowait({"op": "dropped"})

    def _drop(self, device, c):
        if self.connections.get(device) is not c:
            return
        del self.connections[device]
        for a in self.tasks.values():
            if a.connection is c and not a.completed:
                a.disconnected = time.monotonic()
                if not a.granted:
                    a.completed = True
                    a.inbox.put_nowait({"op": "dropped"})
        self.wake.set()

    def _count(self, device):
        return sum(a.device == device for a in self.tasks.values())

    def snapshot(self):
        rows = []
        for device, row in self.registry.entries.items():
            c = self.connections.get(device)
            rows.append(dict(id=device, name=row["name"], limit=row["limit"], paused=row["paused"],
                             relayed=bool(c and c.relayed),
                             online=bool(c and time.monotonic() - c.seen <= DEAD),
                             worker_paused=bool(c and c.paused), active=self._count(device),
                             cpu=c.cpu if c else None, memory=c.memory if c else None))
        return {"local": self.registry.data["local"], "local_active": self.local_active, "devices": rows}

    async def configure(self, device, **fields):
        self.registry.configure(device, **fields)
        self.wake.set()
        if device != "local" and (c := self.connections.get(device)):
            if fields.get("remove"):
                self._drop(device, c)
                await c.ws.close()
            else:
                await send(c.ws, op="ack", limit=self.registry.entries[device]["limit"])

    async def handle(self, request):
        ws = web.WebSocketResponse(max_msg_size=1048576, compress=False)
        await ws.prepare(request)
        device = c = None
        try:
            hello = await ws.receive_json(timeout=6)
            if (hello.get("op") == "hello" and hello.get("version") == VERSION
                    and hello.get("pilot") is self.pilot):
                device = self.registry.identify(hello)
            if not device:
                await send(ws, op="rejected")
                return ws
            if device in self.connections or self.closing:
                await send(ws, op="retry")
                return ws
            c = self.connections[device] = Connection(ws, relayed=bool(
                self.relay_port and request.remote == "127.0.0.1" and hello.get("relay") is True))
            await send(ws, op="welcome", limit=self.registry.entries[device]["limit"])
            while self.connections.get(device) is c:
                data = await ws.receive_json(timeout=DEAD + 3)
                if self.connections.get(device) is not c:
                    break
                if data["op"] == "beat":
                    c.cpu, c.memory = percent(data["cpu"]), percent(data["memory"])
                    c.paused = data.get("paused") is not False
                    c.active = percent(data["active"])
                    c.seen = time.monotonic()
                    await send(ws, op="ack", limit=self.registry.entries[device]["limit"])
                    self.wake.set()
                    continue
                job = data.get("id")
                a = self.tasks.get(job)
                final = data["op"] in ("result", "error")
                # 仅同一台已配对设备可补交短时失联前已取得许可的最终结果。
                if (not a or a.device != device or a.completed
                        or (a.connection is not c and not (a.granted and final and a.disconnected))):
                    if final:
                        await send(ws, op="received", id=job, accepted=False)
                    continue
                if a.inbox.qsize() >= 90:
                    break
                a.inbox.put_nowait(data)
                if final:
                    a.completed = True
        except (ValueError, KeyError, TypeError, AttributeError, TimeoutError, ConnectionError):
            pass
        finally:
            if c:
                self._drop(device, c)
            await ws.close()
        return ws

    def choose(self, excluded):
        options = []
        for device, c in self.connections.items():
            row = self.registry.entries.get(device)
            if (not row or row["paused"] or c.paused or device in excluded or c.ws.closed
                    or time.monotonic() - c.seen > DEAD or c.memory >= 92 or c.cpu >= 98):
                continue
            used = max(c.active, self._count(device))
            limit = row["limit"]
            if used < limit:
                options.append(((used / limit, c.cpu + c.memory), device))
        return min(options)[1] if options else None

    async def reserve(self, control, excluded, remote):
        control.stage("等待空闲上号设备", "pending")
        try:
            async with asyncio.timeout(180):
                while not self.closing:
                    if remote and (device := self.choose(excluded)):
                        return device
                    if self.local_active < self.registry.data["local"]:
                        return "local"
                    self.wake.clear()
                    await self.wake.wait()
        except TimeoutError:
            pass
        raise LoginTimeout("暂时没有可用上号设备，未请求短信")

    async def run(self, phone, control, proxy, *, local=None, validate=None):
        # 固定一个独立的代理端点。无静态代理时绝不隐式直连。
        if not proxy or not proxy.get("server"):
            raise DoubaoLoginError("缺少账号代理，已停止上号")
        address = urlsplit(proxy["server"])
        remote = self.pilot or remote_proxy(address)
        endpoint = proxy["server"] if self.pilot else (address.hostname, address.port)
        if not self.pilot and not all(endpoint):
            raise DoubaoLoginError("账号代理无效，已停止上号")
        if not remote and not self.registry.data["local"]:
            raise DoubaoLoginError("该线路只支持本机上号，请联系管理员")
        # 老账号重登可能与新号共用同一节点，等前一窗口释放，不能并行复用。
        if endpoint in self.proxies:
            control.stage("等待账号代理空闲", "pending")
            try:
                async with asyncio.timeout(180):
                    while endpoint in self.proxies and not self.closing:
                        self.wake.clear()
                        await self.wake.wait()
            except TimeoutError:
                raise LoginTimeout("等待账号代理空闲超时，未请求短信") from None
        self.proxies.add(endpoint)
        excluded = set()
        try:
            for _ in range(3):
                device = await self.reserve(control, excluded, remote)
                if validate:
                    validate()
                if device == "local":
                    if not local:
                        raise DoubaoLoginError("本机上号未启用")
                    self.local_active += 1
                    try:
                        return await local()
                    finally:
                        self.local_active -= 1
                try:
                    return await self._dispatch(device, phone, control, proxy, validate)
                except BeforeSendDisconnect:
                    excluded.add(device)
                    if not self.choose(excluded) and not self.registry.data["local"]:
                        break
            raise DoubaoLoginError("设备离线，尚未许可发送短信")
        finally:
            self.proxies.discard(endpoint)
            self.wake.set()

    async def _dispatch(self, device, phone, control, proxy, validate):
        job = secrets.token_hex(16)
        c = self.connections[device]
        a = self.tasks[job] = Assignment(device, c)
        control.update(worker_id=device)
        control.stage("正在启动远程独立登录窗口")
        ask = None
        accepted = False
        try:
            async with asyncio.timeout(700):
                await send(c.ws, op="start", id=job, phone=phone, proxy=proxy)
                while True:
                    msg = await a.inbox.get()
                    op = msg["op"]
                    if op in ("busy", "dropped"):
                        if not a.granted:
                            raise BeforeSendDisconnect()
                        raise DoubaoLoginError("设备断开，短信或登录结果待核对，未自动重发")
                    if op == "progress":
                        if not a.granted and msg["fields"].get("phone_mfa"):
                            raise ValueError("未许可验证")
                        self.progress(control, msg["fields"])
                        if "code_retry" in msg["fields"]:
                            a.retry = msg["fields"]["code_retry"] is True
                    elif op == "gate" and not a.granted:
                        if a.disconnected or self.connections.get(device) is not c:
                            raise BeforeSendDisconnect()
                        if validate:
                            validate()
                        a.granted = True
                        await send(c.ws, op="permit", id=job)
                    elif op == "ask" and a.granted:
                        if ask and not ask.done():
                            raise ValueError("重复挑战")
                        ask = asyncio.create_task(self._answer(a, job, control, msg, validate))
                    elif op == "error":
                        if msg["reason"] == "proxy" and not a.granted:
                            raise ProxyOpenTimeout("代理打开豆包首页超时，未发送短信")
                        if msg["reason"] == "timeout":
                            raise LoginTimeout("远程手机号登录等待超时")
                        detail = msg.get("detail")
                        if detail in _ERRORS:
                            raise DoubaoLoginError(detail)
                        if a.granted:
                            raise DoubaoLoginError("远程登录未完成，请核对原任务，未自动重发")
                        raise DoubaoLoginError("远程登录未完成，未许可发送短信")
                    elif op == "result" and a.granted:
                        if validate:
                            validate()
                        cookies = msg["cookies"]
                        if (not isinstance(cookies, list) or not 1 <= len(cookies) <= 512
                                or not all(isinstance(row, dict) and isinstance(row.get("name"), str)
                                           and isinstance(row.get("value"), str) for row in cookies)):
                            raise ValueError("登录结果无效")
                        if self.pilot:
                            self.test_ports.add(msg["test_port"])
                        accepted = True
                        return cookies
                    else:
                        raise ValueError("非法任务状态")
        except (TimeoutError, ConnectionError, TypeError, KeyError, AttributeError, ValueError) as error:
            if not a.granted and isinstance(error, (ConnectionError, TimeoutError)):
                raise BeforeSendDisconnect() from None
            raise DoubaoLoginError("远程登录中断，请核对原任务，未自动重发") from None
        finally:
            self.tasks.pop(job, None)
            self.wake.set()
            if ask:
                ask.cancel()
                await asyncio.gather(ask, return_exceptions=True)
            control.clear()
            control.update(phone_mfa=None, mfa_expires_at=None, qr_image=None)
            if link := self.connections.get(device):
                with suppress(Exception):
                    await send(link.ws, op="received" if a.completed else "cancel", id=job,
                               accepted=accepted)

    async def _answer(self, a, job, control, msg, validate):
        try:
            seconds = min(300, max(0, float(msg["seconds"])))
            digits = msg["digits"]
            if digits not in (None, 4, 5, 6):
                raise ValueError("无效验证码长度")
            prompt = "验证码错误，请重新输入本次短信验证码" if a.retry else "请输入本人手机收到的豆包短信验证码"
            code = await control.ask("code", prompt, seconds, code_length=digits)
            if a.disconnected or a.completed:
                return
            if validate:
                validate()
            await send(a.connection.ws, op="answer", id=job, challenge=msg["challenge"], code=code)
        except Exception:
            a.inbox.put_nowait(dict(op="error", reason="timeout"))

    @staticmethod
    def progress(control, fields):
        update = {}
        if not isinstance(fields, dict):
            raise ValueError("无效进度")
        if fields.get("stage") in _STAGES:
            update["stage"] = fields["stage"]
        if fields.get("phase") in ("waiting_user", "authorizing"):
            update["phase"] = fields["phase"]
        if "code_retry" in fields:
            update["code_retry"] = fields["code_retry"] is True
        if "phone_mfa" in fields:
            state = fields["phone_mfa"]
            image, expires = fields.get("qr_image"), fields.get("mfa_expires_at")
            if state is not None:
                if state not in MFA_MESSAGES or type(expires) not in (float, int) or not 0 < expires < 1e11:
                    raise ValueError("无效确认状态")
                update["stage"] = MFA_MESSAGES[state]
            if image is not None:
                if state != "scan" or not isinstance(image, str) or not (image := _normalize_qr_data_url(image)):
                    raise ValueError("无效图片")
            update.update(phone_mfa=state, mfa_expires_at=expires if state else None,
                          qr_image=image, qr_updated_at=time.time() if image else None)
        if update:
            control.update(**update)
