"""正式视频 API 到调度、回执、恢复的离线回归。只用临时库、合成图片和协议桩。"""
import asyncio
import base64
import json
import time
from pathlib import Path

import pytest
from fastapi import HTTPException, Request

import config
from dola_pool.dialogue import doubao_plan as plan
from dola_pool.generation import doubao_gen as gen, doubao_receipts as receipts
from test_doubao_chat_trial import (DIALOGUE, FAST, IMAGES, Trial, admin, attached, bound_video, chain,
                                    offline, parent, proposal, sample_images)


@pytest.fixture
def api(admin, monkeypatch):
    async def online(*_):
        return True, ""

    async def playable(result):
        return result

    async def complete(*_):
        return dict(video_url="/videos/test.mp4", video_duration=11, video_width=720, video_height=1280)

    monkeypatch.setattr(config, "DOUBAO_FAST_DPLUS", True)
    monkeypatch.setattr(config, "RECOVER_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(admin, "_auth", lambda *_: admin._anonymous_client())
    monkeypatch.setattr(admin.pool, "ensure_live_egress", online)
    monkeypatch.setattr(admin.pool, "_web_playable", playable)
    monkeypatch.setattr(admin, "_completion_fields", complete)
    monkeypatch.setattr(gen, "_site", lambda: pytest.fail("未设置离线上游"))
    monkeypatch.setattr(gen, "_media_duration", lambda _: 11)
    return admin


def upstream(monkeypatch, *, direct=False, ack=True):
    offer = proposal(chat_ability=DIALOGUE)
    dp = Trial(([] if direct else [offer, offer]) + [chain(parent())], [chain(bound_video())])
    dp.ack = ack
    dp.uploads = []

    def upload(*args):
        dp.uploads.append(Path(args[-1]).read_bytes())
        return {"uri": IMAGES[len(dp.uploads) - 1]}

    dp.upload_image = upload
    monkeypatch.setattr(gen, "_site", lambda: dp)
    return dp


async def submit(api, **changes):
    data = dict(prompt="湖面与帆船", model=FAST, seconds=11, ratio="9:16", reference_images=sample_images(),
                reference_source="unspecified", delivery_policy="download")
    data.update(changes)

    async def receive():
        return {"type": "http.request", "body": json.dumps(data).encode()}

    request = Request({"type": "http", "headers": [(b"content-type", b"application/json")]}, receive)
    return await api.create_video(request, None)


async def finish(api, **changes):
    new = await submit(api, **changes)
    assert new.status == "queued" and new.doubao_strategy is None
    async with asyncio.timeout(5):
        while True:
            row = api.store.get(new.id)
            if row["status"] in ("completed", "failed") and new.id not in api._ACTIVE_CHAT_PLANS:
                return row, await api.get_video(new.id, None)
            await asyncio.sleep(.01)


@pytest.mark.parametrize("mode", ["auto", "chat"])
def test_public_native_video_uses_original_request_without_plan(api, monkeypatch, mode):
    monkeypatch.setattr(config, "DOUBAO_FAST_DPLUS", False)
    dp = upstream(monkeypatch, direct=True)
    row, public = asyncio.run(finish(api, execution_mode=mode, resolution="720p"))
    assert public.status == "completed", public.error
    assert not row["doubao_chat_plan"] and public.doubao_strategy is None
    assert dp.first["chat_ability"]["ability_type"] == 17
    param = json.loads(dp.first["chat_ability"]["ability_param"])
    assert (param["duration"], param["ratio"], param["model"]) == (11, "9:16", "seedance_v2.0")
    assert dp.submits == 1 and not dp.replies
    assert public.reference_binding == "verified" and not receipts.latest(row).get("trial")


@pytest.mark.parametrize("mode,direct", [("auto", False), ("chat", True)])
def test_public_fast_four_images_order_and_single_confirmation(api, monkeypatch, mode, direct):
    dp = upstream(monkeypatch, direct=direct)
    row, public = asyncio.run(finish(api, execution_mode=mode, resolution="720p"))
    assert public.status == "completed", public.error
    assert row["doubao_chat_plan"] == "dialogue_specs_v3"
    assert (public.execution_mode, public.doubao_strategy, public.strategy_version) == ("chat", "dialogue_specs", 3)
    assert public.reference_binding == "verified"
    assert dp.submits == 1 and len(dp.replies) == int(not direct)
    assert dp.uploads == [base64.b64decode(url.split(",")[1]) for url in sample_images()]
    assert dp.first["chat_ability"] == DIALOGUE
    msg, = dp.first["messages"]
    images, text = msg["content_block"]
    assert [v["image"]["uri"] for v in images["content"]["attachment_block"]["attachments"]] == IMAGES
    assert "湖面与帆船" in text["content"]["text_block"]["text"]
    attempt, = receipts.history(row["attempt_history"])
    receipt = receipts.latest(row)
    assert attempt["input_group"] and attempt["submit_intent_at"] <= attempt["conversation_at"]
    assert receipt["has_video"] and receipt["confirmed"] is (not direct)
    if direct:
        assert "intent_at" not in receipt["trial"]
    else:
        assert receipt["trial"]["intent_at"] <= receipt["trial"]["reply_ack_at"]
        assert "11 秒" in dp.replies[0]
    assert row["reference_images"] == "[]"


async def wait_recovery(api):
    new = await submit(api)
    async with asyncio.timeout(5):
        while True:
            row = api.store.get(new.id)
            if row["recover_state"] in ("gave_up", "recovered"):
                return row
            await asyncio.sleep(.01)


def test_lost_confirmation_ack_recovers_same_conversation(api, monkeypatch):
    dp = upstream(monkeypatch, ack=False)
    dp.mains[-1] = chain(attached(*IMAGES), bound_video())
    monkeypatch.setattr(config, "RECOVER_TIMEOUT_SECONDS", 60)

    row = asyncio.run(wait_recovery(api))
    assert row["status"] == "completed" and row["recover_state"] == "recovered", row["error"]
    assert row["conversation_id"] == "conv1" and dp.submits == len(dp.replies) == 1
    receipt = receipts.latest(row)
    assert receipt["binding"] == "verified" and receipt["trial"]["intent_at"]
    assert not receipt["confirmed"] and "reply_ack_at" not in receipt["trial"]


@pytest.mark.parametrize("boundary", ["initial", "confirm"])
def test_failed_intent_write_blocks_send(api, monkeypatch, boundary):
    dp = upstream(monkeypatch)
    persist = api.store.update_chat_attempt

    def fail(*args, **kw):
        last = json.loads(kw["attempt_history"])[-1]
        if ("submit_intent_at" in last if boundary == "initial"
                else "intent_at" in last.get("doubao_receipt", {}).get("trial", {})):
            raise OSError("模拟持久化失败")
        return persist(*args, **kw)

    monkeypatch.setattr(api.store, "update_chat_attempt", fail)
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and "模拟持久化失败" in row["error"]
    assert public.error == "视频生成失败"
    assert dp.submits == int(boundary == "confirm") and not dp.replies
    assert public.failure_stage == ("generation_failed" if boundary == "initial" else "acceptance_unconfirmed")
    assert bool(api._retry_block(row)) is (boundary == "confirm")


@pytest.mark.parametrize("duplicate", ["empty", "same", "same_bytes"])
def test_original_images_must_be_distinct(api, monkeypatch, duplicate):
    dp = upstream(monkeypatch)
    image = sample_images()[0]
    if duplicate == "same_bytes":
        row, public = asyncio.run(finish(api, reference_images=[image, image.replace("image/png", "image/jpeg")]))
        assert row["status"] == "failed" and "重复" in row["error"]
        assert public.error == "视频生成失败"
    else:
        with pytest.raises(HTTPException) as err:
            asyncio.run(submit(api, reference_images=[image, "" if duplicate == "empty" else image]))
        assert err.value.status_code == 422
    assert not dp.uploads and not dp.submits


def test_initial_transport_error_no_second_attempt(api, monkeypatch):
    dp = upstream(monkeypatch)

    def fail(*_, **kw):
        dp.submits += 1
        raise OSError("模拟首发响应中断")

    dp.submit_chat_completion = fail
    row, public = asyncio.run(finish(api))
    assert dp.submits == 1 and public.status == "failed"
    assert public.failure_stage == "acceptance_unconfirmed" and api._retry_block(row)
    assert len(receipts.history(row["attempt_history"])) == 1


@pytest.mark.parametrize("conversation", [None, "conv1"])
def test_interrupted_dispatch_never_resubmits_after_intent(api, monkeypatch, conversation):
    task_id = "video_restart"
    api.store.create(task_id, FAST, "湖面", "9:16", 11, doubao_chat_plan="dialogue_specs_v2")
    attempt = dict(account="db1", submit_intent_at=time.time(), doubao_strategy=plan.DPLUS,
                   strategy_version=2, conversation_id=conversation)
    api.store.update(task_id, status="processing", execution_mode="chat", account="db1", attempt=1,
                     attempt_history=json.dumps([attempt]), conversation_id=conversation)
    api.store.recover_runtime_jobs()
    seen = []

    async def read_only(row):
        seen.append(row["conversation_id"])
        api.store.update(task_id, status="completed")

    monkeypatch.setattr(api, "_resume_pure_conversation", read_only)
    monkeypatch.setattr(api, "_run_task_once", lambda *_: pytest.fail("不可再次派号"))
    row = api.store.get(task_id)
    asyncio.run(api._run_task(task_id, FAST, "湖面", "9:16", 11, [], api._task_client(row)))
    asyncio.run(api._resume_task(row))  # 旧看门狗快照
    after = api.store.get(task_id)
    assert seen == ([conversation] if conversation else [])
    assert after["status"] == ("completed" if conversation else "failed")
    if not conversation:
        assert receipts.failure_stage(after) == "acceptance_unconfirmed" and api._retry_block(after)


@pytest.mark.parametrize("params", [
    {"model": "doubao-seedance-2.0-mini"}, {"execution_mode": "work"}, {"ratio": None},
    {"reference_images": sample_images()[:1]}, {"resolution": "1080p"}, {"size": "1080x1920"},
])
def test_non_target_requests_keep_previous_path(api, monkeypatch, params):
    seen = []

    async def generate(*args, **kw):
        seen.append(kw.get("doubao_chat_plan"))
        raise RuntimeError("模拟普通派发")

    monkeypatch.setattr(api.pool, "generate_video", generate)
    row, public = asyncio.run(finish(api, **params))
    assert seen == [None] and not row["doubao_chat_plan"]
    assert public.doubao_strategy is None and public.strategy_version is None


@pytest.mark.parametrize("enabled", [False, True])
def test_dispatch_respects_original_setting_after_toggle(api, monkeypatch, enabled):
    monkeypatch.setattr(config, "DOUBAO_FAST_DPLUS", enabled)
    seen = []

    async def generate(*args, **kw):
        seen.append(kw.get("doubao_chat_plan"))
        raise RuntimeError("模拟派发")

    async def run():
        new = await submit(api)
        monkeypatch.setattr(config, "DOUBAO_FAST_DPLUS", not enabled)
        async with asyncio.timeout(5):
            while api.store.get(new.id)["status"] != "failed":
                await asyncio.sleep(.01)

    monkeypatch.setattr(api.pool, "generate_video", generate)
    asyncio.run(run())
    assert seen == [plan.PUBLIC_PLAN if enabled else None]


def test_auto_picked_work_account_uses_work_mode(api, monkeypatch):
    seen = []

    async def execute(account, *args, **kw):
        seen.append((kw["execution_mode"], kw["work_mode"], kw.get("doubao_strategy")))
        raise TimeoutError("模拟工作模式中断")

    monkeypatch.setattr(api.pool, "_doubao_work_only", lambda _: True)
    monkeypatch.setattr(api.pool, "_generate_effective", execute)
    row, public = asyncio.run(finish(api))
    assert seen == [("work", True, None)] and row["requested_mode"] == "auto"
    assert public.execution_mode == "work" and public.doubao_strategy is None
    assert public.failure_stage is None and not api._retry_block(row)


def test_watchdog_and_concurrent_dispatch_share_one_submission(api, monkeypatch):
    dp = upstream(monkeypatch)
    start = asyncio.Event()
    release = asyncio.Event()
    generate = api.pool.generate_video

    async def gate(*args, **kw):
        start.set()
        await release.wait()
        return await generate(*args, **kw)

    async def run():
        new = await submit(api)
        await asyncio.wait_for(start.wait(), 3)
        row = api.store.get(new.id)
        info = dict(waiting=[row], stuck=[row], orphans=[])
        monkeypatch.setattr(api.store, "stale_pending_tasks", lambda **_: info)
        assert not api._watchdog_plan()
        assert api.store.get(new.id)["status"] == "queued"
        await api._run_task(new.id, FAST, "湖面", "9:16", 11, [], api._task_client(row))
        await api._resume_task(row)
        release.set()
        while new.id in api._ACTIVE_CHAT_PLANS:
            await asyncio.sleep(.01)
        return api.store.get(new.id)

    monkeypatch.setattr(api.pool, "generate_video", gate)
    row = asyncio.run(asyncio.wait_for(run(), 5))
    assert row["status"] == "completed" and dp.submits == len(dp.replies) == 1


def test_stale_thread_cannot_overwrite_state_or_send(api, monkeypatch):
    calls = []

    async def hold(account, *args, **kw):
        calls.append(kw["on_poll"])
        raise TimeoutError("模拟上传超时")

    monkeypatch.setattr(api.pool, "_generate_effective", hold)
    row, public = asyncio.run(finish(api))
    assert public.failure_stage == "generation_failed"
    with pytest.raises(RuntimeError):
        calls[0](time.time(), doubao_submitting=True)
    assert api.store.get(row["id"]) == row


@pytest.mark.parametrize("field,value", [
    ("status", "failed"), ("account", "db2"), ("conversation_id", "other"), ("attempt_history", "[]"),
])
def test_storage_compare_and_set_rejects_changed_attempt(api, field, value):
    api.store.create("task", FAST, "湖面", "9:16", 11, doubao_chat_plan=plan.PUBLIC_PLAN)
    api.store.update("task", status="processing", account="db1", execution_mode="chat",
                     conversation_id="conv1", attempt_history="[{}]")
    api.store.update("task", **{field: value})
    before = api.store.get("task")
    with pytest.raises(RuntimeError):
        api.store.update_chat_attempt("task", "db1", "conv1", "[{}]", attempt_history="[]")
    assert api.store.get("task") == before


@pytest.mark.parametrize("receipt,extra,expected", [
    ({}, {}, "acceptance_unconfirmed"),
    ({"confirmed": True}, {}, "acceptance_unconfirmed"),
    ({"tool": "image_to_video"}, {}, "generation_unconfirmed"),
    ({"trial": {"execution_at": 1}}, {}, "generation_unconfirmed"),
    ({"has_video": True}, {}, "delivery_incomplete"),
    ({"has_video": True}, {"validation_status": "failed"}, "delivery_validation"),
    ({"tool": "image_to_video"}, {"recover_state": "watching"}, "recovering"),
    ({}, {"failure_code": "710022002"}, "generation_failed"),
])
def test_public_failure_evidence(api, receipt, extra, expected):
    attempt = dict(doubao_strategy=plan.DPLUS, strategy_version=2, submit_intent_at=1,
                   account="db1", conversation_id="conv1", doubao_receipt=receipt)
    api.store.create("job", FAST, "湖面", "9:16", 11, doubao_chat_plan="dialogue_specs_v2")
    api.store.update("job", status="failed", account="db1", execution_mode="chat",
                     conversation_id="conv1", attempt_history=json.dumps([attempt]), **extra)
    response = asyncio.run(api.get_video("job", None))
    assert response.failure_stage == expected and response.strategy_version == 2


@pytest.mark.parametrize("allowed", [True, False])
def test_default_reference_source_preserves_material_checks(api, monkeypatch, allowed):
    from dola_pool.dialogue.prompt_context import AI_REFERENCE_NOTE
    dp = upstream(monkeypatch)

    async def check(*_, **kw):
        assert kw.get("force") is True
        return {"ok": True, "portrait_auth": True}

    monkeypatch.setattr(config, "DEFAULT_REFERENCE_SOURCE", "ai_generated")
    monkeypatch.setattr(api.pool, "probe_hello_async", check)
    monkeypatch.setattr(gen, "_creation_config",
                        lambda *_: {"2": {"portrait_auth": {"status": int(allowed)}}})
    row, public = asyncio.run(finish(api, reference_source=None))
    if allowed:
        assert public.status == "completed", public.error
        assert AI_REFERENCE_NOTE in dp.first["messages"][0]["content_block"][1]["content"]["text_block"]["text"]
        assert dp.submits == len(dp.replies) == 1
    else:
        assert public.status == "failed" and public.failure_stage == "generation_failed"
        assert not dp.uploads and not dp.submits and not api._retry_block(row)


def test_existing_queue_keeps_empty_plan_after_schema_upgrade(tmp_path):
    import sqlite3
    from dola_pool.tasks.store import TaskStore

    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, model TEXT, prompt TEXT, ratio TEXT, "
                   "duration INTEGER, status TEXT, video_url TEXT, error TEXT, created_at REAL, updated_at REAL)")
        db.execute("INSERT INTO tasks(id,model,status) VALUES('legacy',?,'queued')", (FAST,))
    db.close()
    tasks = TaskStore(str(path))
    row = tasks.get("legacy")
    assert row["doubao_chat_plan"] == "" and row["status"] == "queued"
    tasks.create("new", FAST, "湖面", "9:16", 11, doubao_chat_plan=plan.PUBLIC_PLAN)
    assert tasks.get("new")["doubao_chat_plan"] == plan.PUBLIC_PLAN


def test_wrong_image_echo_stops_without_retry(api, monkeypatch):
    dp = upstream(monkeypatch)
    dp.mains = [proposal(images=IMAGES[::-1], chat_ability=DIALOGUE)]
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and dp.submits == 1 and not dp.replies
    assert receipts.latest(row)["trial"]["echo_order"] == "reordered"
    assert api._retry_block(row)


def test_no_data_after_first_ack_recovers_without_reply(api, monkeypatch):
    dp = upstream(monkeypatch, direct=True)
    dp.mains = [dp.DolaNoDataError("temporary"), chain(attached(*IMAGES), bound_video())]
    monkeypatch.setattr(config, "RECOVER_TIMEOUT_SECONDS", 60)

    row = asyncio.run(wait_recovery(api))
    assert row["status"] == "completed" and row["recover_state"] == "recovered"
    assert dp.submits == 1 and not dp.replies and receipts.latest(row)["binding"] == "verified"


def test_terminal_status_during_preparation_blocks_late_dispatch(api, monkeypatch):
    dp = upstream(monkeypatch)

    async def stopped(*_):
        row, = api.store.recoverable_queued_tasks()
        api.store.update(row["id"], status="failed", error="模拟准备期间任务已停止")
        return True, ""

    monkeypatch.setattr(api.pool, "ensure_live_egress", stopped)
    row, public = asyncio.run(finish(api))
    assert not dp.submits and not dp.uploads and public.status == "failed"
    assert row["error"] == "模拟准备期间任务已停止" and not row["attempt_history"]


def test_first_intent_survives_interruption_without_conversation(api, monkeypatch):
    async def interrupted(account, *args, **kw):
        kw["on_poll"](time.time(), doubao_submitting=True)
        raise asyncio.CancelledError()

    monkeypatch.setattr(api.pool, "_generate_effective", interrupted)
    row, public = asyncio.run(finish(api))
    assert public.failure_stage == "acceptance_unconfirmed" and api._retry_block(row)
    assert not api.store.recoverable_queued_tasks()


@pytest.mark.parametrize("pure,vid", [(True, "v0abc"), (False, "v0abc"), (False, "")])
def test_link_only_manual_recovery_preserves_ack_and_claim(api, monkeypatch, pure, vid):
    dp = upstream(monkeypatch, direct=True)
    dp.mains = [chain(attached(*IMAGES), bound_video())]
    trial = dict(strategy=plan.DPLUS, version=2, intent_at=123, reply_ack_at=124)
    attempt = dict(account="db1", conversation_id="conv1", doubao_strategy=plan.DPLUS, strategy_version=2,
                   submit_intent_at=120, doubao_receipt=dict(trial=trial, confirmed=True,
                                                             submitted_count=4, has_video=True))
    api.store.create("job", FAST, "湖面", "9:16", 11, doubao_chat_plan="dialogue_specs_v2",
                     account="db1", execution_mode="chat", delivery_policy="link_only",
                     reference_images=json.dumps(IMAGES))
    api.store.update("job", status="failed", attempt_history=json.dumps([attempt]), conversation_id="conv1",
                     doubao_download_vid=vid, delivery_status="link_unavailable", quota_claimed=1,
                     quota_claim_state="completed")
    refreshed = []

    def refresh(account, expected_vid, **kwargs):
        refreshed.append((account, expected_vid))
        return {"ok": False}

    def deliver(dp, session, ctx, conv, received_vid, duration, vm, error, **kw):
        assert (kw["account"], conv, received_vid) == ("db1", "conv1", "v0abc")
        assert not error
        return dict(delivery="link", doubao_download_vid=received_vid, delivery_status="delivered",
                    video_duration=duration, watermark_status="unwatermarked")

    async def fields(task, result, *args):
        return dict(video_url="/videos/link", video_duration=11, delivery_status=result["delivery_status"],
                    doubao_download_vid=result["doubao_download_vid"])

    monkeypatch.setattr(api.pool, "is_pure_account", lambda _: pure)
    monkeypatch.setattr(api.pool, "refresh_doubao_download", refresh)
    monkeypatch.setattr(api.pool, "claim_recovered", lambda *a, **kw: pytest.fail("不得重复记账"))
    monkeypatch.setattr(gen, "_deliver_link_only", deliver)
    monkeypatch.setattr(api, "_completion_fields", fields)
    response = asyncio.run(api.admin_work_task_recover("job", None))
    after = api.store.get("job")
    assert response["ok"] and after["status"] == "completed" and after["quota_claimed"] == 1
    assert refreshed == ([("db1", vid)] if vid else [])
    assert dp.reads and not dp.submits and not dp.replies
    restored = receipts.latest(after)
    assert restored["confirmed"] and restored["binding"] == "verified"
    assert {key: restored["trial"][key] for key in trial} == trial
