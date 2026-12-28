"""An unavailable download is not a lost generation. No real upstream requests."""
import asyncio
import time

import pytest

import config
from dola_pool.dialogue.generation_errors import OfficialDeliveryError
from test_auto_recover import FakePool, _run, _server


class LinkPool(FakePool):
    def __init__(self):
        super().__init__([])
        self.refreshes = []
        self.reply = {"ok": True, "video_url": "https://example.com/clip.mp4", "video_duration": 8,
                      "delivery_status": "delivered", "watermark_status": "unwatermarked"}

    def refresh_doubao_download(self, account, vid, **kwargs):
        self.refreshes.append((account, vid, kwargs))
        return self.reply


@pytest.fixture
def api(tmp_path, monkeypatch):
    srv = _server(tmp_path, monkeypatch, LinkPool())
    monkeypatch.setattr(srv, "_auth", lambda *_: {"api_key_hash": None})
    monkeypatch.setattr(srv, "_admin_auth", lambda *_: None)
    monkeypatch.setattr(srv, "_recover_locks", {})
    srv.store.update("video_t1", model="doubao-seedance-2.0-fast", duration=8, status="processing",
                     execution_mode="chat", delivery_policy="link_only", require_unwatermarked=1,
                     source_strategy="official_download_only")
    return srv


def fail(srv, **kwargs):
    exc = OfficialDeliveryError("视频已生成，交付未完成", account="acc1", doubao_download_vid="original", **kwargs)
    exc.quota_claimed = True
    srv._finish_official_delivery_failure("video_t1", srv.store.get("video_t1"), exc,
                                          stop_watch=False, auto_refresh=True)


def test_original_link_retried_without_failure_window_or_second_claim(api, monkeypatch):
    async def scenario():
        expected = api.pool.reply
        api.pool.reply = None
        fail(api)
        public = await api.get_video("video_t1", None)
        assert public.status == "processing" and not public.error and not public.video_url
        assert api.store.recovering_tasks()[0]["recover_state"] == "watching"
        async with asyncio.timeout(4):
            while not api.pool.refreshes:
                await asyncio.sleep(.01)
            api.pool.reply = expected
            while "video_t1" in api.RECOVERING:
                await asyncio.sleep(.01)
        assert (await api.get_video("video_t1", None)).status == "completed"
        assert api.store.get("video_t1")["recover_state"] == "recovered"
        assert api.pool.refreshes == [("acc1", "original", dict(
            strict=True, require_unwatermarked=True, source_strategy="official_download_only",
            allow_source_fallback=False))] * 2
        assert not api.pool.claimed and not api.pool.calls
    _run(scenario())


@pytest.mark.parametrize("remaining", [3600, 60])
def test_conversation_watcher_refreshes_link_even_if_deadline_shortens(api, monkeypatch, remaining):
    monkeypatch.setattr(config, "RECOVER_TIMEOUT_SECONDS", 10800)
    deadline = time.time() + remaining
    api.store.update("video_t1", status="failed", recover_state="watching", recover_until=deadline)

    async def unavailable(*args, **kwargs):
        exc = OfficialDeliveryError("视频已生成，直链暂不可用", account="acc1", doubao_download_vid="original")
        exc.quota_claimed = True
        raise exc

    monkeypatch.setattr(api, "_read_chat_video", unavailable)
    _run(asyncio.wait_for(api._recover_loop("video_t1"), 4))
    row = api.store.get("video_t1")
    assert row["status"] == "completed" and row["recover_state"] == "recovered"
    assert row["recover_until"] <= min(deadline, time.time() + 900)
    assert [request[:2] for request in api.pool.refreshes] == [("acc1", "original")]
    assert not api.pool.claimed and not api.pool.calls and not api.RECOVERING


def test_restart_without_conversation_and_manual_race(api):
    api.store.update("video_t1", status="failed", conversation_id=None, delivery_status="link_unavailable",
                     recover_state="watching", recover_until=time.time()+100, doubao_download_vid="original")
    assert api.store.recovering_tasks()[0]["id"] == "video_t1"

    async def race():
        await asyncio.gather(api._recover_loop("video_t1"), api.admin_work_task_recover("video_t1", None))
    _run(race())
    assert api.store.get("video_t1")["status"] == "completed"
    assert len(api.pool.refreshes) == len(api.pool.claimed) == 1


def test_manual_request_during_link_retry_keeps_single_watcher(api, monkeypatch):
    async def rejected(*args, **kwargs):
        raise OfficialDeliveryError("不合规", delivery_status="watermark_rejected", account="acc1")

    monkeypatch.setattr(api.pool, "site_of", lambda _: api.sites.DOUBAO, raising=False)
    monkeypatch.setattr(api, "_read_chat_video", rejected)
    api.store.update("video_t1", status="failed", recover_state="watching", recover_until=time.time() + 60,
                     delivery_status="link_unavailable", doubao_download_vid="original")

    async def scenario():
        ready = api.pool.reply
        api.pool.reply = None
        watcher = asyncio.create_task(api._recover_loop("video_t1"))
        async with asyncio.timeout(5):
            while not api.pool.refreshes:
                await asyncio.sleep(.01)
            result = await api.admin_work_task_recover("video_t1", None)
            assert result["recover_state"] == "watching"
            assert len(api.pool.refreshes) == 1 and "video_t1" in api.RECOVERING
            api.pool.reply = ready
            await watcher
        assert (await api.get_video("video_t1", None)).status == "completed"
        assert api.store.get("video_t1")["recover_state"] == "recovered" and not api.RECOVERING
        assert len(api.pool.refreshes) == 2 and len(api.pool.claimed) == 1

    _run(scenario())


@pytest.mark.parametrize("reason", ["expired", "wrong_vid", "short", "disabled", "watermark", "invalid"])
def test_refresh_does_not_relax_checks_or_resubmit(api, monkeypatch, reason):
    async def scenario():
        if reason == "disabled":
            monkeypatch.setattr(config, "RECOVER_TIMEOUT_SECONDS", 0)
        if reason == "wrong_vid":
            api.pool.reply["doubao_download_vid"] = "foreign"
        if reason == "short":
            api.pool.reply["video_duration"] = 2
        fail(api, delivery_status="watermark_rejected" if reason == "watermark" else "link_unavailable",
             validation_error="参数不符" if reason == "invalid" else "")
        if reason == "expired":
            api.store.update("video_t1", recover_until=time.time()-1)
        await asyncio.sleep(.01)
        async with asyncio.timeout(2):
            while "video_t1" in api.RECOVERING:
                await asyncio.sleep(.01)
        row = api.store.get("video_t1")
        assert (await api.get_video("video_t1", None)).status == "failed"
        assert row["recover_state"] != "watching" and row["doubao_download_vid"] == "original"
        assert len(api.pool.refreshes) == int(reason in ("wrong_vid", "short"))
        assert not api.pool.calls and not api.pool.claimed
    _run(scenario())
