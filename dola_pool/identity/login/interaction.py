"""单次登录的进度和人工确认。任务记录只含消息与一次性的挑战标识。"""
import asyncio
import re
import time
import uuid


class LoginCancelled(RuntimeError):
    """用户在授权窗口主动结束登录。"""


class LoginTimeout(RuntimeError):
    pass


class LoginControl:
    def __init__(self, update):
        self.update = update
        self.phone_trace = None
        self.replace_phone_proxy = None
        self.challenge_id = ""
        self.kind = ""
        self.code_length = 6
        self.deadline = 0.0
        self.actions = asyncio.Queue(maxsize=1)
        self.refresh_event = asyncio.Event()
        self.qr_refreshes = 0

    def stage(self, message: str, phase="authorizing"):
        self.update(phase=phase, stage=message)

    def set_qr(self, data_url: str):
        if not self.refresh_event.is_set():
            self.update(phase="waiting_user", qr_image=data_url, qr_updated_at=time.time())

    def invalidate_qr(self):
        self.qr_refreshes += 1
        self.update(qr_image=None, qr_updated_at=None, qr_refreshes=self.qr_refreshes)

    def clear_qr(self):
        self.update(qr_image=None, qr_updated_at=None)

    def request_refresh(self):
        self.clear_qr()
        self.refresh_event.set()

    def consume_refresh(self) -> bool:
        if self.refresh_event.is_set():
            self.refresh_event.clear()
            return True
        return False

    def clear(self):
        self.challenge_id = self.kind = ""
        self.deadline = 0.0
        self.refresh_event.clear()
        while not self.actions.empty():
            self.actions.get_nowait()
        self.update(challenge=None, qr_image=None, qr_updated_at=None)

    def submit(self, challenge_id: str, code: str = "", *, age_confirmed: bool = False):
        if not self.challenge_id or challenge_id != self.challenge_id or self.actions.full():
            raise ValueError("登录页面已变化，请刷新登录进度后重试")
        if self.deadline and time.monotonic() >= self.deadline:
            raise ValueError("登录确认已过期，请重新添加")
        if self.kind == "age":
            if age_confirmed is not True or code:
                raise ValueError("请由账号使用者本人确认已年满 18 周岁")
        elif age_confirmed:
            raise ValueError("当前登录无需年龄确认")
        code = code.strip()
        if self.kind == "code":
            if not re.fullmatch(r"[0-9]{4,6}", code) or (self.code_length and len(code) != self.code_length):
                raise ValueError("请输入六位验证码" if self.code_length == 6 else "请核对短信验证码的位数和数字")
        self.actions.put_nowait(code if self.kind == "code" else self.kind)
        self.challenge_id = ""
        self.update(challenge=None)

    async def ask(self, kind: str, stage: str, remaining: float, *, code_length: int | None = 6):
        if kind not in ("code", "continue", "age"):
            raise ValueError("不支持的登录确认方式")
        self.clear()
        self.kind = kind
        self.code_length = code_length
        self.deadline = time.monotonic() + remaining
        self.challenge_id = uuid.uuid4().hex
        challenge = {"id": self.challenge_id, "kind": kind, "expires_at": time.time() + remaining}
        if kind == "code" and code_length != 6:
            challenge["code_length"] = code_length
        self.update(phase="waiting_user", stage=stage, challenge=challenge)
        try:
            return await asyncio.wait_for(self.actions.get(), timeout=remaining)
        except TimeoutError:
            if kind == "age":
                raise LoginTimeout("等待本人确认年龄超时，未向 Dola 提交确认") from None
            raise LoginTimeout("登录等待超时，请重新添加") from None
        finally:
            self.clear()
            self.stage("正在等待授权结果")
