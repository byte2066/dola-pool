"""全历史离线回放。显式传入 DOLA_VIDEO_HISTORY_DB 才读本机库，不打印原始消息或账号。

默认使用脱敏状态快照。可用 DOLA_VIDEO_HISTORY_DB=$PWD/tasks.db python -m pytest -q -s tests/test_doubao_history.py 读原库。
仅显式加 DOLA_HISTORY_AI_REVIEW=1 时，按该库的配置发送审核文本，可能产生 AI 费用。
缺失的旧卡片不能重建。按实存回执测试分流、阶段和恢复。另对有完整方案文字的记录
走生成器和确认前二读，使用合成附件、身份、展示块和响应，且在确认回执处停止。
"""
from collections import Counter
from contextlib import closing
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from urllib.parse import unquote, urlsplit

import pytest

from dola_pool.dialogue import dola_responder as ai, doubao_plan as plan
from dola_pool.dialogue.generation_errors import UpstreamReplyError
from dola_pool.generation import doubao_receipts as receipts
from test_doubao_chat_trial import DIALOGUE, Trial, admin, offline, proposal
from test_doubao_dplus_v3 import general_plan
from test_doubao_general_confirmation import run


@pytest.fixture(scope="module")
def history_db():
    source = os.environ.get("DOLA_VIDEO_HISTORY_DB")
    if not source:
        pytest.skip("未指定只读历史库")
    with closing(sqlite3.connect(Path(source).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        yield db


@pytest.fixture(scope="module")
def videos(history_db):
    rows = [dict(r) for r in history_db.execute("""
            SELECT id,model,account,conversation_id,execution_mode,doubao_chat_plan,attempt_history,attempt,
                   status,validation_status,validation_error,failure_code,upstream_error,error,recover_state,
                   reference_count,duration,ratio,created_at,finished_at,video_url,video_duration,
                   delivery_status,delivery_policy,requested_resolution,upscale_auto,upscale_status,
                   video_width,video_height,storage_url,prompt FROM tasks WHERE task_type='video' ORDER BY created_at,id
        """)]
    assert rows
    return rows


def test_all_attempts_and_delivery(videos):
    counts = Counter()
    eligible = []
    for i, row in enumerate(videos, 1):
        attempts = receipts.history(row["attempt_history"])
        is_route = row["model"] == receipts.FAST_ID and row["reference_count"]
        assert len(attempts) == row["attempt"], i
        counts[row["status"]] += 1
        last = receipts.latest(row)
        assert last == (attempts[-1].get("doubao_receipt", {}) if attempts else {}), i
        for attempt in attempts:
            counts["attempts"] += 1
            saved = attempt.get("doubao_receipt") or {}
            current = receipts.Receipt()
            current.restore(saved)
            assert current.has_video == bool(saved.get("has_video")), i
            assert current.search == (saved.get("binding") == "search"), i
            assert current.input_conflict == (saved.get("binding") == "mismatch"), i
            assert not current.expected, i  # 不能把历史摘要当作原始上传清单
            if is_route and saved.get("expected"):
                counts["routes"] += 1
        if is_route:
            eligible.append(row)
        stage = receipts.failure_stage(row)
        public = receipts.execution_stage(row)
        if row["status"] == "completed":
            assert stage is None and row["validation_status"] == "passed", i
            if receipts.public_dplus(row):
                assert public == "delivered" and last.get("has_video"), i
            if last.get("binding") == "verified":
                assert row["reference_count"] == last["matched"] == last["expected"], i
                counts["verified"] += 1
        else:
            assert public != "delivered", i
            if row["recover_state"] == "watching":
                assert stage == "recovering", i
            elif row["validation_status"] == "failed":
                assert stage == "delivery_validation", i
            elif row["model"] == receipts.FAST_ID and "710022004" in (row["error"] or ""):
                assert stage == "rate_limited", i
        if receipts.public_dplus(row):
            assert receipts.may_have_submitted(row), i
            if not last.get("tool") and (last.get("trial") or {}).get("reply_ack_at"):
                assert public in ("awaiting_confirmation", "acknowledged", "execution_notice", "delegated", "executing", "delivered"), i
    stats = receipts.route_stats(reversed(eligible))
    assert sum(s["samples"] for s in stats.values()) == counts["routes"]
    assert sum(s["verified_creator"] for s in stats.values()) == sum(
        r["status"] == "completed" and receipts.latest(r).get("binding") == "verified"
        and receipts.latest(r).get("agent") == "Agent-Creation" for r in eligible)
    print("回执回归", len(videos), dict(counts))


class AckObserved(BaseException):
    """离线测试在确认回执处停止，不为历史失败任务伪造成功视频。"""


def _replay(row, tmp_path, monkeypatch):
    trial = receipts.latest(row)["trial"]
    review = trial["review"]
    count = row["reference_count"]
    role = trial.get("first_role", "")
    text = review["text"]
    refs = [f"ref{i}" for i in range(count)]
    offer = proposal(text, agent=role, images=refs, chat_ability=DIALOGUE,
                     ai_creation_res_code=plan.CREATION_PREFLIGHT if role == "Agent-Creation" else "")
    if review.get("display") in ("elapsed", "elapsed_skill"):
        # 原展示块不落库，只模拟已知只读展示；真实指纹判断由专门的正反例覆盖。
        offer["messages"][-1] = general_plan(text)["messages"][-1]
    elif not review["text_only"] or "〔敏感行已隐藏〕" in text:
        offer["messages"][-1]["content_block"].append({"content": {"opaque_block": {"unknown": True}}})
    dp = Trial([offer, offer], [])
    # 仅回放已经取得方案的请求。离线素材设置桩与已通过的前置检查一致。
    from dola_pool.generation import doubao_gen
    monkeypatch.setattr(doubao_gen, "_creation_config", lambda *_: {"2": {"portrait_auth": {"status": 1}}})

    def stop(now, doubao_receipt=None, **kwargs):
        if doubao_receipt and doubao_receipt.get("confirmed"):
            assert doubao_receipt["trial"]["reply_ack_at"]
            raise AckObserved()

    try:
        run(dp, tmp_path, monkeypatch, duration=row["duration"], count=count, prompt=row["prompt"],
            doubao_strategy=plan.DPLUS,
            doubao_version=3, on_poll=stop, on_conversation_id=lambda *_: None)
    except AckObserved:
        assert dp.submits == len(dp.replies) == 1 and dp.reply_images == [[]]
        return True
    except UpstreamReplyError as exc:
        assert not exc.allow_account_retry and not dp.replies and dp.submits == 1
        return False
    pytest.fail("回放应在确认或拒绝处结束")


# 只锁定已人工核对的旧误拦文本。未收录的新失败不能仅因类别相似就期望被放行。
_REVIEWED = {
    "3d411c539f0093de",  # 声明按上传顺序使用全部 8 张，另以图1至图8简写
    "0013c673a6378f61", "c5475f4165837d76",  # 9 图的道闸与人物、车辆、物件位置说明
    "d6bf8fd5f1c71b6a", "a965b8d88f15629b",  # 两条九图场景中的收费亭
    "2d16325b5fb51ea4", "2164ed3b9b40d03f",  # 剧中屏幕、用图表
    "071e3d07a68c3f81", "4371ab7bbd670721", "1310f4e28ac6bbbb", "6221d433fcea5c0d",  # 标题、用途
    "bf955bb8ae071db3",  # 特效外观参考
    "724ac00179e1c0de", "0d2578daae5054e3", "ad19a85e1da91156", "b8b72f29970c32c3",  # 道具、形态
}


_real_completion = ai._completion
_real_enabled = ai.enabled


def test_all_saved_v3_offers(videos, history_db, tmp_path, monkeypatch):
    counts = Counter()
    calls = []
    live = os.environ.get("DOLA_HISTORY_AI_REVIEW") == "1"
    if live:
        # 只恢复首轮审核模型。视频、图片、上传、发送确认及其他代答仍由离线桩隔离。
        setting = history_db.execute("SELECT value FROM app_settings WHERE key='ai_responder'").fetchone()
        monkeypatch.setattr(ai, "SETTINGS", ai.normalize(json.loads(setting[0])))
        monkeypatch.setattr(ai, "enabled", _real_enabled)
        assert ai.enabled()

        async def review(settings, system, data):
            assert system == ai.FIRST_OFFER_PROMPT
            if calls:
                await asyncio.sleep(1)
            calls.append(1)
            answer, error = await _real_completion(settings, system, data)
            if error == ai._REVIEW_LIMITED:
                pytest.fail(f"第 {len(calls)} 次审核遇到 AI 限流，停止外部调用")
            return answer, error
        monkeypatch.setattr(ai, "_completion", review)
    mismatches = []
    verdicts = []
    original = ai.DialogueResponder.review_offer

    async def record(reviewer, offer):
        verdict, images = await original(reviewer, offer)
        verdicts.append(verdict)
        return verdict, images

    monkeypatch.setattr(ai.DialogueResponder, "review_offer", record)
    for i, row in enumerate(videos, 1):
        trial = receipts.latest(row).get("trial", {})
        review = trial.get("review")
        if not review or trial.get("version") != 3:
            continue
        assert row["ratio"] == "9:16"
        if row["reference_count"] > 9:
            # 旧记录仍可读；旧版有些十图任务甚至收到过确认，实际从未成功。
            assert row["status"] != "completed", f"历史成功输入超出新上限，第{i}条"
            with pytest.raises(ValueError, match="最多 9 张"):
                _replay(row, tmp_path, monkeypatch)
            counts["over_limit"] += 1
            continue
        verdicts.clear()
        sent = _replay(row, tmp_path, monkeypatch)
        assert len(verdicts) <= 1, i
        if trial.get("reply_ack_at"):
            expected = "preserved"
        elif (trial.get("intent_at") and trial.get("first_verdict") == "confirm"
              and review.get("kind") == "generation" and not review.get("blocked")
              and "【确认请求受限】" in (row.get("error") or "")
              and receipts.failure_stage(row) == "rate_limited"):
            # 本地已核准。离线确认桩不会重现豆包拒收，单列且不计入历史误拦。
            expected = "limited_at_confirmation"
        elif hashlib.sha256(review["text"].encode()).hexdigest()[:16] in _REVIEWED:
            expected = "reclassified"
        else:
            expected = "blocked"
        if sent != (expected != "blocked"):
            mismatches.append((i, expected, verdicts[0] if verdicts else "precheck"))
        else:
            counts[expected] += 1
    print("方案回放", sum(counts.values()) + len(mismatches), dict(counts), "真实 AI 调用", len(calls))
    assert not mismatches
    if live:
        assert len(calls) == counts["preserved"] + counts["reclassified"] + counts["limited_at_confirmation"]
    assert counts["preserved"] and counts["blocked"]


def test_public_results_and_local_media(videos, admin, monkeypatch):
    """重新走查询接口，校验每条可用的历史成片，不访问任何远程地址。"""
    monkeypatch.setattr(admin, "_auth", lambda _: {"api_key_hash": None})
    by_id = {r["id"]: r for r in videos}
    monkeypatch.setattr(admin.store, "get_for_client", lambda task_id, _: by_id[task_id])
    checked = Counter()
    root = Path(os.environ["DOLA_VIDEO_HISTORY_DB"]).resolve().parent / "downloads"
    for i, row in enumerate(videos, 1):
        public = asyncio.run(admin.get_video(row["id"], None))
        if row["status"] != "completed":
            assert public.status != "completed", i
            continue
        assert public.status == "completed" and public.video_url, i
        if row["delivery_status"] != "downloaded":
            continue
        name = Path(unquote(urlsplit(row["video_url"]).path)).name
        path = root / name
        assert path.is_file() and not path.is_symlink() and path.suffix == ".mp4", i
        probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                "stream=width,height,duration", "-of", "json", str(path)],
                               timeout=15, capture_output=True)
        assert probe.returncode == 0, i
        stream, = json.loads(probe.stdout)["streams"]
        assert abs(float(stream["duration"]) - row["duration"]) < 0.25, i
        assert (stream["width"], stream["height"]) == (row["video_width"], row["video_height"]), i
        checked[public.reference_binding or "other"] += 1
    print("历史查询", len(videos), "本地成片", sum(checked.values()), dict(checked))


def test_image_history(history_db, admin):
    """对全库其余任务核对错误和本地原文件，验证图片响应组装，不调用生成服务。"""
    from PIL import Image
    root = Path(os.environ["DOLA_VIDEO_HISTORY_DB"]).resolve().parent / "downloads"
    assert not history_db.execute("SELECT 1 FROM tasks WHERE task_type NOT IN ('image','video') OR task_type IS NULL").fetchone()
    counts = Counter()
    for i, row in enumerate(history_db.execute("""
        SELECT status,error,model,video_url,video_width,video_height,video_size,work_video_results
        FROM tasks WHERE task_type='image' ORDER BY created_at,id
    """), 1):
        counts[row["status"]] += 1
        if row["status"] != "completed":
            assert row["status"] == "failed" and row["error"] and not row["video_url"], i
            continue
        results = json.loads(row["work_video_results"] or "[]") or [
            dict(video_url=row["video_url"], width=row["video_width"], height=row["video_height"])]
        images = []
        for resource in results:
            name = Path(unquote(urlsplit(resource["video_url"]).path)).name
            path = root / name
            assert path.is_file() and not path.is_symlink(), i
            if not images:
                assert path.stat().st_size == row["video_size"], i
            with Image.open(path) as img:
                assert img.size == (resource["width"], resource["height"]), i
                img.verify()
            images.append(dict(local_path=str(path)))
        result = admin._image_response(dict(model=row["model"], images=images), "url")
        assert [item["url"].split("/")[-1] for item in result["data"]] == [
            Path(item["local_path"]).name for item in images], i
    print("图片回放", sum(counts.values()), dict(counts))


def test_prior_route_order_in_repeated_batches(videos):
    """按方案指纹定位三批，无需硬编码账号。只用该批派单之前的回执和近 24 小时用量。"""
    for fingerprint, expected in [
        ("724ac00179e1c0de", [4, 5, 1, 3, 2]), ("ad19a85e1da91156", [4, 5, 2, 3, 1]),
        ("0013c673a6378f61", [1, 2, 4, 3]),
    ]:
        found = next((i for i, r in enumerate(videos) if hashlib.sha256(
            receipts.latest(r).get("trial", {}).get("review", {}).get("text", "").encode()
        ).hexdigest()[:16] == fingerprint), None)
        if found is None:
            continue
        start = videos[found]["created_at"]
        batch = [r for r in videos if abs(r["created_at"] - start) < 15]
        start = batch[0]["created_at"]
        earlier = [r for r in reversed(videos) if r["model"] == receipts.FAST_ID and r["reference_count"]
                   and 0 < (r["finished_at"] or 0) < start and r["recover_state"] != "watching"
                   and r["id"].startswith("video_")]
        used = Counter(r["account"] for r in earlier if r["status"] == "completed"
                       and start - r["finished_at"] < 86400)
        stats = receipts.route_stats(earlier)
        ranks = [receipts.route_rank(stats.get(r["account"], {}), used[r["account"]], multi=True) for r in batch]
        order = sorted(range(1, len(ranks) + 1), key=lambda n: ranks[n - 1])
        assert order == expected
        if len(batch) == 4:
            assert ranks[2][0] == 2 and stats[batch[2]["account"]]["recent_limits"] == 3
        else:
            assert max(ranks[3:]) < min(ranks[:3])
        print("派单前历史排序（本批序号）", order)


def test_frozen_history_survives_database_expiry():
    """2026-12-25 全部视频的状态快照。原文、时间、账号、会话、媒体和凭据均未留存。

    账号为样本内序号。仅保留证据存在与否、协议枚举、计数及固定的错误类别。
    每条记录校验查询阶段，再按线上任务筛选规则复算排序，防止库清理后回归静默消失。
    """
    source = Path(__file__).parent / "fixtures" / "doubao_video_history.jsonl"
    history = []
    totals = Counter()
    for i, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
        row = json.loads(line)
        attempts = row["attempt_history"]
        last = attempts[-1]
        row.update(account=last["account"], conversation_id=last.get("conversation_id"),
                   attempt=len(attempts), attempt_history=json.dumps(attempts, ensure_ascii=False))
        assert [receipts.execution_stage(row), receipts.failure_stage(row)] == row["stages"], i
        assert receipts.latest(row) == last.get("doubao_receipt", {}), i
        totals[row["status"]] += 1
        totals["attempts"] += len(attempts)
        if (not row.get("test") and row["model"] == receipts.FAST_ID and row["reference_count"]
                and row.get("recover_state") != "watching"):
            history.append(row)
    assert totals == dict(completed=35, failed=68, attempts=120)
    stats = receipts.route_stats(reversed(history))
    aggregate = sum((Counter(s) for s in stats.values()), Counter())
    assert aggregate == dict(samples=104, creator=41, image=35, general_video=5, videos=35, delivered=32,
                             verified_creator=27, handoff_misses=23, recent_outcomes=43, recent_limits=6,
                             recent_delivered=19, recent_verified=19, recent_misses=12)
    assert Counter(receipts.route_rank(s, 0, multi=True)[0] for s in stats.values()) == {-1: 8, 0: 1, 1: 4, 2: 2}
