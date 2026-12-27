"""Fast 多图管理员对照。用真实消息构造器、临时任务库和离线会话桩。"""
import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException

from dola_pool.dialogue import doubao_plan as plan, doubao_video
from dola_pool.dialogue.generation_errors import UpstreamReplyError
from dola_pool.generation import doubao_gen as g, doubao_receipts, doubao_threads
from dola_pool.tasks.store import TaskStore
from test_doubao import _pool
from test_doubao_general_confirmation import Flow, OFFER, bound_video, offline, reject_offer, run
from test_doubao_receipts import attached
from test_doubao_threads import FAST, bot, chain, parent

IMAGES = [f"ref{i}" for i in range(4)]
DIALOGUE = {"ability_type": 3, "ability_param": ""}


def proposal(text=OFFER.replace("9:16", "9:16，720p"), agent="Agent-GeneralTask", images=IMAGES, **ext):
    original = attached(*images)
    if "chat_ability" in ext:
        original["ext"] = {"chat_ability": ext["chat_ability"]}
    return chain(original, bot(13, text, agent=agent, **ext))


class Trial(Flow):
    ack = True

    def submit_chat_completion(self, *args, **kw):
        if not kw.get("conversation_id"):
            images = [dict(img, name="test.png", width=64, height=64) for img in kw["images"]]
            self.first, _, _ = self._real.build_payload(images, kw["prompt"], {"fp": "test"},
                kw["duration"], kw["model"], kw["ratio"], video_ability=kw["video_ability"])
            if kw.get("payload_hook"):
                kw["payload_hook"](self.first)
            return super().submit_chat_completion(*args, **kw)
        super().submit_chat_completion(*args, **kw)
        events = [{"event": "SSE_ACK", "data": {"ack_client_meta": {"conversation_id": "conv1"}}}]
        return self._real.submit_result_from_events(events if self.ack else [], conversation_id="conv1")


def execute(dp, tmp_path, monkeypatch, strategy="plan", on_poll=None):
    dp.reports = []

    def poll(now, doubao_receipt=None, **kwargs):
        if doubao_receipt:
            dp.reports.append(json.loads(json.dumps(doubao_receipt)))
    return run(dp, tmp_path, monkeypatch, doubao_strategy=strategy,
               on_conversation_id=lambda *_: None, on_poll=on_poll or poll)


@pytest.mark.parametrize("strategy", list(plan.GROUPS))
@pytest.mark.parametrize("agent", ["Agent-GeneralTask", "Agent-Creation", "豆包"])
def test_payload_and_receipt_experiment(tmp_path, monkeypatch, strategy, agent):
    dialogue = strategy in plan.DIALOGUE
    offer = proposal(agent=agent, chat_ability=DIALOGUE if dialogue else {})
    dp = Trial([offer, offer, offer, chain(parent())], [chain(bound_video())])
    result = execute(dp, tmp_path, monkeypatch, strategy)
    messages = dp.first["messages"]
    blocks = [block for m in messages for block in m["content_block"]]
    assert [b["block_type"] for b in blocks] == [10052, 10000]
    assert [x["image"]["uri"] for x in blocks[0]["content"]["attachment_block"]["attachments"]] == IMAGES
    assert len(messages) == (2 if strategy in ("baseline", "plan") else 1)
    assert dp.first["option"]["collect_id"] == dp.first["ext"]["collection_id"]
    assert bool(dp.first["option"]["collect_id"]) == (len(messages) == 2)
    text = blocks[1]["content"]["text_block"]["text"]
    assert "原分镜" in text and ("等我确认" in text) == (strategy != "baseline")
    assert dp.first["chat_ability"]["ability_type"] == (3 if dialogue else 17)
    if not dialogue:
        param = json.loads(dp.first["chat_ability"]["ability_param"])
        assert (param["duration"], param["ratio"], param["model"]) == (11, "9:16", "seedance_v2.0")
        if strategy != "baseline":
            assert param["input_box_content"]["user_input_content"] == text
    assert dp.submits == 1 and len(dp.replies) == 1 and dp.reply_images == [[]]
    assert dp.reply_payloads[0].get("chat_ability") == (DIALOGUE if dialogue else None)
    assert dp.replies == (["确认生成视频，使用 Seedance 2.0 Fast 模型，比例：9:16，时长：11 秒，720p。"]
                          if strategy == "dialogue_specs" else ["确认生成"])
    first_intent = next(r for r in dp.reports if r["trial"].get("intent_at"))
    assert not first_intent["confirmed"] and "reply_ack_at" not in first_intent["trial"]
    receipt = result["doubao_receipt"]
    assert receipt["confirmed"] and receipt["binding"] == "verified" and not result["validation_error"]
    info = receipt["trial"]
    assert info["first_role"] == agent and info["offer_index"] == 13 and info["echo_count"] == 4
    assert info["conversation_at"] <= info["intent_at"] <= info["reply_ack_at"] <= info["video_at"]
    assert info["first_tool_status"] == 4 and info["delegated_at"]
    assert all(secret not in json.dumps(info, ensure_ascii=False) for secret in ["ref0", "原分镜", "conv1", OFFER])


@pytest.mark.parametrize("strategy", list(plan.GROUPS))
def test_price_language_does_not_block_plan_confirmation(tmp_path, monkeypatch, strategy):
    monkeypatch.setattr(g.config, "DOUBAO_ALLOW_PAID", False)
    notice = "购买清单、转账记录、收费标识、价格与扣费明细，余额50元。需额外付费。"
    offer = proposal(notice + OFFER.replace("9:16", "9:16，720p"),
                     chat_ability=DIALOGUE if strategy in plan.DIALOGUE else {})
    dp = Trial([offer, offer, chain(parent())], [chain(bound_video())])
    result = execute(dp, tmp_path, monkeypatch, strategy)
    assert dp.submits == len(dp.replies) == 1
    assert not result["doubao_paid"] and not result["validation_error"]


@pytest.mark.parametrize("change", [
    {"text": OFFER.replace("11 秒", "10 秒")}, {"text": OFFER.replace("9:16", "16:9")},
    {"text": OFFER.replace("4 张", "3 张")}, {"text": OFFER.replace("fast", "mini")},
    {"text": OFFER+"是否使用付费额度？"}, {"text": OFFER+"请授权使用肖像"},
    {"text": "请先购买套餐。" + OFFER}, {"blocks": [{"payment_block": {"cost": 5}}]},
    {"text": OFFER+"已提交生成"}, {"text": OFFER+"不使用原图"}, {"text": OFFER+"目前额度不足"},
    {"text": OFFER+"需要联网搜图"}, {"text": "请确认生成"}, {"images": IMAGES[:-1]},
    {"images": []}, {"agent": "other"}, {"chat_ability": DIALOGUE},
    {"chat_ability": {"ability_type": 17, "ability_param": "broken"}},
    {"ai_creation_res_code": "710022004"}, {"blocks": [{"button_block": {"scene": "pay"}}]},
])
def test_block_unsafe_confirmation(tmp_path, monkeypatch, change):
    dp = Trial([proposal(**change)], [])
    with pytest.raises((UpstreamReplyError, g.DoubaoQuotaError)):
        execute(dp, tmp_path, monkeypatch)
    assert not dp.replies and dp.submits == 1


def test_no_ack_never_becomes_confirmation(tmp_path, monkeypatch):
    dp = Trial([proposal()], [])
    dp.ack = False
    with pytest.raises(TimeoutError, match="未取得有效回执"):
        execute(dp, tmp_path, monkeypatch, "dialogue_specs")
    assert len(dp.replies) == dp.submits == 1
    report = dp.reports[-1]
    assert report["trial"]["intent_at"] and not report["confirmed"]
    delegation = doubao_threads.Delegation()
    delegation.receipt.restore(report)
    again = g._report_receipt(delegation, {}, [])
    assert again["trial"]["intent_at"] and not again["confirmed"] and not delegation.receipt.has_video


def test_intent_write_fails_closed(tmp_path, monkeypatch):
    dp = Trial([proposal()], [])
    def fail(now, doubao_receipt=None, **kw):
        if (doubao_receipt or {}).get("trial", {}).get("intent_at"):
            raise RuntimeError("write denied")
    with pytest.raises(RuntimeError, match="write denied"):
        execute(dp, tmp_path, monkeypatch, on_poll=fail)
    assert not dp.replies


def test_stale_or_accepted_never_replies(tmp_path, monkeypatch):
    stale = Trial([proposal(), proposal(OFFER+"新问题")], [])
    with pytest.raises(TimeoutError, match="取消旧确认"):
        execute(stale, tmp_path, monkeypatch)
    assert not stale.replies
    dp = Trial([chain(parent())], [chain(bound_video())])
    assert execute(dp, tmp_path, monkeypatch)["local_path"] and not dp.replies


def test_list_boundaries_and_negation():
    for separator in ("\n- ", " - "):
        value = "不改成纯文字生成"+separator+"严格锁定角色造型"
        assert not g.reference_failure(value)
        doubao_receipts.guard_offer(value, 4)
        for unsafe in ("不得"+value, value+"，实际改成纯文字生成"):
            assert g.reference_failure(unsafe)
            with pytest.raises(UpstreamReplyError):
                doubao_receipts.guard_offer(unsafe, 4)
    assert not doubao_video.fast_ability_matches(DIALOGUE, 11, "9:16")
    assert not plan.ability_matches({**DIALOGUE, "ability_param": "broken"}, "dialogue", 11, "9:16")


def sample_images():
    import base64
    import io
    from PIL import Image
    out = []
    for color in ("red", "blue", "green", "purple"):
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), color).save(buf, "PNG")
        out.append("data:image/png;base64," + base64.b64encode(buf.getvalue()).decode())
    return out


@pytest.fixture
def admin(tmp_path, monkeypatch):
    import server
    import config
    _, pool = _pool(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "pool", pool)
    monkeypatch.setattr(server, "store", TaskStore(str(tmp_path/"tasks.db")))
    monkeypatch.setattr(server, "TEST_JOBS", {})
    monkeypatch.setattr(server, "_admin_auth", lambda *_: None)
    monkeypatch.setattr(config, "REFERENCE_FILE_DIR", str(tmp_path/"refs"))
    monkeypatch.setattr(config, "THUMB_DIR", str(tmp_path/"thumbs"))
    monkeypatch.setattr(config, "DOWNLOAD_DIR", str(tmp_path/"videos"))
    monkeypatch.setattr(pool, "test_generate_warnings", lambda *a, **kw: [])
    return server


def request(admin, **kwargs):
    return admin.TestGenRequest(**{**dict(prompt="湖面", ratio="9:16", duration=11, model=FAST,
        execution_mode="chat", reference_images=sample_images(), trial_id="a"*32, doubao_strategy="dialogue_specs"),
        **kwargs})


def test_admin_round_trip_one_request_one_job_and_one_confirmation(admin, tmp_path, monkeypatch):
    from scripts.doubao_trial_report import summarize
    offer = proposal(chat_ability=DIALOGUE)
    dp = Trial([offer, offer, chain(parent())], [chain(bound_video())])
    monkeypatch.setattr(g, "_site", lambda: dp)
    monkeypatch.setattr(g, "_media_duration", lambda _: 11)
    dp.upload_image = lambda *a: {"uri": "ref"+a[-1].stem.split("_")[-1]}

    async def playable(result):
        return result

    async def complete(*args):
        return dict(video_url="/videos/test.mp4", video_duration=11, video_width=720, video_height=1280)

    monkeypatch.setattr(admin.pool, "_web_playable", playable)
    monkeypatch.setattr(admin, "_completion_fields", complete)

    async def go():
        body = request(admin)
        responses = await asyncio.gather(*(admin.admin_test_generate("db1", body, None)
                                          for _ in range(2)), return_exceptions=True)
        assert sum(isinstance(r, HTTPException) and r.status_code == 409 for r in responses) == 1
        task_id = next(r["task_id"] for r in responses if isinstance(r, dict))
        for _ in range(500):
            if admin.TEST_JOBS[task_id]["status"] != "running":
                break
            await asyncio.sleep(.01)
        row = admin.store.get(task_id)
        assert row["status"] == "completed", (row.get("error"), admin.TEST_JOBS[task_id])
        admin.TEST_JOBS.clear()
        with pytest.raises(HTTPException) as exc:
            await admin.admin_test_generate("db1", body, None)
        assert exc.value.status_code == 409
        return row

    row = asyncio.run(go())
    assert len(dp.replies) == dp.submits == 1 and "11 秒" in dp.replies[0]
    assert row["reference_count"] == 4 and not list((tmp_path/"refs").iterdir())
    attempt, = json.loads(row["attempt_history"])
    assert attempt["input_group"] and attempt["doubao_strategy"] == "dialogue_specs"
    assert attempt["doubao_receipt"]["trial"]["reply_ack_at"]
    assert not admin.store.fast_route_stats()
    assert attempt["strategy_version"] == attempt["doubao_receipt"]["trial"]["version"] == 3
    assert summarize(tmp_path/"tasks.db")["groups"]["v3/D+"]["first_pass"] == 1


def test_admin_refuses_invalid_and_blocked_without_force(admin, monkeypatch):
    async def go():
        for change in ({"model": "doubao-seedance-2.0-mini"}, {"execution_mode": "auto"},
                       {"ratio": "auto"}, {"duration": 16}, {"trial_id": None}, {"reference_images": []},
                       {"reference_images": sample_images()[:1]*2}):
            with pytest.raises(HTTPException) as exc:
                await admin.admin_test_generate("db1", request(admin, **change), None)
            assert exc.value.status_code == 422
        monkeypatch.setattr(admin.pool, "test_generate_warnings", lambda *a, **kw: ["限流"])
        with pytest.raises(HTTPException) as exc:
            await admin.admin_test_generate("db1", request(admin, force=True), None)
        assert exc.value.status_code == 409 and "TEST_GEN_WARN" not in exc.value.detail
        assert not admin.TEST_JOBS
    asyncio.run(go())


def test_restart_and_watchdog_never_redispatch(admin, monkeypatch):
    resumed = []
    async def resume(row):
        resumed.append(row["conversation_id"])
    monkeypatch.setattr(admin, "_resume_pure_conversation", resume)
    for suffix, conv in (("1", None), ("2", "original"), ("3", None)):
        key = plan.PREFIX+suffix
        admin.store.create(key, FAST, "p", "9:16", 11, account="db1", execution_mode="chat")
        if suffix != "3":
            admin.store.update(key, status="processing", conversation_id=conv)
    admin.store.recover_runtime_jobs()
    assert admin.store.get(plan.PREFIX+"1")["status"] == "failed"
    for i in range(1, 4):
        asyncio.run(admin._run_task(plan.PREFIX+str(i), FAST, "p", "9:16", 11, [], {}))
    assert resumed == ["original"]
    row = admin.store.get(plan.PREFIX+"3")
    assert row["status"] == "failed" and "对照" in admin._retry_block(row)


def test_report_pairs_by_input_order_first_only_and_separates_recovery(tmp_path):
    from scripts.doubao_trial_report import summarize
    db = TaskStore(str(tmp_path/"tasks.db"))
    paths = [tmp_path/name for name in ("a", "b")]
    for path in paths:
        path.write_bytes(path.name.encode())
    key = plan.input_group("p", 11, "9:16", paths)
    assert key != plan.input_group("p", 11, "9:16", paths[::-1])
    with pytest.raises(ValueError):
        plan.input_group("p", 11, "9:16", [paths[0]]*2)
    for i, (strategy, outcome, recovered) in enumerate([
            ("baseline", "failed", True), ("baseline", "completed", False), ("plan", "completed", False)]):
        task = plan.PREFIX+str(i)
        db.create(task, FAST, "p", "9:16", 11, account="db1", execution_mode="chat")
        attempt = dict(doubao_strategy=strategy, strategy_version=1, input_group=key, outcome=outcome)
        db.update(task, status="completed", validation_status="passed", created_at=100+i, finished_at=120+i,
                  recovered_at=120 if recovered else None, attempt_history=json.dumps([attempt]))
    report = summarize(tmp_path/"tasks.db")
    assert report["first_pass_pairs"]["v1/A vs B"] == {"right_only": 1}
    a = report["groups"]["v1/A"]
    assert (a["first_pass"], a["recovered"], a["delivered"], a["unique_inputs"]) == (1, 1, 2, 1)


@pytest.mark.parametrize("values", [IMAGES[::-1], IMAGES+IMAGES[:1]])
def test_reordered_or_repeated_user_echo_cannot_authorize(tmp_path, monkeypatch, values):
    dp = Trial([proposal(images=values)], [])
    with pytest.raises(UpstreamReplyError):
        execute(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and not dp.replies


@pytest.mark.parametrize("values,order", [(IMAGES[::-1], "reordered"), (IMAGES+IMAGES[:1], "duplicate")])
def test_list_order_is_not_inferred_from_verified_set(tmp_path, monkeypatch, values, order):
    video = bound_video()
    item = video["content_block"][0]["content"]["rich_media_layout_block"]["media"][0]["creation"]
    item["gen_detail"]["ref_images"] = [{"uri": v} for v in values]
    dp = Trial([chain(parent())], [chain(video)])
    receipt = execute(dp, tmp_path, monkeypatch)["doubao_receipt"]
    assert receipt["binding"] == "verified" and receipt["trial"]["listed_order"] == order


def test_previous_refusal_or_submit_blocks_even_valid_latest_offer(tmp_path, monkeypatch):
    for text in ("已按要求提交生成", "是否继续使用付费额度？", "违反相关规定，无法生成视频"):
        offer = proposal()
        offer["messages"].insert(1, bot(6, text, agent="豆包"))
        dp = Trial([offer], [])
        with pytest.raises(TimeoutError if text.startswith("已按") else UpstreamReplyError):
            execute(dp, tmp_path, monkeypatch)
        assert dp.submits == 1 and not dp.replies


@pytest.mark.parametrize("text,code", [
    ("是否继续使用付费额度？", ""), ("违反相关规定，无法生成视频", ""),
    ("已按要求提交生成", ""), ("", "710022004"),
    ("本次会联网搜图", ""), ("时长 5 秒，画幅 16:9", ""),
])
def test_disappearing_history_still_blocks_confirmation(tmp_path, monkeypatch, text, code):
    first = proposal()
    first["messages"].insert(1, bot(6, text, agent="豆包", ai_creation_res_code=code))
    dp = Trial([first, proposal(), chain(bound_video())], [])
    with pytest.raises(TimeoutError if text.startswith("已按") else UpstreamReplyError) as caught:
        execute(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and not dp.replies and not dp.downloaded
    assert dp.reports[-1]["trial"]["confirmation_block"]
    if code:
        assert caught.value.reply_throttled and caught.value.failure_code == code


def test_ui_explicit_trial_order_and_double_click():
    page = (Path(__file__).parents[1]/"web/index.html").read_text()
    funcs = page[page.index("const TEST_GEN_DURATIONS="):page.index("async function pollTestGen(taskId,name)")]
    js = r"""
const assert=require("node:assert"), crypto=require("node:crypto").webcrypto;
const allAccounts=[{name:"demo",site:"doubao"}], calls=[];
const fields={model:{value:"doubao-seedance-2.0-fast"},mode:{value:"chat"},duration:{value:"14"},
  strategy:{value:"inline"},trial:{hidden:true},materials:{},prompt:{value:"p"},ratio:{value:"9:16"},
  btn:{},images:{files:["first","second"]},status:{style:{}},order:{}};
const q=key=>fields[key.slice(4)];
class FileReader { readAsDataURL(f){this.result=f;setTimeout(()=>this.onload(),f==="first"?5:0)} }
const api=async(_,opt)=>{calls.push(opt.body);return {task_id:"test_plan_stub"}};
const pollTestGen=()=>{};
""" + funcs + r"""
(async()=>{
  syncTestGenTrial();
  assert(!fields.trial.hidden&&!fields.materials.hidden);
  assert(testGenDurationOptions(fields.model.value,14,"chat").includes('value="14" selected'));
  await Promise.all([submitTestGen("demo"),submitTestGen("demo")]);
  assert.equal(calls.length,1);
  assert.deepEqual(calls[0].reference_images,["first","second"]);
  assert.equal(calls[0].doubao_strategy,"inline");
  assert.equal(calls[0].trial_id.length,32);
  fields.mode.value="work";syncTestGenTrial();
  assert(fields.trial.hidden&&fields.strategy.value==="default"&&fields.images.value==="");
})().catch(e=>{console.error(e);process.exit(1)});
"""
    subprocess.run(["node"], input=js, text=True, check=True, timeout=15)


def test_uncertain_reply_recovers_late_video_without_positive_confirmation(tmp_path, monkeypatch):
    from test_doubao_threads import recover
    dp = Trial([proposal()], [])
    dp.ack = False
    with pytest.raises(TimeoutError):
        execute(dp, tmp_path, monkeypatch)
    watch = doubao_threads.Delegation()
    watch.receipt.restore(dp.reports[-1])
    opts = dict(reference_count=4, duration=11, ratio="9:16", delegation=watch)
    pending = recover(dp, tmp_path, monkeypatch, **opts)
    assert not pending["final"] and not watch.confirmed
    dp.mains = [chain(attached(*IMAGES), bound_video())]
    recovered = recover(dp, tmp_path, monkeypatch, **opts)
    assert recovered["local_path"] and recovered["doubao_receipt"]["binding"] == "verified"
    assert not watch.confirmed and len(dp.replies) == dp.submits == 1


def test_direct_creation_with_multiple_results_ambiguous(tmp_path, monkeypatch):
    a = bound_video(vid="v1")
    b = bound_video(vid="v2", index=19)
    for item in (a, b):
        item["ext"]["agent_name"] = "Agent-Creation"
    dp = Trial([chain(attached(*IMAGES), a, b)], [])
    with pytest.raises(UpstreamReplyError, match="多个视频"):
        execute(dp, tmp_path, monkeypatch)
    assert not dp.downloaded and dp.submits == 1 and not dp.replies


# 来自 D+ 首次实测的参数与原图说明（节选）。记录在声音字段截断，末句为模拟。
CREATOR_PREFIX = """我将按两张原创插画制作《晨湖飞行》，请先确认以下生成参数：
**视频生成参数确认**
- **模型：** Seedance 2.0 Fast
- **时长：** 5 秒
- **比例：** 9:16 竖屏
- **输出：** 720p
- **素材：** 图1锁定橙红色热气球、米白色横条与藤编吊篮；图2锁定清晨雪峰、松林、湖泊和右侧朝阳
- **声音：** """
CREATOR_OFFER = CREATOR_PREFIX + "静音。确认后我会按以上参数开始生成视频。"


def creator_checklist(text=CREATOR_OFFER, **changes):
    return proposal(text, **{"agent": "Agent-Creation", "images": IMAGES[:2],
                             "chat_ability": DIALOGUE, "ai_creation_res_code": "710082041", **changes})


def run_creator_trial(dp, tmp_path, monkeypatch):
    dp.reports = []

    def observe(now, doubao_receipt=None, **_):
        if doubao_receipt:
            dp.reports.append(json.loads(json.dumps(doubao_receipt)))

    return run(dp, tmp_path, monkeypatch, duration=5, count=2, doubao_strategy="dialogue_specs",
               on_conversation_id=lambda *_: None, on_poll=observe)


@pytest.mark.parametrize("notice", ["", "需要消耗1次机会。", "需支付2元。", "视频生成需要消耗积分。"])
def test_dplus_creator_checklist_confirms_exactly_once(tmp_path, monkeypatch, notice):
    offer = creator_checklist(notice + CREATOR_OFFER)
    video = bound_video()
    item = video["content_block"][0]["content"]["rich_media_layout_block"]["media"][0]["creation"]
    item["gen_detail"]["ref_images"] = [{"uri": name} for name in IMAGES[:2]]
    dp = Trial([offer, offer, offer, chain(parent())], [chain(video)])
    result = run_creator_trial(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and dp.replies == ["确认生成视频，使用 Seedance 2.0 Fast 模型，比例：9:16，时长：5 秒，720p。"]
    assert dp.reply_images == [[]] and dp.reply_payloads[0]["chat_ability"] == DIALOGUE
    receipt = result["doubao_receipt"]
    assert receipt["confirmed"] and receipt["binding"] == "verified"
    assert receipt["trial"]["intent_at"] <= receipt["trial"]["reply_ack_at"]
    assert receipt["trial"]["version"] == 3


def test_dplus_creator_partial_requires_finished_safe_message(tmp_path, monkeypatch):
    first = creator_checklist(CREATOR_PREFIX, is_finish="0")
    ready = creator_checklist(CREATOR_PREFIX + "静音。是否按以上参数开始生成视频？")
    dp = Trial([first, ready, ready], [])
    dp.ack = False
    with pytest.raises(TimeoutError, match="未取得有效回执"):
        run_creator_trial(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and len(dp.replies) == 1 and not dp.reports[-1]["confirmed"]
    assert dp.reports[-1]["trial"]["intent_at"]
    changed = creator_checklist("确认即同意相关条款。", is_finish="0")
    dp = Trial([changed, ready, ready], [])
    with pytest.raises(UpstreamReplyError):
        run_creator_trial(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and not dp.replies


@pytest.mark.parametrize("changes", [
    {"text": CREATOR_PREFIX}, {"agent": "豆包"}, {"agent": "Agent-GeneralTask"},
    {"ai_creation_res_code": "710082042"}, {"ai_creation_res_code": "710022004"},
    {"text": CREATOR_OFFER.replace("5 秒", "6 秒")}, {"text": CREATOR_OFFER.replace("720p", "1080p")},
    {"text": CREATOR_OFFER.replace("9:16", "16:9")}, {"text": CREATOR_OFFER.replace("Fast", "Mini")},
    {"text": CREATOR_OFFER.replace("图2锁定", "图1锁定")}, {"images": IMAGES[:2][::-1]},
    {"blocks": [{"button_block": {"scene": "creation_portrait_video_auth_confirm"}}]},
    {"blocks": [{"button_block": {"scene": "pay"}}]}, {"blocks": [{"consent_block": {"required": True}}]},
    {"text": "请确认素材均已获充分授权。" + CREATOR_OFFER},
    {"text": "确认即同意《使用规范》。" + CREATOR_OFFER},
    {"text": "请承诺素材合法合规。" + CREATOR_OFFER},
    {"text": "请确认你拥有素材使用权。" + CREATOR_OFFER},
    {"text": "确认后开通会员。" + CREATOR_OFFER},
    {"text": "目前无法生成视频。" + CREATOR_OFFER}, {"text": "先不要生成。" + CREATOR_OFFER},
    {"text": "请重新上传图1。" + CREATOR_OFFER},
])
def test_dplus_preflight_is_not_permission(tmp_path, monkeypatch, changes):
    offer = creator_checklist(**changes)
    reject_offer(monkeypatch, CREATOR_PREFIX, "intent")
    dp = Trial([offer, offer, chain(parent())], [chain(bound_video())])
    with pytest.raises((UpstreamReplyError, g.DoubaoQuotaError, TimeoutError)):
        run_creator_trial(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and not dp.replies and not dp.downloaded
    assert not any(r["trial"].get("intent_at") for r in dp.reports)


def test_dplus_preflight_scoped_and_rechecked(tmp_path, monkeypatch):
    plain = creator_checklist()
    m = g._messages(plain)[-1]
    assert not doubao_video.matches_video_offer(m, duration=5, ratio="9:16", attachments=2)
    assert not any(plan.matches_offer(m, group, 5, "9:16", 2) for group in plan.GROUPS if group != "dialogue_specs")
    auth = creator_checklist(blocks=[{"button_block": {"scene": "creation_portrait_video_auth_confirm"}}])
    for start, end in [(plain, auth), (plain, creator_checklist(images=IMAGES[:2][::-1]))]:
        dp = Trial([start, end], [])
        with pytest.raises((TimeoutError, UpstreamReplyError)):
            run_creator_trial(dp, tmp_path, monkeypatch)
        assert dp.submits == 1 and not dp.replies
    for previous in ("请同意素材合规承诺", "需支付2元", "本次已提交生成"):
        first = creator_checklist()
        first["messages"].insert(1, bot(6, previous, agent="Agent-Creation", ai_creation_res_code="710082041"))
        dp = Trial([first, plain, chain(parent())], [chain(bound_video())])
        with pytest.raises((TimeoutError, UpstreamReplyError)):
            run_creator_trial(dp, tmp_path, monkeypatch)
        assert not dp.replies


@pytest.mark.parametrize("text,expected", [
    ("请确认素材合规承诺，回复确认即同意条款。", "permission_or_payment"),
    ("本次自动续费。", "permission_or_payment"),
    ("本次将消耗付费额度。是否继续生成？", "permission_or_payment"),
    ("视频任务已启动。", "execution_signal"),
    ("已进入视频生成队列。", "execution_signal"),
    ("本次视频申请已被受理。", "execution_signal"),
])
@pytest.mark.parametrize("history_code", [None, "", "0", "710082041"])
def test_dplus_preserves_preflight_warning_even_if_missing_on_reread(
        text, expected, history_code, tmp_path, monkeypatch):
    if history_code is None:
        current = initial = creator_checklist(text + CREATOR_OFFER)
    else:
        current = creator_checklist()
        initial = creator_checklist()
        initial["messages"].insert(1, bot(6, text, agent="Agent-Creation", ai_creation_res_code=history_code))
    dp = Trial([initial, current, chain(parent())], [chain(bound_video())])
    with pytest.raises(TimeoutError if expected == "execution_signal" else UpstreamReplyError):
        run_creator_trial(dp, tmp_path, monkeypatch)
    assert dp.submits == 1 and not dp.replies
    assert dp.reports[-1]["trial"]["confirmation_block"] == expected
    assert not any(r["trial"].get("intent_at") for r in dp.reports)
