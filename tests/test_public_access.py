"""公网 HTTP 契约。全部用临时库、虚构输入及本进程 ASGI 请求。"""
import hashlib
import secrets
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

import config
import server
from dola_pool.api import http_policy
from dola_pool.identity import user_store
from dola_pool.tasks.store import TaskStore


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "API_KEYS", [])
    monkeypatch.setattr(config, "ADMIN_KEY", "")
    monkeypatch.setattr(config, "PUBLIC_BASE", "https://pool.example")
    monkeypatch.setattr(user_store, "DB_PATH", str(tmp_path / "pool.db"))
    monkeypatch.setattr(server, "ADMIN_SESSIONS", {})
    monkeypatch.setattr(server, "LOGIN_FAILURES", http_policy.LoginFailures())
    store = TaskStore(str(tmp_path / "tasks.db"))
    monkeypatch.setattr(server, "store", store)
    yield TestClient(server.app, base_url="https://pool.example")
    store._conn.close()


def bootstrap(monkeypatch):
    password = secrets.token_hex(24)
    monkeypatch.setattr(config, "ADMIN_KEY", password)
    user_store._seed()
    return {"username": "admin", "password": password}


def test_seed_requires_separate_password_and_preserves_existing_owner(client, monkeypatch):
    user_store._seed()
    assert user_store.list_users() == []
    monkeypatch.setattr(config, "ADMIN_KEY", "x" * 14)
    with pytest.raises(ValueError):
        user_store._seed()
    shared = secrets.token_hex(20)
    monkeypatch.setattr(config, "ADMIN_KEY", shared)
    monkeypatch.setattr(config, "API_KEYS", [shared])
    with pytest.raises(ValueError):
        user_store._seed()
    original = bootstrap(monkeypatch)
    bootstrap(monkeypatch)
    assert client.post("/api/admin/login", json=original).status_code == 200
    with pytest.raises(ValueError):
        user_store.create_user("another", "short")
    with pytest.raises(ValueError):
        user_store.update_user("admin", password="short")


def test_panel_session_is_private_and_logout_survives_restart(client, monkeypatch):
    body = bootstrap(monkeypatch)
    path = "/api/admin/login"
    assert client.post(path, json=body, headers={"Origin": "https://canvas.example"}).status_code == 403
    login = client.post(path, json=body, headers={"Origin": "https://pool.example"})
    assert login.status_code == 200 and "no-store" in login.headers["cache-control"]
    assert login.headers["x-frame-options"] == "DENY"
    headers = {"X-Admin-Key": login.json()["token"]}
    other = {"X-Admin-Key": client.post(path, json=body).json()["token"]}
    assert client.get("/api/admin/users", headers=headers).json()["current_username"] == body["username"]
    assert client.post("/api/admin/logout", headers=headers).status_code == 200
    assert client.get("/api/admin/users", headers=headers).status_code == 401
    server.ADMIN_SESSIONS.clear()
    assert client.get("/api/admin/users", headers=headers).status_code == 401
    assert client.get("/api/admin/users", headers=other).status_code == 200


def test_previous_session_format_requires_new_login(client, monkeypatch):
    bootstrap(monkeypatch)
    old = secrets.token_urlsafe(32)
    with sqlite3.connect(user_store.DB_PATH) as conn:
        conn.execute("INSERT INTO admin_sessions VALUES (?, 'admin', 'owner', ?)",
                     (hashlib.sha256(old.encode()).hexdigest(), time.time() + 3600))
    assert client.get("/api/admin/users", headers={"X-Admin-Key": old}).status_code == 401


def test_login_cooldown_is_scoped_and_expires(client, monkeypatch):
    body = bootstrap(monkeypatch)
    class Clock:
        now = 1.0

        @classmethod
        def monotonic(cls):
            return cls.now

    monkeypatch.setattr(http_policy, "time", Clock)
    for _ in range(5):
        server.LOGIN_FAILURES.record("testclient", "admin", False)
    limited = client.post("/api/admin/login", json=body)
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) > 0
    assert not server.LOGIN_FAILURES.retry_after("testclient", "other")
    assert not server.LOGIN_FAILURES.retry_after("other", "admin")
    Clock.now += 61
    assert client.post("/api/admin/login", json=body).status_code == 200


def test_request_limits_and_validation_privacy(client):
    path = "/api/admin/login"
    marker = secrets.token_hex()
    invalid = client.post(path, json={"username": "admin", "password": [marker]})
    assert invalid.status_code == 422 and marker not in invalid.text
    for data in (b"x" * 4097, iter([b"x" * 4096, b"x"])):
        assert client.post(path, content=data, headers={"content-type": "application/json"}).status_code == 413


def test_key_required_when_store_empty_or_last_key_revoked(client):
    for path in ("/v1/videos", "/v1/videos/generations", "/v1/images/edits",
                 "/v1/images/generations", *server.ARK_TASK_PATHS):
        assert client.post(path, json={}).status_code == 401
    url = "/v1/videos/task"
    assert client.get(url).status_code == 401
    store = server.store
    key = store.create_key("client")["key"]
    store.create("task", "seedance-2.5", "hello", "9:16", 5, api_key_hash=store.hash_api_key(key))
    headers = {"Authorization": f"Bearer {key}"}
    own = client.get(url, headers=headers)
    assert own.status_code == 200 and "no-store" in own.headers["cache-control"]
    store.update_key(key, enabled=0)
    assert client.get(url, headers=headers).status_code == 401
    assert client.get(url).status_code == 401


def test_health_anonymous_is_cheap_and_keyed_keeps_capacity(client, monkeypatch):
    async def capacity():
        return {"queue": {"workers": 5}}
    monkeypatch.setattr(server, "health", capacity)
    assert client.get("/health").json() == {"ok": True, "version": server.APP_VERSION}
    key = secrets.token_hex(24)
    monkeypatch.setattr(config, "API_KEYS", [key])
    assert client.get("/health", headers={"Authorization": "Bearer " + key}).json()["queue"]["workers"] == 5


def test_http_references_do_not_accept_internal_file_names(client, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "REFERENCE_FILE_DIR", str(tmp_path))
    image = tmp_path / "internal.png"
    image.write_bytes(b"fixture")
    key = server.store.create_key("client")["key"]
    for path, payload in [
        ("/v1/videos", {"prompt": "p", "reference_images": [str(image)]}),
        ("/v1/images/edits", {"prompt": "p", "model": "doubao-seedream-5.0-flash", "image": str(image)}),
        (server.ARK_TASK_PATHS[1], {"content": [{"type": "image_url", "image_url": {"url": str(image)}}]}),
    ]:
        result = client.post(path, json=payload, headers={"Authorization": "Bearer " + key})
        assert result.status_code == 422 and "公网" in result.json()["detail"]
    assert image.read_bytes() == b"fixture"


def test_cross_origin_preflight_excludes_panel(client):
    options = {"Origin": "https://canvas.example", "Access-Control-Request-Method": "POST",
               "Access-Control-Request-Headers": "Authorization,Idempotency-Key"}
    assert client.options("/api/admin/login", headers=options).status_code == 403
    assert client.options("/v1/videos", headers={**options, "Origin": "https://unlisted.invalid"}).status_code == 400


def test_public_media_keeps_range_support_for_generated_files_only(client, monkeypatch, tmp_path):
    media = next(route.app for route in server.app.routes if route.path == "/videos")
    monkeypatch.setattr(media, "all_directories", [str(tmp_path)])
    (tmp_path / "result.mp4").write_bytes(b"0123456789")
    (tmp_path / "notes.txt").write_text("internal")
    assert client.get("/videos/notes.txt").status_code == 404
    response = client.get("/videos/result.mp4", headers={"Range": "bytes=3-5"})
    assert response.status_code == 206 and response.content == b"345"
    assert "no-store" in response.headers["cache-control"]
    assert response.headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize("endpoint", ["generations", "edits"])
def test_canvas_can_read_terminal_image_receipt(client, monkeypatch, endpoint):
    origin = "https://canvas.example"
    cors = next(m for m in server.app.user_middleware if m.cls is server.CORSMiddleware)
    monkeypatch.setitem(cors.kwargs, "allow_origins", [origin])
    monkeypatch.setattr(server.app, "middleware_stack", None)

    async def timeout(*args, **kwargs):
        import asyncio
        raise asyncio.TimeoutError

    monkeypatch.setattr(server.pool, "generate_image", timeout)
    key = server.store.create_key("canvas")["key"]
    response = client.post(
        f"/v1/images/{endpoint}",
        json={"model": "doubao-seedream-4.5", "prompt": "一个圆形"},
        headers={"Origin": origin, "Authorization": "Bearer " + key},
    )
    assert response.status_code == 504
    assert response.headers["access-control-allow-origin"] == origin
    row, = server.store.recent_tasks(1)
    assert response.headers["x-dola-image-status"] == row["status"] == "failed"
    assert response.headers["x-dola-image-task-id"] == row["id"]
    exposed = {h.strip().lower() for h in response.headers["access-control-expose-headers"].split(",")}
    assert {"x-dola-image-status", "x-dola-image-task-id"} <= exposed
