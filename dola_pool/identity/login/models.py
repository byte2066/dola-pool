"""登录请求与结果。密码和会话内容不进入任务摘要。"""
from dataclasses import dataclass
from typing import Callable

from pydantic import BaseModel, Field


class DuplicateLogin(ValueError):
    """本次没有新增账号。命中的序号仅供管理端和本地诊断使用。"""

    def __init__(self, account_nos: list[int]):
        super().__init__("该豆包账号已入池，本次未新增。按登录身份判重，账号名不代表绑定号码")
        self.account_nos = sorted(set(account_nos))


class LoginRequest(BaseModel):
    name: str
    site: str | None = None
    login_method: str | None = None
    email: str = ""
    phone: str = Field("", repr=False)
    terms_accepted: bool = Field(False, strict=True)
    password: str = Field("", repr=False)
    totp: str = Field("", repr=False)
    cookies: str = Field("", repr=False)
    cookie_skip_verify: bool = False
    proxy_id: str | None = None


@dataclass(frozen=True)
class LoginResult:
    source: str
    verified: bool


@dataclass(frozen=True)
class LoginActions:
    """外部操作由应用入口装配。策略可独立测试，无需启动 FastAPI 或浏览器。"""
    google: Callable
    apple: Callable
    qr: Callable
    phone: Callable
    import_cookies: Callable
    bind_proxy: Callable
    get_proxy: Callable
    set_proxy: Callable
    record_login_environment: Callable | None = None
    phone_hub: object | None = None
