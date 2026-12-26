from concurrent.futures import ThreadPoolExecutor

import pytest

from dola_pool.tasks.store import PendingTaskLimitExceeded, RequestConflict, TaskStore


def test_atomic_claim_and_recovery(tmp_path):
    path = str(tmp_path / "jobs.db")
    stores = [TaskStore(path) for _ in range(2)]

    def submit(i, key="a", digest="hash", rid="one"):
        return stores[i % 2].create(str(i), "fast", "hello", "9:16", 5,
                                    api_key_hash=key, video_request=(rid, digest))

    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(submit, range(8)))
    assert results.count(None) == 1
    original = TaskStore(path).video_request("a", "one")
    assert original == str(results.index(None))
    assert set(results) == {None, original}
    with pytest.raises(RequestConflict):
        submit(10, digest="changed")
    assert stores[0].video_request("b", "one") is None
    assert submit(11, key="b") is None
    with pytest.raises(PendingTaskLimitExceeded):
        stores[0].create("12", "fast", "hello", "9:16", 5, api_key_hash="a",
                         video_request=("two", "hash"), max_pending=1)
    assert TaskStore(path).video_request("a", "two") is None


def test_http_replay_is_read_only(tmp_path, monkeypatch):
    import asyncio
    asyncio.run(_http_replay(tmp_path, monkeypatch))


async def _http_replay(tmp_path, monkeypatch):
    import asyncio
    import base64
    import io
    from types import SimpleNamespace

    import httpx
    from PIL import Image
    import config

    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "init.db"))
    monkeypatch.setattr(config, "POOL_DB_PATH", str(tmp_path / "pool.db"))
    import server

    store = TaskStore(str(tmp_path / "api.db"))
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(config, "API_KEYS", ["test-alpha", "test-beta"])
    monkeypatch.setattr(server, "pool", SimpleNamespace(available=True, accounts=[object()]))
    calls = []

    async def capture(tid, *_):
        calls.append(tid)

    monkeypatch.setattr(server, "_run_task", capture)
    monkeypatch.setattr(server, "materialize_data_urls", lambda refs: refs)
    images = []
    for color in ("red", "blue", "white"):
        buf = io.BytesIO()
        Image.new("RGB", (24, 24), color).save(buf, "PNG")
        images.append("data:image/png;base64," + base64.b64encode(buf.getvalue()).decode())
    payload = dict(model="doubao-seedance-2.0-fast", duration=5, prompt="移动",
                   resolution="720p", ratio="9:16", reference_images=images)
    headers = {"Authorization": "Bearer test-alpha", "Idempotency-Key": "comic-video-1"}
    path = "/v1/videos/generations"
    lookup = "/v1/video-requests/comic-video-1"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                base_url="http://localhost") as client:
        first = await client.post(path, json=payload, headers=headers)
        assert first.status_code == 200
        tid = first.json()["id"]
        server.pool.accounts.clear()
        assert (await client.post(path, json=payload, headers=headers)).json()["id"] == tid
        assert (await client.get(lookup, headers=headers)).json()["id"] == tid
        assert (await client.get(lookup, headers={"Authorization": "Bearer test-beta"})).status_code == 404
        assert (await client.post(path, json={**payload, "duration": 6}, headers=headers)).status_code == 409
        await asyncio.sleep(0)
        assert calls == [tid]
