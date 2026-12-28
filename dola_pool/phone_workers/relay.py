"""把原有的指纹校验 WSS 整条封入 HTTPS 网关的二进制 WebSocket。"""
import asyncio
from contextlib import asynccontextmanager, suppress
import hashlib
import hmac
import secrets
import time
from urllib.parse import urlsplit

import aiohttp


CHUNK = 64 * 1024


def relay_url(value):
    url = urlsplit(value)
    if (url.scheme != "wss" or not url.hostname or url.username is not None
            or url.query or url.fragment or not url.path.endswith("/phone-relay")):
        raise ValueError("中转地址应为 wss://主机/路径/phone-relay")
    return value


def _proof(digest, nonce):
    return hmac.digest(digest, b"dola-phone-relay-v1\0" + nonce, "sha256")


def authorized(registry, nonce, proof):
    # 这里只放行隧道。设备身份、配对串的单次消费和撤销仍由内层 Hub 校验。
    if len(proof) not in (32, 64):
        return False
    for row in registry.entries.values():
        if hmac.compare_digest(_proof(bytes.fromhex(row["digest"]), nonce), proof[:32]):
            return True
    now = time.monotonic()
    return any(expiry > now and hmac.compare_digest(_proof(hashlib.sha256(token.encode()).digest(), nonce), proof[32:])
               for token, (expiry, _) in registry.invites.items())


async def bridge(reader, writer, receive, send):
    async def upload():
        while block := await reader.read(CHUNK):
            async with asyncio.timeout(15):
                await send(block)

    async def download():
        while True:
            async with asyncio.timeout(25):
                block = await receive()
                if not block or len(block) > CHUNK:
                    return
                writer.write(block)
                await writer.drain()

    tasks = [asyncio.create_task(upload()), asyncio.create_task(download())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        writer.close()
        await asyncio.gather(*tasks, return_exceptions=True)
        with suppress(OSError):
            await writer.wait_closed()


@asynccontextmanager
async def tunnel(client, url, config):
    """一次连接只接收一个本机套接字，便于直接复用原 WSS 客户端和证书校验。"""
    async with client.ws_connect(relay_url(url), max_msg_size=CHUNK, compress=0) as outer:
        async with asyncio.timeout(6):
            nonce = await outer.receive_bytes()
            if len(nonce) != 32:
                raise ConnectionError("中转握手失败")
            # 首次配对也证明设备密钥，允许 welcome 在途中丢失后凭同一密钥重连。
            await outer.send_bytes(b"".join(_proof(hashlib.sha256(config[k].encode()).digest(), nonce)
                                            for k in ("key", "invite") if config.get(k)))
            if await outer.receive_bytes() != b"ok":
                raise ConnectionError("中转鉴权失败")

        tasks = set()

        def accept(reader, writer):
            if tasks:
                writer.close()
                return
            listener.close()
            tasks.add(asyncio.create_task(bridge(reader, writer, outer.receive_bytes, outer.send_bytes)))

        listener = await asyncio.start_server(accept, "127.0.0.1", 0, start_serving=False)
        try:
            port = listener.sockets[0].getsockname()[1]
            await listener.start_serving()
            yield f"wss://127.0.0.1:{port}/v1/phone"
        finally:
            listener.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await listener.wait_closed()


async def no_redirect(session, context, params):
    raise aiohttp.ClientConnectionError("上号连接不接受重定向")
