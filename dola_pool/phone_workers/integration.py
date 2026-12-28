"""员工手机号登录接入。未配置时保留原有的本机路径。"""
import asyncio
import logging
import os
from pathlib import Path
import secrets

from fastapi import APIRouter, Header, HTTPException, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from dola_pool.automation.browser import proxy_kwargs_for
from dola_pool.identity.doubao_login import DoubaoLoginError, ProxyOpenTimeout
from dola_pool.network import proxy_store
from .hub import Hub
from .relay import authorized as relay_authorized, bridge


async def startup(app):
    host = os.getenv("DOLA_PHONE_WORKER_HOST", "").strip()
    if not host:
        return
    try:
        port = int(os.getenv("DOLA_PHONE_WORKER_PORT", "18443"))
        if not 1024 <= port <= 65535:
            raise ValueError("上号设备端口无效")
        hub = Hub(Path("data") / "phone-workers")
        await hub.start(host, port, relay=os.getenv("DOLA_PHONE_WORKER_RELAY") == "1")
    except (OSError, ValueError) as exc:
        logging.getLogger(__name__).error("局域网上号监听启动失败，保留本机登录 (%s)", type(exc).__name__)
        return
    app.state.phone_hub = hub


async def shutdown(app):
    hub = getattr(app.state, "phone_hub", None)
    if hub:
        await hub.close()
        app.state.phone_hub = None


def employee_route(hub, employee, local):
    async def phone(name, number, control, *, relogin=False):
        replace = control.replace_phone_proxy
        control.replace_phone_proxy = None
        for attempt in range(2):
            employee.check()
            info = proxy_store.get_account_proxy(name)
            if not info or info["id"] != employee.proxy_id:
                raise DoubaoLoginError("登录线路已变更")
            proxy = proxy_kwargs_for(proxy_info=info, site="doubao")

            def check():
                employee.check()
                current = proxy_store.get_account_proxy(name)
                if not current or proxy_kwargs_for(proxy_info=current, site="doubao") != proxy:
                    raise DoubaoLoginError("登录线路已变更，已停止本次登录")

            async def local_login():
                control.update(worker_id="local")
                return await local(name, number, control, **({"relogin": True} if relogin else {}))

            try:
                return await hub.run(number, control, proxy, local=local_login, validate=check)
            except ProxyOpenTimeout:
                if relogin or attempt or not replace:
                    raise
                # 只允许首页首响前的失败重选一次线路。许可发码之后绝不重派。
                new_id = await replace()
                if control.phone_trace:
                    control.phone_trace.proxy_switched(new_id)
    return phone


class Invite(BaseModel, extra="forbid"):
    limit: int = Field(2, ge=1, le=32, strict=True)


class Change(BaseModel, extra="forbid"):
    limit: int | None = Field(None, ge=0, le=32, strict=True)
    paused: bool | None = Field(None, strict=True)
    remove: bool = Field(False, strict=True)


def router(app, owner_auth):
    routes = APIRouter(include_in_schema=False)
    prefix = "/api/admin/phone-devices"

    @routes.websocket("/phone-relay")
    async def relay(ws: WebSocket):
        hub = getattr(app.state, "phone_hub", None)
        if (not hub or not hub.relay_port or hub.closing or hub.relay_count >= 8
                or "origin" in ws.headers or ws.query_params):
            await ws.close()
            return
        hub.relay_count += 1
        try:
            async with asyncio.timeout(6):
                await ws.accept()
                nonce = secrets.token_bytes(32)
                await ws.send_bytes(nonce)
                if not relay_authorized(hub.registry, nonce, await ws.receive_bytes()):
                    await ws.close(code=1008)
                    return
                await ws.send_bytes(b"ok")
                reader, writer = await asyncio.open_connection("127.0.0.1", hub.relay_port)
            await bridge(reader, writer, ws.receive_bytes, ws.send_bytes)
            await ws.close()
        except (WebSocketDisconnect, OSError, KeyError, RuntimeError):
            if ws.application_state.name == "CONNECTED":
                await ws.close(code=1008)
        finally:
            hub.relay_count -= 1

    def authorized(key, response):
        owner_auth(key)
        response.headers["Cache-Control"] = "no-store, private"
        hub = getattr(app.state, "phone_hub", None)
        if not hub:
            raise HTTPException(409, "未启用局域网上号。当前使用本机登录。")
        return hub

    @routes.get("/phone-devices")
    async def page():
        return FileResponse(Path(__file__).with_name("panel.html"), media_type="text/html",
                            headers={"Cache-Control": "no-store"})

    @routes.get(prefix)
    async def list_devices(response: Response, x_admin_key: str | None = Header(None)):
        return authorized(x_admin_key, response).snapshot()

    @routes.post(prefix + "/invite")
    async def invite(body: Invite, response: Response, x_admin_key: str | None = Header(None)):
        hub = authorized(x_admin_key, response)
        return {"invite": hub.registry.invite(hub.prefix, body.limit), "expires_in": 300}

    @routes.post(prefix + "/{device}")
    async def edit(device: str, body: Change, response: Response, x_admin_key: str | None = Header(None)):
        hub = authorized(x_admin_key, response)
        if device != "local" and body.limit == 0:
            raise HTTPException(422, "并发数请填 1 到 32，停用请点暂停")
        try:
            await hub.configure(device, limit=body.limit, paused=body.paused, remove=body.remove)
        except KeyError:
            raise HTTPException(404, "设备不存在") from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return hub.snapshot()
    return routes
