"""Fast 只读历史快照与隔离回放执行器。仅供 media-relay/test-loop.sh --history。"""
import asyncio
import base64
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
from collections import Counter
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlsplit

from PIL import Image

from dola_pool.dialogue import upstream_error
from dola_pool.generation import doubao_receipts as receipts
from dola_pool.media.video_link import OFFICIAL_HOSTS

# 对接协议的显式期望。没有证据确认失败时，不能模拟退款或重复生成。
TERMINAL = {"plan_blocked", "upstream_refused", "pre_submission", "generation_failed",
            "quota_exhausted", "rate_limited"}
STATE = ("status", "execution_mode", "doubao_chat_plan", "attempt_history", "attempt",
         "validation_status", "failure_code", "upstream_error", "error", "recover_state",
         "conversation_id", "account", "doubao_download_vid")


def read_only(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    db.execute("PRAGMA query_only=ON")
    db.row_factory = sqlite3.Row
    return db


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def classify(row):
    if row["model"] != receipts.FAST_ID:
        return "other_model"
    if not (3 <= row["reference_count"] <= 9 and 5 <= row["duration"] <= 15
            and row["ratio"] == "9:16" and row["requested_resolution"] in ("720p", "", None)):
        return "outside_contract"
    if row["status"] == "completed":
        return "completed" if row.get("validation_status") == "passed" else "unverified"
    if row["status"] != "failed":
        return "in_flight"
    return "failed" if receipts.failure_stage(row) in TERMINAL else "recovering"


def media_file(root, row):
    name = Path(unquote(urlsplit(row["video_url"] or "").path)).name
    path = root / "downloads" / name
    if (row["delivery_status"] != "downloaded" or path.suffix != ".mp4" or path.is_symlink()
            or path.parent.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 256 << 20):
        raise ValueError("历史原片缺失或不能安全读取")
    return path


def link_receipt(row):
    """Check the recorded handoff at completion. Never dereference or export a signed URL."""
    if row["status"] != "completed" or row["delivery_policy"] != "link_only":
        return False
    failure = "直链交付回执不完整或不一致"
    try:
        link = urlsplit(row["video_link"] or "")
        public = urlsplit(row["video_url"] or "")
        valid_source = (link.scheme == "https" and (link.hostname or "").endswith(OFFICIAL_HOSTS)
                        and link.port in (None, 443) and link.path.strip("/")
                        and link.username is None and link.password is None)
    except (ValueError, TypeError, UnicodeError):
        # URL parsing errors can include signed input in the exception text.
        raise ValueError(failure) from None
    wm = (row["watermark_status"] or "").strip().lower()
    if not (row["validation_status"] == "passed" and row["delivery_status"] == "delivered"
            and public.path == f"/v/{row['id']}.mp4" and valid_source
            and row["finished_at"] and (row["video_link_expires_at"] or 0) > row["finished_at"]
            and (row["video_size"] or 0) > 0 and row["video_duration"]
            and abs(row["video_duration"] - row["duration"]) < 0.25
            and wm != "watermarked" and (not row["require_unwatermarked"] or wm == "unwatermarked")):
        raise ValueError(failure)
    return True


def fixture_file(work, case, duration, *, create=False):
    """One synthetic transport payload per link-only case, confined to test-loop scratch."""
    path = work / "fixture-tmp" / f"link-{case}.mp4"
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("不安全的隔离样片路径")
    if create:
        subprocess.run(["ffmpeg", "-nostdin", "-n", "-v", "error", "-f", "lavfi", "-i",
                        f"color=0x{case[:6]}:s=720x1280:r=12:d={duration}", "-an",
                        "-c:v", "libx264", "-preset", "ultrafast", "-threads", "2",
                        "-metadata", f"comment=link-fixture-{case}", str(path)],
                       check=True, timeout=30, capture_output=True)
    if not path.is_file() or not 0 < path.stat().st_size <= 256 << 20:
        raise ValueError("隔离样片缺失")
    return path


def cards():
    result = []
    for index in range(10):
        buffer = io.BytesIO()
        Image.new("RGB", (72, 128), (20 * index, 120, 240 - 15 * index)).save(buffer, "PNG")
        result.append(base64.b64encode(buffer.getvalue()).decode())
    return result


def cases(root, work, *, prepare_media=False):
    with closing(read_only(root / "tasks.db")) as db, closing(read_only(root / "pool_usage.db")) as pool:
        claims = Counter(r[0] for r in pool.execute("SELECT task_id FROM quota_claims"))
        rows = db.execute("SELECT id,model,reference_count,ratio,duration,requested_resolution,"
                          "video_url,delivery_policy,delivery_status,video_link,video_link_expires_at,"
                          "video_size,video_duration,watermark_status,require_unwatermarked,"
                          "quota_claimed,created_at,finished_at,recovered_at,"
                          + ",".join(STATE) + " FROM tasks WHERE task_type='video' ORDER BY created_at DESC,id")
        for record in rows:
            row = dict(record)
            case_id = hashlib.sha256(row["id"].encode()).hexdigest()[:16]
            receipt = receipts.latest(row)
            binding = receipt.get("binding")
            if binding == "verified" and not (receipt.get("matched") == receipt.get("expected")
                                              == row["reference_count"]):
                raise ValueError(f"{case_id}: 绑定数量不符")
            if claims[row["id"]] > 1:
                raise ValueError(f"{case_id}: 重复记账")
            linked = link_receipt(row)
            del row["video_link"]
            item = dict(case=case_id, status=row["status"], expected=classify(row), link_receipt=linked,
                        duration=row["duration"], refs=row["reference_count"], attempts=row["attempt"],
                        ratio=row["ratio"], resolution=row["requested_resolution"] or "720p",
                        binding=binding if binding in ("verified", "unknown", "search") else None,
                        stage=receipts.failure_stage(row), claim=claims[row["id"]],
                        quota_marked=bool(row["quota_claimed"]), recovered=bool(row["recovered_at"]),
                        seconds=round(row["finished_at"] - row["created_at"], 2) if row["finished_at"] else None)
            if item["expected"] == "failed":
                item["copyright"] = upstream_error.public_fields(row, item["stage"])["failure_code"] == "content_copyright"
            if item["expected"] == "completed":
                path = (fixture_file(work, case_id, item["duration"], create=prepare_media)
                        if linked else media_file(root, row))
                item["sha256"] = digest(path)
            yield item, row


def prepare(root, work, sample):
    inventory = [item for item, _ in cases(root, work, prepare_media=True)]
    selected = []
    seen = set()
    for item in inventory:
        if item["expected"] not in ("completed", "failed", "recovering"):
            continue
        key = (item["expected"], item["stage"], item["link_receipt"],
               item["binding"] if item["expected"] == "completed" else None)
        if sample and key in seen:
            continue
        seen.add(key)
        selected.append(item)
    if {x["expected"] for x in selected} != {"completed", "failed", "recovering"}:
        raise ValueError("缺少成功、明确失败或受理不明的回放样本")
    plan = dict(inventory=inventory, selected=selected, cards=cards(), sample=sample)
    (work / "history-plan.json").write_text(json.dumps(plan))
    print("历史视频", len(inventory), "入选", len(selected), dict(Counter(x["expected"] for x in selected)))


def install(server, origin, work, root):
    """仅在独立的本机 FastAPI fixture 安装。真实任务数据库始终以只读方式打开。"""
    if origin != "http://127.0.0.1:18295" or Path(server.config.DB_PATH).resolve() != Path.cwd() / "jobs.db":
        raise ValueError("仅允许隔离测试实例")
    plan = json.loads((work / "history-plan.json").read_text())
    selected = {x["case"]: x for x in plan["selected"]}
    sources = {}
    for item, row in cases(root, work):
        key = item["case"]
        if key in selected:
            if selected[key] != item or key in sources:
                raise ValueError("回放期间来源变更或编号重复")
            sources[key] = row
    if sources.keys() != selected.keys():
        raise ValueError("回放样本缺失")
    references = [base64.b64decode(s) for s in plan["cards"]]
    decoders = asyncio.Semaphore(2)
    sent = set()
    lost = False

    def log(**record):
        with (work / "dola-events.jsonl").open("a") as file:
            file.write(json.dumps(record) + "\n")

    @server.app.middleware("http")
    async def observe(request, call_next):
        nonlocal lost
        path = request.url.path
        if path == "/v1/videos/generations" and request.method == "POST":
            rid = request.headers["Idempotency-Key"]
            response = await call_next(request)
            drop = not lost and response.status_code == 200
            log(post=rid, dropped=drop, code=response.status_code)
            if drop:
                # 丢失第一次已受理的响应，要求 Relay 按原请求编号找回。
                from starlette.responses import Response
                lost = True
                return Response(status_code=502)
            return response
        if path.startswith(("/v1/videos/", "/v1/video-requests/")):
            log(get=path)
        return await call_next(request)

    async def execute(tid, model, prompt, ratio, duration, refs, client):
        key = prompt.removeprefix("history-")
        item = selected[key]
        row = sources[key]
        if (key in sent or prompt != "history-" + key or model != row["model"] or ratio != row["ratio"]
                or duration != item["duration"] or len(refs) != item["refs"]
                or [Path(ref).read_bytes() for ref in refs] != references[:len(refs)]):
            raise ValueError("重发或输入不一致")
        sent.add(key)
        fields = {name: row[name] for name in STATE}
        if item["expected"] == "completed":
            target = Path("videos") / (tid + ".mp4")
            source = (fixture_file(work, key, item["duration"]) if item["link_receipt"]
                      else media_file(root, row))
            shutil.copyfile(source, target)
            if digest(target) != item["sha256"]:
                raise ValueError("历史成片变更")
            # The relay no longer reads video bytes. Decode only the private replay copy.
            async with decoders:
                await asyncio.to_thread(subprocess.run, [
                    "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe",
                    "-threads", "2", "-f", "mov", "-i", str(target), "-map", "0:v:0", "-f", "null", "-"
                ], check=True, timeout=60, capture_output=True)
            fields["video_url"] = f"{origin}/{target}"
        server.store.update(tid, **fields)
        saved = server.store.get(tid)
        if receipts.failure_stage(saved) != item["stage"] or saved["requested_resolution"] != "720p":
            raise ValueError("回放阶段或分辨率不符")
        log(case=key, task=tid, stage=item["stage"], state=saved["status"],
            link_receipt=item["link_receipt"])

    return execute


if __name__ == "__main__":
    prepare(Path(os.environ["HISTORY_ROOT"]), Path.cwd(), os.environ.get("HISTORY_MODE") == "sample")
