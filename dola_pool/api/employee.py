"""员工面板只开放明确授权的单账号操作。管理接口始终要求管理员身份。"""
import asyncio
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, Field

from dola_pool.generation import doubao_gen, sites
from dola_pool.identity import cred_store
from dola_pool.identity.account_name import NAME_ERROR, NAME_RE
from dola_pool.identity.employee_login import EmployeeLogin, LoginRejected, domestic_proxy
from dola_pool.identity.login.models import LoginRequest
from dola_pool.identity.login.phone_screenshot import read_screenshot
from dola_pool.network import proxy_store


class AddRequest(BaseModel, extra="forbid"):
    name: str
    method: Literal["phone", "qr"]
    phone: str = Field("", repr=False)
    terms_accepted: bool = Field(False, strict=True)
    relogin: bool = Field(False, strict=True)


class EditRequest(BaseModel, extra="forbid"):
    name: str
    note: str = Field(max_length=1000)


class DeleteRequest(BaseModel, extra="forbid"):
    confirm_name: str


class LoginAction(BaseModel, extra="forbid"):
    action: Literal["cancel", "refresh", "answer"]
    challenge_id: str = ""
    code: str = Field("", repr=False)


def phone_screenshot_response(job):
    image = read_screenshot(job)
    if image is None:
        raise HTTPException(404, "未找到本次登录截图")
    return Response(image, media_type="image/png", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


def employee_router(session_user, login_service, login_notice, busy_accounts):
    router = APIRouter(prefix="/api/admin/employee", include_in_schema=False)

    def actor(key, permission="view"):
        user = session_user(key)
        grants = user.get("permissions", {})
        if (user["role"] != "employee" or not user.get("employee_id")
                or not grants.get("view") or not grants.get(permission)):
            raise HTTPException(403, "当前账号没有该操作权限")
        return user

    def owned(pool, name, uid):
        row = pool._meta(name)
        if (not row or row["employee_id"] != uid or not (pool.accounts_dir / name).is_dir()
                or pool.site_of(name) != sites.DOUBAO):
            raise HTTPException(404, "账号不存在")
        return row

    def idle(service, name):
        lock = service.pool._locks.get(name)
        if (name in busy_accounts() or (lock and lock.locked())
                or service.jobs.get(name, {}).get("status") == "running"):
            raise HTTPException(409, "账号正在使用，请稍后重试")

    def available(service, name):
        pool = service.pool
        if not NAME_RE.fullmatch(name):
            raise HTTPException(422, NAME_ERROR)
        if (pool._meta(name) or (pool.accounts_dir / name).exists()
                or service.jobs.get(name, {}).get("status") == "running"
                or proxy_store.get_account_proxy(name) or proxy_store.binding_disabled(name)
                or name in cred_store.all_names()):
            raise HTTPException(409, "账号名不可用，请换一个名称")

    def public_progress(job):
        result = {k: job.get(k) for k in ("kind", "site", "method", "status", "phase", "stage", "error",
                                         "cancellable", "challenge", "qr_image", "phone_tail")}
        if job.get("screenshot"):
            result["screenshot"] = job["screenshot"]
        if job.get("code_retry"):
            result["code_retry"] = True
        if job.get("phone_mfa"):
            result.update(phone_mfa=job["phone_mfa"], mfa_expires_at=job.get("mfa_expires_at"))
        if job.get("phase") == "pending":
            result["stage"] = "排队中"
        return result

    @router.get("/accounts")
    async def accounts(response: Response, x_admin_key: str | None = Header(None)):
        user = actor(x_admin_key)
        service = login_service()
        response.headers["Cache-Control"] = "no-store, private"
        rows = service.pool.list_employee_accounts(user["employee_id"])
        names = {row["name"] for row in rows}
        jobs = {}
        for name, job in service.jobs.items():
            flag = "verify" if job.get("kind") == "relogin" else "add"
            if (job.get("employee_id") != user["employee_id"] or not user["permissions"].get(flag)
                    or job.get("revoked") or job["status"] != "running"
                    or (flag == "verify" and name not in names)):
                continue
            jobs[name] = {"job_id": job["job_id"], "kind": job["kind"]}
            if job.get("method") == "phone":
                jobs[name].update(public_progress(job))
        return {"accounts": rows, "jobs": jobs, "permissions": user["permissions"],
                "phone_concurrency": service.phone_queue.slots.limit}

    @router.patch("/accounts/{name}")
    async def edit(name: str, body: EditRequest, x_admin_key: str | None = Header(None)):
        uid = actor(x_admin_key, "edit")["employee_id"]
        service = login_service()
        owned(service.pool, name, uid)
        idle(service, name)
        if body.name != name:
            available(service, body.name)
            try:
                service.pool.rename_account(name, body.name)
            except (ValueError, RuntimeError, OSError) as exc:
                raise HTTPException(409, "账号改名失败，请检查名称或稍后重试") from exc
            service.jobs.pop(name, None)
        service.pool.set_note(body.name, body.note)
        return {"ok": True}

    @router.delete("/accounts/{name}")
    async def delete(name: str, body: DeleteRequest, x_admin_key: str | None = Header(None)):
        uid = actor(x_admin_key, "delete")["employee_id"]
        service = login_service()
        owned(service.pool, name, uid)
        if body.confirm_name != name:
            raise HTTPException(422, "请确认要删除的账号")
        idle(service, name)
        try:
            service.pool.delete_account(name)
        except (RuntimeError, OSError) as exc:
            raise HTTPException(409, "账号正在使用，稍后再试") from exc
        service.jobs.pop(name, None)
        return {"ok": True}

    @router.post("/accounts/{name}/verify")
    async def verify(name: str, x_admin_key: str | None = Header(None)):
        uid = actor(x_admin_key, "verify")["employee_id"]
        service = login_service()
        pool = service.pool
        owned(pool, name, uid)
        idle(service, name)
        async with pool._use_account(name, "verifying"):
            try:
                domestic_proxy(name)
                proxy = proxy_store.proxy_url_for(name, site="doubao")
            except (LoginRejected, RuntimeError) as exc:
                raise HTTPException(409, "原代理不可用，请联系管理员") from exc
            ok = await asyncio.to_thread(doubao_gen.probe_employee_login,
                                         pool.accounts_dir / name / "cookie_state.json", proxy)
            owned(pool, name, actor(x_admin_key, "verify")["employee_id"])
            if ok is not None:
                pool.set_login_status(name, ok)
            return {"verified": ok}

    @router.post("/login", status_code=202)
    async def start(body: AddRequest, x_admin_key: str | None = Header(None)):
        flag = "verify" if body.relogin else "add"
        uid = actor(x_admin_key, flag)["employee_id"]
        service = login_service()
        if body.relogin:
            row = owned(service.pool, body.name, uid)
            if row["login_ok"] != 0:
                raise HTTPException(409, "请先验证登录状态，确认登录失效后再重新登录")
            idle(service, body.name)
        else:
            available(service, body.name)
        if notice := login_notice():
            raise HTTPException(409, notice)

        def authorize():
            job = service.jobs.get(body.name, {})
            if job.get("revoked") or actor(x_admin_key, flag)["employee_id"] != uid:
                raise LoginRejected("当前账号已变更，请重新登录")

        try:
            req, provider = service.prepare(LoginRequest(name=body.name, site="doubao", login_method=body.method,
                                                        phone=body.phone, terms_accepted=body.terms_accepted))
            operation = EmployeeLogin(service.pool, body.name, uid, authorize, body.relogin)
            try:
                service.start(req, provider, employee=operation)
            except Exception:
                operation.release()
                raise
            return {"job_id": operation.job_id}
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    def own_job(service, job_id, key):
        user = actor(key)
        for name, job in service.jobs.items():
            if job.get("job_id") == job_id and job.get("employee_id") == user["employee_id"]:
                flag = "verify" if job["kind"] == "relogin" else "add"
                if job.get("revoked") or not user["permissions"].get(flag):
                    raise HTTPException(403, "当前账号没有该操作权限")
                if flag == "verify":
                    owned(service.pool, name, user["employee_id"])
                return name, job
        raise HTTPException(404, "登录已结束，请刷新账号列表")

    @router.get("/login/{job_id}")
    async def progress(job_id: str, response: Response, x_admin_key: str | None = Header(None)):
        service = login_service()
        name, job = own_job(service, job_id, x_admin_key)
        response.headers["Cache-Control"] = "no-store, private"
        result = public_progress(job)
        if job.get("phase") == "duplicate":
            # 查询时重新核对可见范围。其他员工和管理员的账号不暴露序号、名称或归属。
            own = service.pool.list_employee_accounts(job["employee_id"])
            numbers = [f"#{row['account_no']}" for row in own if row["account_no"] in job["duplicate_account_nos"]]
            result["error"] += "。请查看账号 " + "、".join(numbers) if numbers else "。请联系管理员核对"
        return {"name": name, **result}

    @router.get("/login/{job_id}/screenshot")
    async def screenshot(job_id: str, x_admin_key: str | None = Header(None)):
        _, job = own_job(login_service(), job_id, x_admin_key)
        return phone_screenshot_response(job)

    @router.post("/login/{job_id}")
    async def interact(job_id: str, body: LoginAction, x_admin_key: str | None = Header(None)):
        service = login_service()
        name, job = own_job(service, job_id, x_admin_key)
        try:
            if body.action == "cancel":
                await service.cancel(name)
            elif body.action == "refresh":
                service.refresh_qr(name)
            else:
                service.answer(name, body.challenge_id, body.code)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True}

    return router
