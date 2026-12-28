"""员工的豆包登录：先在临时目录核验，只在授权、绑定和身份仍匹配时发布。"""
import asyncio
import json
import logging
import tempfile
import time
import uuid
from dataclasses import replace
from functools import partial
from pathlib import Path

import config
from dola_pool.generation import doubao_gen, sites
from dola_pool.identity import cookie_login, doubao_account
from dola_pool.identity.doubao_login import DoubaoLoginError
from dola_pool.identity.login.models import DuplicateLogin
from dola_pool.network import proxy_store

log = logging.getLogger(__name__)


class LoginRejected(ValueError):
    """可直接展示给员工的消息，不携带其他账号或代理信息。"""


def domestic_proxy(name, expected=None):
    info = proxy_store.get_account_proxy(name)
    if (not info or info["site_scope"] != "doubao" or info["mode"] != "static"
            or (expected and expected != info["id"])):
        raise LoginRejected("账号原代理不可用，请联系管理员")
    return info["id"]


class EmployeeLogin:
    def __init__(self, pool, name, employee_id, authorize, relogin):
        self.pool = pool
        self.name = name
        self.employee_id = employee_id
        self.authorize = authorize
        self.relogin = relogin
        self.job_id = uuid.uuid4().hex
        self.reservation = None
        if relogin:
            self.proxy_id = domestic_proxy(name)
        else:
            self.proxy_id, self.reservation = proxy_store.reserve_employee_proxy(name, employee_id)

    def summary(self):
        return {"employee_id": self.employee_id, "job_id": self.job_id,
                "kind": "relogin" if self.relogin else "add"}

    def release(self):
        if self.reservation:
            proxy_store.release_reservation(self.name, self.reservation)
            self.reservation = None

    @staticmethod
    def public_error(exc):
        if isinstance(exc, (LoginRejected, DoubaoLoginError)):
            return str(exc)
        log.warning("员工登录未完成 (%s)", type(exc).__name__)
        return "登录未完成，请检查权限和代理状态后重试"

    def check(self):
        self.authorize()
        domestic_proxy(self.name, self.proxy_id)
        if self.relogin:
            row = self.pool._meta(self.name)
            if not row or row["employee_id"] != self.employee_id:
                raise LoginRejected("账号不可用")
        elif (self.pool.accounts_dir / self.name).exists():
            raise LoginRejected("账号名已占用，请重新添加")

    async def execute(self, req, provider, control, actions):
        async with self.pool._use_account(self.name, "verifying"):
            self.check()
            snapshot = proxy_store.proxy_snapshot_for(self.name, site="doubao")
            if req.name != self.name or (provider.key == "phone" and (
                    not control.phone_trace or control.phone_trace.attempt != self.job_id)):
                raise LoginRejected("登录任务不一致，已停止保存")
            save = partial(self.save, expected_phone=req.phone, trace=control.phone_trace)
            actions = replace(actions, import_cookies=save)
            if provider.key == "phone" and actions.phone_hub is not None:
                from dola_pool.phone_workers.integration import employee_route
                actions = replace(actions, phone=employee_route(actions.phone_hub, self, actions.phone))
            if self.relogin:
                actions = replace(actions, qr=partial(actions.qr, relogin=True),
                                  phone=partial(actions.phone, relogin=True))
            elif provider.key == "phone" and self.reservation:
                async def replace_proxy():
                    nonlocal snapshot
                    self.check()
                    try:
                        self.proxy_id, _ = await asyncio.to_thread(
                            proxy_store.reserve_employee_proxy, self.name, self.employee_id,
                            replace=(self.proxy_id, self.reservation))
                    except ValueError as exc:
                        raise LoginRejected(str(exc)) from None
                    self.check()
                    snapshot = proxy_store.proxy_snapshot_for(self.name, site="doubao")
                    return self.proxy_id

                control.replace_phone_proxy = replace_proxy
            result = await provider.run(req, control, actions)
            try:
                proxy_store.record_login_environment(self.name, site="doubao", method=provider.key,
                                                     browser="Patchright + Chromium", **snapshot)
            except Exception as exc:
                log.warning("员工登录环境未保存 (%s)", type(exc).__name__)
            return result

    def check_identity(self, incoming):
        # 只有当前会话明确对应的主身份可用于判重或覆盖。辅助标识只用于发现冲突。
        uid, secondary = incoming
        root = self.pool.accounts_dir
        if self.relogin:
            original, _ = sites.doubao_login_keys(root / self.name / "cookie_state.json")
            if not uid or original != uid:
                raise LoginRejected("无法确认是原豆包账号，请使用原账号重试或联系管理员")
        if not uid:
            raise LoginRejected("无法确认当前豆包账号身份，请联系管理员核对")
        numbers = []
        for name in self.pool.accounts:
            old_uid, old_secondary = sites.doubao_login_keys(root / name / "cookie_state.json")
            if secondary and old_secondary == secondary and old_uid != uid:
                raise LoginRejected("账号身份存在冲突，请联系管理员核对")
            if not self.relogin and old_uid == uid:
                row = self.pool.generation_identity(name)
                if not row:
                    raise LoginRejected("账号记录已变化，请联系管理员核对")
                numbers.append(row["account_no"])
        if numbers:
            raise DuplicateLogin(numbers)

    async def save(self, name, cookies, *, require_login, expected_phone="", trace=None):
        if name != self.name:
            raise LoginRejected("登录任务不一致，已停止保存")
        self.check()
        cookie_login.validate_cookie_site(cookies, "doubao")
        cookies = cookie_login.normalize_cookies(cookies)
        incoming = sites._doubao_identity(cookies) or ("", "")
        if self.relogin or not incoming[0]:
            self.check_identity(incoming)
        root = self.pool.accounts_dir
        root.mkdir(exist_ok=True, parents=True)
        with tempfile.TemporaryDirectory(prefix=".employee-", dir=root) as tmp:
            stage = Path(tmp)
            cookie_login._write_cookie_state(stage, cookies, {})
            state = stage / "cookie_state.json"
            proxy = proxy_store.proxy_url_for(name, site="doubao")
            ok, phone_check = await asyncio.to_thread(
                doubao_gen.inspect_employee_login, state, proxy, expected_phone)
            if trace:
                trace.phone_check = phone_check
            if not ok:
                raise LoginRejected("暂时无法确认登录状态，请重试" if ok is None else "登录已失效，请重试")
            self.check()
            if phone_check == "mismatch":
                raise LoginRejected("本次登录的豆包绑定号码与申请号码不符，已停止保存，请核对扫码账号")
            if expected_phone and phone_check not in ("partial_match", "full_match"):
                raise LoginRejected("暂时无法核对豆包绑定号码，本次未保存，请稍后重试")
            # 核验期间其他窗口可能已入池。复核暂存身份，判重至发布之间不让出事件循环。
            staged = json.loads(state.read_text(encoding="utf-8"))
            if sites._doubao_identity(staged["cookies_list"]) != incoming:
                raise LoginRejected("登录期间账号身份已变化，已停止保存")
            self.check_identity(incoming)
            if self.relogin:
                state.replace(root / name / "cookie_state.json")
                self.pool.set_login_status(name, True)
            else:
                if config.DOUBAO_AUTO_PORTRAIT_AUTH:
                    (stage / doubao_account.PORTRAIT_AUTH_PENDING).touch(mode=0o600)
                self.publish(stage, root / name)
            self.pool.refresh_doubao_account_type(name)
        return {"verified": True}

    def publish(self, stage, target):
        # 账号元数据和代理绑定同属号池库。独立连接避免与调度线程共用事务。
        # 目录与标识同时发布。若在移动后、提交前崩溃，启动时可用预留恢复创建人。
        (stage / proxy_store.PUBLISH_MARKER).write_bytes(self.reservation.encode())
        conn = proxy_store._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if target.exists() or conn.execute("SELECT 1 FROM accounts_meta WHERE name=?", (self.name,)).fetchone():
                raise LoginRejected("账号或代理状态已变化，请重新添加")
            proxy_store.finalize_employee_binding(conn, self.name, self.proxy_id, self.reservation,
                                                  self.employee_id, time.time())
            stage.rename(target)
            try:
                conn.commit()
            except Exception:
                target.rename(stage)
                raise
            self.reservation = None
            proxy_store.clear_publish_marker(target / proxy_store.PUBLISH_MARKER)
        finally:
            conn.close()
