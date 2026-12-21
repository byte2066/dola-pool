"""2.4.0：豆包号生图（Seedream，只接豆包）。请求体与回复结构取自 2026-10-19 网页抓包。"""
from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
from dola_pool.generation import sites


@pytest.fixture(autouse=True)
def _stubs(monkeypatch):
    v = types.ModuleType("dola_pool.automation.video_worker_ui")
    for exc in ("AccountLimitedError", "CreditInsufficientError",
                "LoginExpiredError", "RiskControlError", "SendFailedError",
                "SubmissionUnconfirmedError"):
        setattr(v, exc, type(exc, (Exception,), {}))

    async def _gen(*_a, **_k):
        raise RuntimeError("stub")

    v.generate_video = _gen
    v.resume_video = _gen
    monkeypatch.setitem(sys.modules, "dola_pool.automation.video_worker_ui", v)
    yield


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _creation(key, *, final=True):
    image = {"status": 1, "placeholder": {}}
    if final:
        image.update({
            "key": key,
            "image_thumb": {"url": f"https://cdn/{key}~thumb", "width": 384, "height": 384},
            "image_ori": {"url": f"https://cdn/{key}~dld_wm", "width": 2048, "height": 2048},
            "image_preview": {"url": f"https://cdn/{key}~pre_wm", "width": 2048, "height": 2048},
            "image_ori_raw": {"url": f"https://cdn/{key}~raw", "width": 2048, "height": 2048},
        })
    return {"block_type": 2074, "content": {"creation_block": {"creations": [{"type": 1, "image": image}]}}}


def test_image_models_and_ratio_mapping():
    assert sites.image_spec("DOUBAO_SEEDREAM_5.0_FLASH") == ("doubao", "Seedream 5.0 Flash", sites.DOUBAO_IMAGE_RATIOS)
    assert set(sites.IMAGE_MODELS) == {"doubao-seedream-5.0-flash", "doubao-seedream-5.0-pro",
                                       "doubao-seedream-4.5", "doubao-seedream-4.0"}
    # 不接 dola 生图
    assert not sites.is_image_model("dola-seedream-5.0-pro")
    assert not sites.is_image_model("seedance-2.5")
    # OpenAI size → 最接近的比例；都没给 → 自动
    assert sites.pick_image_ratio(size="1536x1024") == "3:2"
    assert sites.pick_image_ratio(size="1024x1792") == "9:16"
    assert sites.pick_image_ratio("9:16") == "9:16"
    assert sites.pick_image_ratio(None, None) == "auto"
    assert sites.pick_image_ratio(None, "auto") == "auto"


def test_payload_hook_matches_web_request():
    from dola_pool.generation import image_gen
    from protocol import dola_pure_api as dp
    payload, _, _ = dp.build_payload([], "一只猫", {"fp": "x"}, 5, "", None, video_ability=False)
    image_gen.image_payload_hook("一只猫", "Seedream 5.0 Pro", "16:9")(payload)
    text = payload["messages"][-1]["content_block"][0]["content"]["text_block"]["text"]
    assert text == "生成图片：一只猫，16:9"
    ability = payload["chat_ability"]
    assert ability["ability_type"] == 3
    inner = json.loads(ability["ability_param"])
    assert inner["ability_type"] == 1
    assert inner["ability_param"]["model"] == "Seedream 5.0 Pro" and inner["ability_param"]["ratio"] == "16:9"
    assert inner["ability_param"]["input_box_content"] == {"user_input_content": "一只猫",
                                                           "reply_message_format": "生成图片：%s"}
    assert "use_deep_think" not in payload["ext"]
    # 不给比例：文字里不带、参数里也不带（dola 网页默认）
    payload, _, _ = dp.build_payload([], "一只猫", {"fp": "x"}, 5, "", None, video_ability=False)
    image_gen.image_payload_hook("一只猫", "Seedream 4.5", None)(payload)
    assert payload["messages"][-1]["content_block"][0]["content"]["text_block"]["text"] == "生成图片：一只猫"
    assert "ratio" not in json.loads(payload["chat_ability"]["ability_param"])["ability_param"]


def test_find_images_skips_placeholders_and_dedupes():
    from dola_pool.generation import image_gen
    events = [{"data": {"patch_op": [{"patch_value": {"content_block": [_creation("a", final=False)]}}]}},
              {"data": {"patch_op": [{"patch_value": {"content_block": [_creation("a"), _creation("b")]}}]}},
              {"data": {"patch_op": [{"patch_value": {"content_block": [_creation("a")]}}]}}]
    imgs = image_gen.find_images([e["data"] for e in events])
    assert [i["key"] for i in imgs] == ["a", "b"]
    assert imgs[0]["urls"]["image_ori"].endswith("~dld_wm") and imgs[0]["width"] == 2048
    # 会话里的 content 是 JSON 字符串，也要能找到
    chain = {"messages": [{"content": json.dumps([_creation("c")])}]}
    assert [i["key"] for i in image_gen.find_images(chain)] == ["c"]


class _FakeDP:
    BASE = "https://www.doubao.com"

    def __init__(self, events, *, reply=""):
        self.events = events
        self.reply = reply
        self.hooked = None
        self.wm_calls = []

    def normalize_image_paths(self, paths):
        return [Path(p) for p in paths]

    def upload_image(self, *a):
        return {"name": "x.png", "uri": "tos/x", "width": 10, "height": 10, "format": "png"}

    def submit_chat_completion(self, session, ctx, headers, **k):
        payload = {"messages": [{"content_block": [{"content": {"text_block": {"text": k["prompt"]}}}]}], "ext": {}}
        k["payload_hook"](payload)
        self.hooked = payload
        return types.SimpleNamespace(error="", error_code="", conversation_id="conv",
                                     events=[{"data": d} for d in self.events],
                                     reply_texts=[self.reply] if self.reply else [], final_reply_text=self.reply)

    def fetch_single_chain(self, *a, **k):
        return {}

    def dola_api_post_json(self, session, ctx, endpoint, body, **k):
        assert endpoint == "/creativity/resource/get_without_watermark"
        self.wm_calls.append(body)
        return {"data": {"without_watermark": True,
                         "download_image": {key: {"url": f"https://cdn/{key}~cgen_wm0"} for key in body["uri"]}}}


def _patch(monkeypatch, tmp_path, dp, *, no_watermark=True):
    from dola_pool.generation import image_gen
    from dola_pool.generation import doubao_gen
    state = tmp_path / "cookie_state.json"
    state.write_text(json.dumps({"cookies": {"sessionid": {"value": "s", "domain": ".doubao.com"}}}))
    monkeypatch.setattr(image_gen, "_site_module", lambda site: dp)
    monkeypatch.setattr(image_gen, "_session", lambda *a, **k: (types.SimpleNamespace(close=lambda: None), {}, {}))
    monkeypatch.setattr(doubao_gen, "ensure_no_watermark", lambda *a, **k: no_watermark)
    got = []

    def fake_download(url, out_dir, stem):
        path = Path(out_dir) / f"{stem}.png"
        path.write_bytes(b"png")
        got.append(url)
        return path

    monkeypatch.setattr(image_gen, "_download", fake_download)
    monkeypatch.setattr(image_gen.time, "sleep", lambda *_a: None)
    return state, got


def test_doubao_image_uses_official_clean_url(monkeypatch, tmp_path):
    from dola_pool.generation import image_gen
    dp = _FakeDP([{"content_block": [_creation("k1")]}])
    state, got = _patch(monkeypatch, tmp_path, dp)
    res = image_gen.generate_image(account="d1", prompt="狐狸", model="doubao-seedream-5.0-flash",
                                   cookie_state_path=state, ratio="16:9", output_dir=tmp_path)
    assert dp.wm_calls == [{"uri": ["k1"]}]
    assert got == ["https://cdn/k1~cgen_wm0"]
    assert res["unwatermarked"] is True and res["ratio"] == "16:9" and len(res["images"]) == 1


def test_clean_url_failure_falls_back_to_official_download(monkeypatch, tmp_path):
    from dola_pool.generation import image_gen
    dp = _FakeDP([{"content_block": [_creation("a"), _creation("b")]}])
    state, got = _patch(monkeypatch, tmp_path, dp)

    def broken(*a, **k):
        raise RuntimeError("无水印接口挂了")

    dp.dola_api_post_json = broken
    res = image_gen.generate_image(account="d1", prompt="猫", model="doubao-seedream-4.5",
                                   cookie_state_path=state, n=1, output_dir=tmp_path)
    # 退回平台的正式下载原图（带标识），绝不拿预览图 / raw 版本
    assert got == ["https://cdn/a~dld_wm"]
    assert len(res["images"]) == 1 and res["unwatermarked"] is False


def test_non_doubao_site_rejected():
    from dola_pool.generation import image_gen
    with pytest.raises(image_gen.PureApiError):
        image_gen._site_module("dola")


def test_no_image_with_reply_is_refusal(monkeypatch, tmp_path):
    from dola_pool.generation import image_gen
    dp = _FakeDP([], reply="这个请求涉及真实人物，无法生成")
    state, _ = _patch(monkeypatch, tmp_path, dp)
    with pytest.raises(image_gen.ImageRefusedError):
        image_gen.generate_image(account="a1", prompt="x", model="doubao-seedream-4.5",
                                 cookie_state_path=state, output_dir=tmp_path, timeout=1)


def _pool(tmp_path, monkeypatch, dola=("acc1",), doubao=("db1", "db2")):
    from dola_pool.scheduling import browser_pool
    monkeypatch.setattr(config, "POOL_DB_PATH", str(tmp_path / "pool.db"))
    monkeypatch.setattr(config, "PURE_API_ENABLED", True)
    accounts_dir = tmp_path / "accounts"
    for name, domain in [(n, ".dola.com") for n in dola] + [(n, ".doubao.com") for n in doubao]:
        (accounts_dir / name).mkdir(parents=True, exist_ok=True)
        (accounts_dir / name / "cookie_state.json").write_text(json.dumps(
            {"cookies_list": [{"name": "sessionid", "value": name, "domain": domain}]}))
    bp = browser_pool.BrowserPool(accounts_dir=str(accounts_dir), db_path=str(tmp_path / "pool.db"))
    for name in list(dola) + list(doubao):
        bp.set_login_status(name, True)
        bp.set_source(name, "cookie")

    async def ok_probe(name, **_k):
        return {"ok": True, "status": "ok"}

    bp.probe_hello_async = ok_probe
    return bp


def test_pool_routes_image_by_site_and_retries(tmp_path, monkeypatch):
    from dola_pool.generation import image_gen
    bp = _pool(tmp_path, monkeypatch)
    calls = []

    def fake(**k):
        calls.append(k["account"])
        if k["account"] == "db1":
            raise image_gen.PureApiError("db1 生图提交失败: 网络抖动")
        return {"images": [{"local_path": "x.png"}], "account": k["account"], "model": k["model"]}

    monkeypatch.setattr(image_gen, "generate_image", fake)
    res = _run(bp.generate_image("猫", "doubao-seedream-4.0"))
    # 只用豆包号，dola 号 acc1 不参与
    assert res["account"] == "db2" and calls == ["db1", "db2"]
    # 拒稿不换号
    def refuse(**k):
        calls.append(k["account"])
        raise image_gen.ImageRefusedError("没出图：涉及真实人物")
    monkeypatch.setattr(image_gen, "generate_image", refuse)
    calls.clear()
    with pytest.raises(image_gen.ImageRefusedError):
        _run(bp.generate_image("x", "doubao-seedream-4.5"))
    assert len(calls) == 1


def test_pool_image_without_site_accounts(tmp_path, monkeypatch):
    bp = _pool(tmp_path, monkeypatch, doubao=())
    with pytest.raises(RuntimeError, match="没有能生图的豆包号"):
        _run(bp.generate_image("猫", "doubao-seedream-5.0-pro"))


def test_pool_image_round_robin_sequential_and_concurrent(tmp_path, monkeypatch):
    import threading
    import time
    from dola_pool.generation import image_gen

    accounts = ("db1", "db2", "db3", "db4")
    bp = _pool(tmp_path, monkeypatch, dola=("acc1",), doubao=accounts)
    picked = []
    tried_events = []

    def fake(**k):
        picked.append(k["account"])
        return {"images": [{"local_path": f"{k['account']}.png"}], "account": k["account"], "model": k["model"]}

    monkeypatch.setattr(image_gen, "generate_image", fake)

    # 顺序调用 9 次：4 个号应严格轮询（3, 2, 2, 2）
    for _ in range(9):
        _run(bp.generate_image(
            "猫",
            "doubao-seedream-5.0-flash",
            on_account_try=lambda acc, tried: tried_events.append((acc, tried)),
        ))
    assert picked[:4] == ["db1", "db2", "db3", "db4"]
    assert picked[4:8] == ["db1", "db2", "db3", "db4"]
    assert picked[8] == "db1"
    assert tried_events[0] == ("db1", ["db1"])

    # 并发调用 6 次：应优先铺满 4 个空闲号，再均匀复用
    conc_picked = []
    lock = threading.Lock()

    def slow_fake(**k):
        time.sleep(0.05)
        with lock:
            conc_picked.append(k["account"])
        return {"images": [{"local_path": f"{k['account']}.png"}], "account": k["account"], "model": k["model"]}

    monkeypatch.setattr(image_gen, "generate_image", slow_fake)

    async def burst():
        bp.set_max_concurrency(0)
        await asyncio.gather(*[bp.generate_image("狗", "doubao-seedream-5.0-flash") for _ in range(6)])

    _run(burst())
    counts = {name: conc_picked.count(name) for name in accounts}
    assert max(counts.values()) - min(counts.values()) <= 1
    assert sum(counts.values()) == 6


def test_store_isolates_image_tasks_from_video_queues_and_stats(tmp_path):
    from dola_pool.tasks.store import TaskStore

    st = TaskStore(str(tmp_path / "tasks.db"))
    k = st.create_key("client", daily_limit=1)
    kh = st.hash_api_key(k["key"])

    # 创建并跑完 1 条生图任务（不占视频 daily_limit，不污染视频队列/统计）
    st.create(
        "img_1", "doubao-seedream-5.0-flash", "画一只猫", "16:9", 0,
        api_key_hash=kh, api_key_name="client", daily_limit=1, max_pending=1,
        execution_mode="image", task_type="image",
    )
    st.update("img_1", status="processing", account="db1", started_at=100.0)
    assert st.pending_task_count() == 0
    assert st.recoverable_tasks() == []
    assert st.recoverable_queued_tasks() == []
    assert st.busy_account_ids() == {"db1"}
    assert st.queue_progress(created_at=None, duration=None)["running"] == 0
    assert st.stale_pending_tasks(stale_seconds=0, wait_cap_seconds=0) == {"stuck": [], "waiting": [], "orphans": []}
    assert st.claim("db2") is None

    # 重启恢复：生图任务直接标 failed，不回退 queued
    recovered = st.recover_runtime_jobs()
    assert recovered == ["img_1"]
    img_row = st.get("img_1")
    assert img_row["status"] == "failed" and "生图任务" in img_row["error"]

    # 完成 1 条生图任务（也不占视频统计 / 视频管理 / 自动超分 / 云转存）
    st.create(
        "img_2", "doubao-seedream-5.0-flash", "画一只狗", "1:1", 0,
        api_key_hash=kh, api_key_name="client", daily_limit=1, max_pending=1,
        execution_mode="image", task_type="image",
    )
    st.update(
        "img_2", status="completed", account="db2",
        video_url="http://127.0.0.1:8002/videos/img_2.png",
        upscale_auto=1, started_at=100.0, finished_at=110.0,
    )
    assert st.auto_upscale_pending() == []
    assert st.storage_pending(since=0) == []
    assert st.video_stats() == {"total": 0, "available": 0}
    assert st.key_usage(kh)["total"] == 0
    assert st.stats()["today_completed"] == 0
    assert st.stats()["today_failed"] == 0
    assert st.search_tasks("", 50, status="completed", task_type="video") == []

    # 但任务列表（recent_tasks / search_tasks 无 task_type）必须包含生图任务
    recent_ids = {r["id"] for r in st.recent_tasks(50)}
    assert {"img_1", "img_2"} <= recent_ids
    assert {r["id"] for r in st.search_tasks("狗", 50)} == {"img_2"}

    # 视频任务依然正常受 daily_limit / max_pending 约束
    st.create(
        "video_1", "doubao-seedance-2.0-mini", "猫跑", "16:9", 5,
        api_key_hash=kh, api_key_name="client", daily_limit=1, max_pending=1,
    )
    assert st.pending_task_count() == 1
    assert st.key_usage(kh)["total"] == 1
    assert [r["id"] for r in st.waiting_unassigned()] == ["video_1"]


def test_task_ui_renders_image_rows_without_video_controls():
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("node not installed")
    html_path = Path(__file__).resolve().parents[1] / "web" / "index.html"
    script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const html = fs.readFileSync(process.argv[1], 'utf8');
function extractFn(name) {
  const s = html.indexOf('function ' + name + '(');
  if (s < 0) throw new Error('missing ' + name);
  const p = html.indexOf(')', s);
  let i = html.indexOf('{', p), d = 0;
  for (; i < html.length; i++) {
    if (html[i] === '{') d++;
    else if (html[i] === '}') { d--; if (d === 0) return html.slice(s, i + 1); }
  }
  throw new Error('unterminated ' + name);
}
const sandbox = {
  esc: (v) => String(v ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;'),
  upscaleCell: () => '<UPSCALE>',
  deliveryBadge: () => '',
  watermarkBadge: () => '',
  quotaClaimBadge: () => '',
  sourceDetailLine: () => '',
};
vm.createContext(sandbox);
vm.runInContext(extractFn('taskVideoCell'), sandbox);
const cell = sandbox.taskVideoCell({
  id: 'img_abc123', task_type: 'image', mode: 'image',
  video_url: 'http://127.0.0.1:8002/videos/img_abc123.png',
  video_width: 2048, video_height: 2048, status: 'completed',
});
assert(cell.includes('previewImage'), 'must use previewImage');
assert(!cell.includes('playVideo'), 'must not use playVideo');
assert(!cell.includes('<UPSCALE>'), 'must not render upscale button');
assert(cell.includes('2048×2048'), 'must display image dimensions');
console.log('OK');
"""
    proc = subprocess.run(["node", "-e", script, str(html_path)], capture_output=True, text=True, check=True)
    assert proc.stdout.strip() == "OK"

