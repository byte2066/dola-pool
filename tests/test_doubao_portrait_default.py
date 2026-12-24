"""新豆包账号首次验证时初始化素材合规承诺，使用离线设置接口。"""
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import config
from dola_pool.generation import doubao_gen as g
from dola_pool.identity import cookie_login
from dola_pool.identity.login import providers
from dola_pool.identity.login.interaction import LoginControl
from dola_pool.identity.login.models import LoginRequest
from dola_pool.network import account_transport
from test_doubao import _run

COOKIES = [{"name": "sessionid", "value": "test", "domain": ".doubao.com"}]
STATE = Path("accounts/new/cookie_state.json")


class Settings:
    BASE = "https://www.doubao.com"

    def __init__(self):
        self.logged_in = True
        self.status = 0
        self.calls = []
        self.writes = []
        self.apply = True
        self.timeout = False

    def dola_api_post_json(self, session, ctx, endpoint, body, **kwargs):
        self.calls.append(endpoint.rsplit("/", 1)[-1])
        if endpoint == "/creativity/user_config/get":
            if self.status == "error":
                raise TimeoutError("secret response")
            return {"code": 0, "data": {"config_map": {
                "1": {"watermark_option": {"is_on": True}},
                "2": {"portrait_auth": {"status": self.status}},
            }}}
        self.writes.append((endpoint, body))
        if self.apply:
            self.status = 1
        if self.timeout:
            raise TimeoutError("secret response")
        return {"code": 0}


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "DOUBAO_AUTO_PORTRAIT_AUTH", True)
    monkeypatch.setattr(config, "DOUBAO_CONFIRM_MATERIAL_AUTH", False)
    monkeypatch.setattr(cookie_login, "browser_backend_available", lambda: (False, "offline"))
    monkeypatch.setattr(account_transport, "requests_proxy", lambda name: None)
    dp = Settings()
    monkeypatch.setattr(g, "_site", lambda: dp)
    monkeypatch.setattr(g, "_session", lambda *_: (SimpleNamespace(close=lambda: None), {}, {}))
    monkeypatch.setattr(g, "_check_login", lambda *_: (dp.logged_in, "test login"))
    return dp


def add(verify=True):
    return _run(cookie_login.import_cookie_account("new", COOKIES, require_login=verify))


@pytest.mark.parametrize("method", ["qr", "cookie", "batch"])
def test_new_logins_enable_only_account_setting_and_verify_once(settings, method):
    if method == "batch":
        pool = Mock(accounts=[])
        pool.find_by_sessionid.return_value = []
        result = _run(cookie_login.import_cookie_accounts_from_text(
            pool, "sessionid=test", name_prefix="new", site="doubao"))
        assert result["created"] == ["new1"] and not result["unverified"]
        path = Path("accounts/new1/cookie_state.json")
    else:
        async def scan(*_args):
            return COOKIES
        actions = SimpleNamespace(qr=scan, import_cookies=cookie_login.import_cookie_account)
        req = LoginRequest(name="new", site="doubao", login_method=method,
                           cookies="sessionid=test" if method == "cookie" else "")
        provider = providers.default_registry().resolve(req.site, method)
        provider.validate(req)
        result = _run(provider.run(req, LoginControl(lambda **_: None), actions))
        assert result.verified
        path = STATE
    assert settings.calls == ["get", "set", "get"]
    assert settings.writes == [("/creativity/user_config/set",
                                 {"config_type": 2, "config_value": {"portrait_auth": {"status": 1}}})]
    settings.status = 0  # 初始化完成后用户主动关闭，验证和日常探测都不得重新开启。
    assert g.probe_login(path)[0]
    assert g.hello_probe(path)["portrait_auth"] is False
    assert len(settings.writes) == 1


@pytest.mark.parametrize("verify", [True, False])
def test_defer_until_verified(settings, verify):
    settings.logged_in = False
    assert not add(verify)["verified"]
    assert not settings.calls
    settings.logged_in = True
    if verify:
        assert g.probe_login(STATE)[0]
    else:
        assert g.hello_probe(STATE)["portrait_auth"] is True
    assert len(settings.writes) == 1 and settings.status == 1


@pytest.mark.parametrize("initial", [1, "1", 2, None, True, "error"])
def test_no_write_when_enabled_or_unknown(settings, initial, caplog):
    settings.status = initial
    assert add()["verified"]
    assert settings.calls == ["get"] and not settings.writes
    assert "secret response" not in caplog.text
    settings.status = 0
    assert g.probe_login(STATE)[0]
    assert len(settings.writes) == (0 if str(initial) == "1" else 1)


@pytest.mark.parametrize("timeout", [False, True])
def test_failed_readback_keeps_login_and_retries_later(settings, timeout, caplog):
    settings.timeout = timeout
    settings.apply = False
    assert add()["verified"]
    assert settings.calls == ["get", "set", "get"]
    assert "secret response" not in caplog.text
    settings.apply = True
    assert g.hello_probe(STATE)["portrait_auth"] is True
    assert len(settings.writes) == 2
    settings.status = 0
    assert g.hello_probe(STATE)["portrait_auth"] is False
    assert len(settings.writes) == 2


def test_opt_out_at_import_or_before_verification(settings, monkeypatch):
    monkeypatch.setattr(config, "DOUBAO_AUTO_PORTRAIT_AUTH", False)
    assert add()["verified"]
    monkeypatch.setattr(config, "DOUBAO_AUTO_PORTRAIT_AUTH", True)
    assert g.probe_login(STATE)[0]
    other = _run(cookie_login.import_cookie_account("other", COOKIES, require_login=False))
    monkeypatch.setattr(config, "DOUBAO_AUTO_PORTRAIT_AUTH", False)
    assert g.probe_login(other["cookie_state_file"])[0]
    assert not settings.calls


def test_concurrent_verification_and_probe_send_one_write(settings, monkeypatch):
    assert not add(False)["verified"]
    entered, overlap, release = threading.Event(), threading.Event(), threading.Event()
    post = settings.dola_api_post_json

    def blocking_post(session, ctx, endpoint, body, **kwargs):
        if endpoint.endswith("/set"):
            entered.set()
            assert release.wait(5)
        return post(session, ctx, endpoint, body, **kwargs)

    monkeypatch.setattr(settings, "dola_api_post_json", blocking_post)
    with ThreadPoolExecutor(max_workers=2) as workers:
        verify = workers.submit(g.probe_login, STATE)
        assert entered.wait(5)
        monkeypatch.setattr(g, "_check_login", lambda *_: (True, overlap.set() or "ok"))
        probe = workers.submit(g.hello_probe, STATE)
        assert overlap.wait(5)
        release.set()
        assert verify.result(timeout=5)[0] and probe.result(timeout=5)["portrait_auth"] is True
    assert len(settings.writes) == 1
