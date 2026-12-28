"""Windows 执行端。只接受固定的手机号登录操作，主机持有账号库和最终保存权。"""
import asyncio
import contextlib
import ipaddress
import re
import secrets
import socket
import time
from urllib.parse import urlsplit

import aiohttp

from dola_pool.identity import doubao_phone
from dola_pool.identity.doubao_login import DoubaoLoginError, ProxyOpenTimeout
from dola_pool.identity.login.interaction import LoginControl, LoginTimeout
from .relay import no_redirect, tunnel

VERSION = 1
MAX_JOBS = 32
HEARTBEAT = 5
DEAD = 15


def parse_invite(text):
    host, port, pin, invite = text.strip().split("|")
    ip = ipaddress.IPv4Address(host)
    if (not ip.is_private or ip.is_unspecified or ip.is_multicast or not 1024 <= int(port) <= 65535
            or not re.fullmatch("[a-f0-9]{64}", pin) or not re.fullmatch("[A-Za-z0-9_-]{32,64}", invite)):
        raise ValueError("配对信息无效")
    return dict(host=host, port=int(port), pin=pin, invite=invite, key=secrets.token_urlsafe(32))


class RemoteControl(LoginControl):
    def __init__(self, emit, proxy):
        super().__init__(self._update)
        self.emit = emit
        self.worker_proxy = proxy
        self.grant = asyncio.Event()
        self.permitted = False
        self.cancelled = False

    def _update(self, **fields):
        if "challenge" in fields:
            if fields["challenge"]:
                self.emit(dict(op="ask", challenge=self.challenge_id, digits=self.code_length,
                               seconds=max(0, self.deadline - time.monotonic())))
            return
        if fields:
            self.emit(dict(op="progress", fields=fields))

    async def before_sms(self):
        if self.permitted:
            return
        self.emit(dict(op="gate"))
        await asyncio.wait_for(self.grant.wait(), 12)
        self.permitted = True


class Agent:
    def __init__(self, config, *, paired=None, pilot=False, metrics=None, relay=None):
        self.config, self.paired, self.pilot = config, paired, pilot
        self.relay = relay
        self.jobs = {}
        self.pending = {}
        self.paused = False
        self.stop = asyncio.Event()
        self.state = "连接中"
        self.metrics = metrics or self._metrics
        self.cpu = self.memory = self.success = 0
        self.limit = 0
        self.last_ack = 0

    @staticmethod
    def _metrics():
        import psutil
        return round(psutil.cpu_percent()), round(psutil.virtual_memory().percent)

    def status(self):
        self.cpu, self.memory = self.metrics()
        return dict(op="beat", paused=self.paused, cpu=self.cpu, memory=self.memory,
                    active=len(self.jobs))

    async def _run(self, packet, control):
        job = packet["id"]
        result = dict(op="error", reason="failure")
        try:
            number = packet["phone"]
            if not re.fullmatch(r"1[3-9][0-9]{9}", number) and not self.pilot:
                raise ValueError("手机号无效")
            if self.pilot:
                from .pilot import exercise
                cookies, port = await exercise(number, control)
                result = dict(op="result", cookies=cookies, test_port=port)
            else:
                p = control.worker_proxy
                endpoint = urlsplit(p["server"])
                if (not endpoint.hostname or endpoint.scheme not in ("http", "https")
                        or endpoint.username or endpoint.password or not endpoint.port
                        or set(p) - {"server", "username", "password"}):
                    raise ValueError("代理无效")
                cookies = await doubao_phone.doubao_phone_flow(job, number, control)
                result = dict(op="result", cookies=cookies)
        except asyncio.CancelledError:
            # 页面被意外关闭也会取消当前协程。主机主动取消的任务已被移除。
            if control.cancelled:
                raise
            result["reason"] = "closed"
        except ProxyOpenTimeout:
            result["reason"] = "proxy"
        except (LoginTimeout, TimeoutError):
            result["reason"] = "timeout"
        except DoubaoLoginError as error:
            result.update(reason="login", detail=str(error)[:200])
        except Exception as exc:
            if self.pilot:
                result["debug"] = type(exc).__name__
        # 仅短暂保留已完成、尚未收到回执的结果。重连不重新运行任务。
        self.pending[job] = (time.monotonic(), dict(result, id=job))
        control.emit(result)

    def _handle(self, packet, send):
        op, job = packet["op"], packet.get("id")
        if op == "ack":
            self.last_ack = time.monotonic()
            self.limit = packet["limit"]
            return
        if not isinstance(job, str) or not re.fullmatch("[a-f0-9]{32}", job):
            raise ValueError("无效任务")
        if op == "received":
            old = self.pending.pop(job, None)
            if old and packet.get("accepted"):
                self.success += 1
            return
        if op == "start":
            if job in self.jobs or job in self.pending:
                return
            if self.paused or len(self.jobs) >= min(self.limit, MAX_JOBS):
                send(dict(op="busy", id=job))
                return
            control = RemoteControl(lambda data: send(dict(data, id=job)), packet["proxy"])
            task = asyncio.create_task(self._run(packet, control))
            self.jobs[job] = (control, task)
            task.add_done_callback(lambda _: self.jobs.pop(job, None))
            return
        if op == "cancel":
            self.pending.pop(job, None)
        if job not in self.jobs:
            return
        control, task = self.jobs[job]
        if op == "cancel":
            control.cancelled = True
            task.cancel()
        elif op == "permit":
            control.grant.set()
        elif op == "answer":
            with contextlib.suppress(ValueError):
                control.submit(packet["challenge"], packet["code"])

    def _expire_results(self):
        now = time.monotonic()
        for job, (at, _) in list(self.pending.items()):
            if now - at > 30:
                self.pending.pop(job, None)

    async def _connected(self, ws, *, relayed=False):
        config = self.config
        await ws.send_json(dict(op="hello", version=VERSION, pilot=self.pilot, name=socket.gethostname()[:48],
                                key=config["key"], invite=config.get("invite", ""), relay=relayed))
        hello = await ws.receive_json(timeout=8)
        if hello.get("op") == "retry":
            raise ConnectionError("等待旧连接过期")
        if hello.get("op") != "welcome":
            self.state = "配对失效，请重新配对"
            raise PermissionError()
        if config.pop("invite", None) and self.paired:
            try:
                self.paired(config)
            except OSError:
                self.state = "配对保存失败，请检查本机权限"
                return False
        self.last_ack = time.monotonic()
        self.limit = hello["limit"]
        self.state = "已连接 · 公网中转" if relayed else "已连接"
        queue = asyncio.Queue(maxsize=512)
        self._expire_results()
        for _, result in self.pending.values():
            await ws.send_json(result)

        async def write():
            while True:
                await ws.send_json(await queue.get())

        async def read():
            while True:
                self._handle(await ws.receive_json(timeout=DEAD + 3), queue.put_nowait)

        async def heartbeat():
            while True:
                if time.monotonic() - self.last_ack > DEAD:
                    raise TimeoutError()
                self._expire_results()
                queue.put_nowait(self.status())
                await asyncio.sleep(HEARTBEAT)

        tasks = [asyncio.create_task(f()) for f in (read, write, heartbeat, self.stop.wait)]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                t.result()
        finally:
            # 失联立即取消浏览器和待输入的验证码，禁止孤儿任务继续申请短信。
            tasks.extend(t for _, t in list(self.jobs.values()))
            for control, _ in self.jobs.values():
                control.cancelled = True
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run(self):
        config = self.config
        direct = f"wss://{config['host']}:{config['port']}/v1/phone"
        pin = aiohttp.Fingerprint(bytes.fromhex(config["pin"]))
        timeout = aiohttp.ClientTimeout(total=12, sock_connect=6)
        trace = aiohttp.TraceConfig()
        trace.on_request_redirect.append(no_redirect)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False, trace_configs=[trace]) as client:
            while not self.stop.is_set():
                self._expire_results()
                try:
                    async with contextlib.AsyncExitStack() as stack:
                        url = direct
                        if self.relay:
                            try:
                                url = await stack.enter_async_context(tunnel(client, self.relay, config))
                            except (aiohttp.ClientError, OSError, TypeError):
                                # 网关不可用时只尝试配对时的内网地址，仍强制原证书指纹。
                                if ipaddress.ip_address(config["host"]).is_loopback:
                                    raise
                        async with client.ws_connect(url, ssl=pin, max_msg_size=1048576) as ws:
                            if str(ws._response.url) != url:
                                raise PermissionError()
                            if await self._connected(ws, relayed=url != direct) is False:
                                return
                except (PermissionError, aiohttp.ServerFingerprintMismatch):
                    self.state = "身份不匹配，请重新配对"
                    return
                except Exception:
                    self.state = "已断开，自动重连中"
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.stop.wait(), 2)
