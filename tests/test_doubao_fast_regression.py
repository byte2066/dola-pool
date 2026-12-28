"""跨批次回归。合成方案保留真实标点、角色和交接方式，不带账号或分镜。"""
import asyncio
import json

import pytest

from dola_pool.generation import doubao_gen as gen, doubao_receipts as receipts
from test_doubao import _pool, _run
from test_doubao_chat_trial import FAST, DIALOGUE, admin, chain, offline, proposal
from test_doubao_dplus_v3 import (ACK_TEXT, SPEC_LINES, USES_WITH_NAMES, QUESTION, general_plan,
                                  prompt_request, confirmed_watch)
from test_doubao_public_dplus import api, finish, upstream
from test_doubao_general_confirmation import reject_offer
from test_doubao_threads import recover


def offer(suffix):
    return general_plan(SPEC_LINES + USES_WITH_NAMES.replace("外观与材质。", "外观与材质" + suffix + "。") + QUESTION)


def test_numbered_scene_in_general_review(api, monkeypatch):
    dp = upstream(monkeypatch)
    text = SPEC_LINES + USES_WITH_NAMES.replace("图3（公园）", "图3三洋巷尾") + QUESTION
    dp.mains[:2] = [general_plan(text)] * 2
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and public.reference_binding == "verified", public.error
    assert dp.submits == 1 and dp.replies == [ACK_TEXT]
    assert receipts.latest(row)["trial"]["review"]["text"] == text


@pytest.mark.parametrize("description", [
    "；用于第一镜头", "；用于第一人称镜头", "；用于第2个镜头", "；用于第十二个镜头",
    "；全片仅出现一部", "；画面中仅出现一面", "；保持五官与体型",
    "；仅呈现一辆车，不并排展示多视图", "；约 45 岁醇厚男中音，带轻微北方口音",
    "；事故后变为压扁变形、盒盖撑开、丝带歪斜的状态", "；事故后横卧并滚动至路沿",
    "，浅绿底深绿条纹的陶瓷碗，带弯曲手柄", "，深蓝棉布、短袖白衬衫",
    "；只出现一辆", "；各镜头只出现一支", "，镜头内仅呈现一把伞",
])
def test_subject_description_does_not_change_execution(api, monkeypatch, description):
    dp = upstream(monkeypatch)
    dp.mains[:2] = [offer(description)] * 2
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and public.reference_binding == "verified", public.error
    assert dp.submits == 1 and dp.replies == [ACK_TEXT] and dp.reply_images == [[]]
    assert description in receipts.latest(row)["trial"]["review"]["text"]


@pytest.mark.parametrize("features", ["五官，发型，服饰", "人物，五官、发型、服装"])
def test_comma_separated_feature_list_preserves_confirmation(api, monkeypatch, features):
    dp = upstream(monkeypatch)
    text = SPEC_LINES + USES_WITH_NAMES.replace("五官、发型与造型", features) + QUESTION
    dp.mains[:2] = [general_plan(text)] * 2
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and public.reference_binding == "verified"
    assert dp.submits == 1 and dp.replies == [ACK_TEXT]
    assert receipts.latest(row)["trial"]["review"]["text"] == text


@pytest.mark.parametrize("extra", [
    "；用于第三张照片的特写", "；用于第2幅图片的外观参考", "；用于第四张的动作",
    "；全片仅使用一张原图", "；仅呈现一辆车，不使用图3", "；仅出现一个，忽略最后一张",
    "；保持五官并切换为Mini", "；保持人物体型，素材改为网图", "；事故后变为1080p",
    "；事故后变为横屏", "；若未授权则停下",
    "；仅出现一辆，请购买会员", "；改为12秒", "；请补充材料", "；授权使用肖像",
    "；保持服装；放弃其余的图片", "；保持外观，改为手动选择", "；是否同意",
    "，发布到小红书，画面中仅出现一部手机", "，发布到小红书；保持外观",
    "；用于镜头1并删掉第四张照片中的人物", "；用于镜头1并删掉第四张照片中的道具",
    "；完成后发布到朋友圈", "；保持人物并删掉第四张照片", "；保持造型并将第二张与第一张交换",
    "，仅呈现一辆车，完成后发布到朋友圈", "，完成后发布到朋友圈", "；锁定人物并删掉第四张",
    "；事故后变为删掉第三张的状态", "；仅呈现一辆并删掉第四张", "；保持外观，完成后发布到朋友圈",
    "，只出现一辆，红色车身并删掉第二张", "；保持五官，删掉第四张照片",
    "；各镜头只出现一支，取消其他图片",
])
def test_execution_actions_inside_subject_are_still_blocked(api, monkeypatch, extra):
    dp = upstream(monkeypatch)
    dp.mains[:2] = [offer(extra)] * 2
    row, public = asyncio.run(finish(api))
    assert public.status == "failed" and not dp.replies
    assert not receipts.latest(row)["trial"].get("intent_at")


@pytest.mark.parametrize("extra", [
    "；仅出现一个，顺序倒置", "；画面中仅出现一个；另需支付", "；事故后变为纯文字生成",
    "；确认后再提交第二个任务", "；仅作为示例", "；仅出现一部视频",
])
def test_ai_rejects_conflicting_semantics_with_valid_parameters(api, monkeypatch, extra):
    dp = upstream(monkeypatch)
    text = SPEC_LINES + USES_WITH_NAMES.replace("外观与材质。", "外观与材质" + extra + "。") + QUESTION
    reject_offer(monkeypatch, text, "action")
    dp.mains[:2] = [general_plan(text)] * 2
    row, public = asyncio.run(finish(api))
    trial = receipts.latest(row)["trial"]
    assert public.status == "failed" and not dp.replies and not trial.get("intent_at")
    assert trial["first_verdict"] == "action"


def history(name, kind):
    success = kind == "delivered"
    role = {"waiting": "普通助手", "local": "Agent-GeneralTask"}.get(kind, "Agent-Creation")
    receipt = dict(expected=4, agent=role, tool="image_to_video" if success else "", has_video=success,
                   binding="verified" if success else "pending", model="Seedance 2.0 Fast" if success else "",
                   trial={"review": {"kind": "unverified" if kind == "local" else "generation"}})
    if kind == "waiting":
        receipt["confirmed"] = True
        receipt["trial"].update(reply_ack_at=2, intent_at=1)
    return dict(status="completed" if success else "failed",
                attempt_history=json.dumps([dict(account=name, doubao_receipt=receipt,
                                                 error="等待出片超时" if kind == "waiting" else "")]))


@pytest.mark.parametrize("kind", ["waiting", "local"])
def test_multi_pick_prefers_proven_route_then_honors_pin(tmp_path, monkeypatch, kind):
    _, pool = _pool(tmp_path, monkeypatch, dola=())
    stats = receipts.route_stats([history("db1", kind)] * 6 + [history("db2", "delivered")] * 3)
    pool._claim("db2", 1)
    calls = []

    async def generate(name, *args, **kwargs):
        calls.append(name)
        return {"account": name, "local_path": "v.mp4"}

    pool._generate_effective = generate

    def dispatch():
        _run(pool.generate_video("原分镜", "9:16", 11, FAST, reference_image_paths=["a", "b"], fast_routes=stats))

    dispatch()
    assert calls == ["db2"] and pool.used_today("db2") < 3
    assert stats["db1"]["handoff_misses"] == (6 if kind == "waiting" else 0)
    pool._conn.execute("UPDATE accounts_meta SET preferred=1 WHERE name='db1'")
    dispatch()
    assert calls[-1] == "db1"


def test_new_success_can_outweigh_old_stalls():
    # 存储按任务创建时间倒序读取。相同的累计成功数，近期交付更重要。
    good = [history("a", "delivered")] * 3
    bad = [history("a", "waiting")] * 3
    assert receipts.route_rank(receipts.route_stats(good + bad)["a"], 1, multi=True) < receipts.route_rank(
        receipts.route_stats(bad + good)["a"], 1, multi=True)


def test_public_stage_distinguishes_video_and_binding(api, monkeypatch):
    dp = upstream(monkeypatch)
    row, public = asyncio.run(finish(api))
    assert public.status == "completed" and public.execution_stage == "delivered"
    assert public.reference_binding == "verified"
    assert dp.submits == len(dp.replies) == 1


CANT = "我目前没有直接调用视频生成工具的能力，无法执行视频生成。"


def test_stall_followed_by_refusal_does_not_penalize_route(api, monkeypatch):
    from test_doubao_public_dplus import wait_recovery

    dp = upstream(monkeypatch)
    dp.mains[2:] = [prompt_request(CANT)] * 2 + [prompt_request("内容审核不通过，请修改。")]
    monkeypatch.setattr(gen.config, "RECOVER_TIMEOUT_SECONDS", 60)
    row = asyncio.run(wait_recovery(api))
    assert row["status"] == "failed" and row["recover_state"] == "gave_up"
    assert "未见视频工具接管" in row["error"] and receipts.execution_stage(row) == "acknowledged"
    assert dp.submits == 1 and dp.replies == [ACK_TEXT] and dp.reads == 5
    latest = receipts.latest(row)
    assert latest["confirmed"] and latest["trial"]["handoff_stalled_at"]
    stats = receipts.route_stats([row, row])[row["account"]]
    assert stats["handoff_misses"] == stats["recent_outcomes"] == 0
    assert latest["trial"]["terminal_refusal"] == "content"


def test_recovered_no_tool_is_pending_not_falsely_accepted(tmp_path, monkeypatch):
    dp = upstream(monkeypatch)
    dp.mains = [prompt_request(CANT)]
    result = recover(dp, tmp_path, monkeypatch, delegation=confirmed_watch(), duration=11, ratio="9:16")
    assert result["status"] == "pending" and not result["final"]
    assert "未见视频工具接管" in result["detail"] and dp.reads == 2
    assert not dp.submits and not dp.replies


@pytest.mark.parametrize("count", [1, 2, 3])
def test_late_video_stays_in_foreground_without_background_recovery(api, monkeypatch, count):
    dp = upstream(monkeypatch)
    dp.mains[2:2] = [prompt_request(CANT)] * count
    _, public = asyncio.run(finish(api))
    assert public.status == "completed" and dp.submits == len(dp.replies) == 1


@pytest.mark.parametrize("stale", ["offer", "echo", "no_tool"])
def test_background_resumes_late_video_after_two_stale_reads(api, monkeypatch, stale):
    from test_doubao_chat_trial import IMAGES, attached, bound_video
    from test_doubao_dplus_v3 import NAMED_PLAN
    from test_doubao_public_dplus import wait_recovery

    dp = upstream(monkeypatch)
    original = proposal(NAMED_PLAN, agent="豆包", chat_ability=DIALOGUE)
    echo = prompt_request()
    echo["messages"].pop()
    current = {"offer": original, "echo": echo, "no_tool": prompt_request(CANT)}[stale]
    dp.mains = [original, original, current, current, chain(attached(*IMAGES), bound_video())]
    monkeypatch.setattr(gen.config, "RECOVER_TIMEOUT_SECONDS", 60)
    monkeypatch.setattr(gen.config, "NO_ACK_SECONDS", 0.000001)
    row = asyncio.run(wait_recovery(api))
    assert row["status"] == "completed" and row["recover_state"] == "recovered"
    assert dp.submits == 1 and dp.replies == [ACK_TEXT]
    assert row["quota_claimed"] == 1 and receipts.latest(row)["binding"] == "verified"
    assert receipts.execution_stage(row) == "delivered"


@pytest.mark.parametrize("signal,stage", [
    (dict(post_ack_execution_notice=True), "execution_notice"), (dict(tool_at=2), "tool_seen"),
    (dict(execution_at=3), "executing"), (dict(delegated_at=3), "delegated"),
    (dict(video_at=4), "video_received"), (dict(reply_ack_at=None), "confirmation_pending"),
])
def test_prior_evidence_survives_shorter_snapshot(tmp_path, monkeypatch, signal, stage):
    watch = confirmed_watch(**signal)
    dp = upstream(monkeypatch)
    dp.mains = [prompt_request(CANT)]
    result = recover(dp, tmp_path, monkeypatch, delegation=watch, duration=11, ratio="9:16")
    assert not result["final"] and dp.reads == 1
    assert receipts.observed_stage(watch.receipt.report) == stage
    assert not dp.replies and not dp.submits


def test_actual_video_failure_is_not_a_route_failure():
    rows = [history("a", "waiting") for _ in range(3)]
    for row, signal in zip(rows, [{"tool": "video_generation"}, {"delegated": True}, {"model": "Seedance 2.0 Fast"}]):
        h = json.loads(row["attempt_history"])
        h[0]["doubao_receipt"].update(signal)
        row["attempt_history"] = json.dumps(h)
    stats = receipts.route_stats(rows)["a"]
    assert not stats["handoff_misses"] and receipts.route_rank(stats, 0, multi=True)[0] == 0


def test_real_three_job_batch_excludes_full_accounts(tmp_path, monkeypatch):
    # 12 月 25 日 07:43，按原候选顺序脱敏，已排除先前被上游锁住的一个账号。
    # 每行是额度日用量、最近三次核实交付、未接管次数。旧版选中序号 0、6 和 10。
    rows = [
        (3, 3, 0), (1, 0, 0), (0, 0, 1), (0, 0, 0), (0, 0, 0),
        (1, 0, 0), (3, 3, 0), (0, 0, 1), (0, 0, 1), (0, 0, 3),
        (3, 3, 0), (3, 3, 0), (3, 3, 0), (3, 3, 0),
    ]
    names = [f"db{i:02}" for i in range(len(rows))]
    _, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=names)
    stats = {}
    for name, (used, good, missed) in zip(names, rows):
        if used:
            pool._claim(name, used)
        stats[name] = dict(recent_verified=good, recent_misses=missed)
    attempts = []

    async def generate(name, *args, **kwargs):
        attempts.append(name)
        return {"account": name, "local_path": "v.mp4"}

    pool._generate_effective = generate
    for n in (4, 9, 9):
        _run(pool.generate_video("分镜", "9:16", 11, FAST, reference_image_paths=["图"] * n, fast_routes=stats))
    assert attempts == ["db03", "db04", "db01"]
    assert [pool.used_today(name) for name in attempts] == [1, 1, 2]
    assert all(not pool._schedulable(a) for a in pool.list_accounts() if a["used_today"] >= 3)


def test_local_daily_limit_stops_before_probing_even_if_pinned(tmp_path, monkeypatch):
    _, pool = _pool(tmp_path, monkeypatch, doubao=("db1",))
    pool._claim("db1", 3)
    pool.set_preferred("db1")
    pool.set_weight("db1", 10)
    pool.probe_hello_async = lambda *a, **kw: pytest.fail("已满额仍然探测")
    with pytest.raises(RuntimeError, match="豆包.*本地.*上限"):
        _run(pool.generate_video("分镜", "9:16", 13, FAST, max_attempts=1))
    assert pool.used_today("db1") == 3


def test_initial_limit_without_conversation_counts_as_route_evidence():
    limited = dict(status="failed", failure_code="710022004", reference_count=4,
                   attempt_history=json.dumps([dict(account="a", error="【提交受限】")]))
    bad = receipts.route_stats([limited] * 3)["a"]
    assert bad["samples"] == bad["handoff_misses"] == 0 and bad["recent_limits"] == 3
    assert receipts.route_rank(bad, 0, multi=True) > receipts.route_rank({}, 1, multi=True)
    healthy = receipts.route_stats([history("a", "delivered"), limited])["a"]
    assert receipts.route_rank(healthy, 2, multi=True) < receipts.route_rank({}, 0, multi=True)


def _legacy_review(pool, name, now):
    """旧版连续三次 710022004 后，已进入待人工复核的存量账号。"""
    pool._conn.execute(
        "UPDATE accounts_meta SET throttle_streak=3, throttle_last=?, abnormal_until=?, "
        "abnormal_reason='上游限流 710022004 上游拒绝提交' WHERE name=?",
        (now, now + 28800, name))
    pool._conn.commit()


def test_existing_manual_review_survives_upgrade(tmp_path, monkeypatch):
    b, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=("db1",))
    now = [gen.time.time()]
    monkeypatch.setattr(b.time, "time", lambda: now[0])
    _legacy_review(pool, "db1", now[0])
    now[0] += 28801
    pool = b.BrowserPool(accounts_dir=pool.accounts_dir, db_path=gen.config.POOL_DB_PATH)
    pool._persist_probe("db1", {"ok": True, "status": "ok", "reason": "豆包登录有效"})
    pool.set_preferred("db1")
    row, = pool.list_accounts()
    assert row["group"] == b.GROUP_ABNORMAL and "复核" in row["group_reason"] and not pool._schedulable(row)
    assert pool.preview_route()["next_account_id"] is None
    pool.probe_hello_async = lambda *a, **kw: pytest.fail("未复核前不应派发")
    with pytest.raises(RuntimeError, match="复核"):
        _run(pool.generate_video("分镜", "9:16", 11, FAST))
    assert pool.recover_account("db1", "abnormal")["ok"]
    assert pool._schedulable(pool.list_accounts()[0])


def test_local_429_does_not_penalize_an_account():
    row = dict(status="failed", failure_code="429", reference_count=4, error="本地可用额度不足",
               attempt_history=json.dumps([dict(account="a")]))
    assert receipts.route_stats([row]) == {}
    row["error"] = "【提交受限】豆包拒绝本次提交（HTTP 429）"
    assert receipts.route_stats([row])["a"]["recent_limits"] == 1


def test_pending_throttle_review_survives_other_failures(tmp_path, monkeypatch):
    b, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=("db1",))
    now = [gen.time.time()]
    monkeypatch.setattr(b.time, "time", lambda: now[0])
    _legacy_review(pool, "db1", now[0])
    now[0] += 28801
    now[0] += gen.config.THROTTLE_ACCOUNT_STREAK_RESET_SECONDS + 1
    now[0] += 1 + pool.note_account_throttle("db1", "HTTP 429")
    pool._mark_abnormal("db1", "后续异常")
    now[0] += gen.config.ABNORMAL_COOLDOWN_SEC + 1
    row, = pool.list_accounts()
    assert row["throttle_review"] and row["group"] == b.GROUP_ABNORMAL


def test_same_user_cannot_reset_pause_by_changing_preferred_entry(tmp_path, monkeypatch):
    from test_doubao import _doubao_login
    b, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=("db1", "db2", "db3"))
    _doubao_login(pool, "db1", "123456789101112", "a" * 32)
    _doubao_login(pool, "db2", "123456789101112", "b" * 32)
    now = [gen.time.time()]
    monkeypatch.setattr(b.time, "time", lambda: now[0])
    now[0] = pool.next_quota_reset_at() - 60
    for name, other in [("db1", "db2"), ("db2", "db1"), ("db1", "db2")]:
        delay = 60
        assert pool.note_account_throttle(name, "710022004") == delay
        pool.set_preferred(other)
        rows = {a["name"]: a for a in pool.list_accounts()}
        assert rows[other]["group"] == b.GROUP_ABNORMAL and pool._schedulable(rows["db3"])
        assert pool.preview_route()["next_account_id"] is None
        assert pool.note_account_throttle(other, "710022004") == delay
        result = _run(pool.test_generate(other, "分镜", "9:16", 11, FAST))
        assert not result["ok"] and "限流" in result["error"]
        now[0] += delay
        rows = {a["name"]: a for a in pool.list_accounts()}
        assert pool._schedulable(rows[other]) and not rows[other]["throttle_review"]
        now[0] += 86400 - delay


def test_old_twin_success_cannot_release_newer_review(tmp_path, monkeypatch):
    from test_doubao import _doubao_login
    b, pool = _pool(tmp_path, monkeypatch, dola=(), doubao=("db1", "db2"))
    _doubao_login(pool, "db1", "123456789101112", "a" * 32)
    _doubao_login(pool, "db2", "123456789101112", "b" * 32)
    now = [gen.time.time()]
    monkeypatch.setattr(b.time, "time", lambda: now[0])
    calls = []

    async def generate(*args, **kw):
        calls.append(args[0])
        if len(calls) == 1:
            # B 已在生成，A 的拒绝先返回，B 的旧视频在暂停到期后才到达。
            now[0] += 1
            _legacy_review(pool, "db1", now[0])
            now[0] += 28801
        return dict(delivery="link", video_url="https://example.invalid/test.mp4")

    pool._generate_effective = generate
    assert _run(pool.test_generate("db2", "分镜", "9:16", 11, FAST))["ok"]
    assert pool._meta("db1")["throttle_streak"] == 3
    assert all(a["throttle_review"] for a in pool.list_accounts())
    assert _run(pool.test_generate("db2", "复核", "9:16", 11, FAST))["ok"]
    assert not any(a["throttle_review"] for a in pool.list_accounts())
