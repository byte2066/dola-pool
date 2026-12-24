"""仅供管理员逐单对照的豆包 Fast 多图对话。每次只选一组，不做失败回退。"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Literal

from dola_pool.dialogue import doubao_video as video

Strategy = Literal["default", "baseline", "plan", "inline", "dialogue", "dialogue_specs"]
GROUPS = {"baseline": "A", "plan": "B", "inline": "C", "dialogue": "D", "dialogue_specs": "D+"}
DIALOGUE = {"dialogue", "dialogue_specs"}
PREFIX = "test_plan_"


def validate(strategy, model, duration, ratio, count):
    if (strategy not in GROUPS or model != "doubao-seedance-2.0-fast" or not 4 <= duration <= 15
            or ratio not in {"16:9", "9:16", "1:1", "4:3", "3:4", "21:9"} or count < 2):
        raise ValueError("对照测试仅支持豆包 Fast、4～15 秒、指定画幅和至少两张不同的原图")


def prompt_for_plan(prompt, duration, ratio, count):
    return (f"请按下面的原分镜制作一条视频。\n{prompt}\n"
            f"使用 {video.FAST}，画幅 {ratio}，时长 {duration} 秒，720p。"
            f"按上传顺序使用全部 {count} 张原参考图，保持分镜中的对应关系。"
            "请先核对模型、时长、比例和用图清单，等我确认再生成。无法使用全部原图时，请说明缺哪张并停止。")


def input_group(prompt, duration, ratio, paths):
    """同一分镜、参数和有序原图的匿名关联值，不含文件名、账号或图片地址。"""
    digest = hashlib.sha256(json.dumps([prompt, duration, ratio]).encode())
    images = set()
    for path in paths:
        with Path(path).open("rb") as source:
            image = hashlib.file_digest(source, "sha256").digest()
        if image in images:
            raise ValueError("对照测试原图内容重复，未提交")
        images.add(image)
        digest.update(image)
    return digest.hexdigest()[:24]


def dialogue_payload(payload):
    payload["chat_ability"] = {"ability_type": 3, "ability_param": ""}


def acknowledged(events, conversation_id):
    if any(isinstance(e, dict) and isinstance(e.get("data"), dict)
           and str(e["data"].get("error_code") or "0") != "0" for e in events or []):
        return False
    acks = [e.get("data") for e in events or [] if isinstance(e, dict) and e.get("event") == "SSE_ACK"]
    if len(acks) != 1 or not isinstance(acks[0], dict):
        return False
    meta = acks[0].get("ack_client_meta")
    return isinstance(meta, dict) and str(meta.get("conversation_id") or "") == str(conversation_id)


def first_payload(strategy, count, keep_text):
    def hook(payload):
        attachment, text = payload["messages"]
        images, = attachment["content_block"]
        words, = text["content_block"]
        if (images["block_type"] != 10052 or words["block_type"] != 10000
                or len(images["content"]["attachment_block"]["attachments"]) != count):
            raise ValueError("首轮附件或文字块异常，未提交")
        keep_text(payload)
        if strategy != "plan":
            attachment["content_block"].append(words)
            payload["messages"] = [attachment]
            payload["option"]["collect_id"] = payload["ext"]["collection_id"] = ""
        if strategy in DIALOGUE:
            dialogue_payload(payload)
    return hook


def ability_matches(ability, strategy, duration, ratio):
    if not ability:
        return True
    try:
        parsed = json.loads(ability) if isinstance(ability, str) else ability
    except (ValueError, RecursionError):
        return False
    if not isinstance(parsed, dict):
        return False
    if not parsed:
        return True
    if str(parsed.get("ability_type")) == "3":
        return strategy in DIALOGUE and parsed.get("ability_param", "") in ("", {}, "{}")
    return (str(parsed.get("ability_type", "17")) == "17" and strategy not in DIALOGUE
            and video.fast_ability_matches(parsed, duration, ratio))


def submitted_text(text):
    return re.search(r"已(?:经)?(?:按.{0,15})?(?:开始|提交|发起|受理|安排|生成|执行)|正在(?:后台)?(?:生成|排队|渲染)|"
                     r"排队中", re.sub(r"[\s*]+", "", text))


def conflicting_text(text):
    return submitted_text(text) or re.search(
        r"拒绝|限制|未使用|不使用|不绑定|未绑定|无需确认|无需使用|取消|版权|审核|"
        r"仅收到|无法|不保证|失败|重试|稍后再|上限|不再使用|不用|暂不|请求频繁|"
        r"限流|授权|使用费|计价|已扣|人民币|[0-9]元|额外消耗|另需|是否同意|"
        r"不(?:再|会|能|要)?(?:采用|依据|参考|使用|绑定)|不按|调整为|换成|修改为|降至",
        re.sub(r"[\s*]+", "", text))


def matches_offer(message, strategy, duration, ratio, count):
    text = re.sub(r"[\s*]+", "", message["text"])
    # 普通回复、创作助手和通用助手共用同一套规格检查，另要求肯定使用原图。
    if (message["agent_name"] not in ("Agent-GeneralTask", "Agent-Creation", "豆包")
            or message["index"] <= 0 or message["usage_model"]
            or message["upstream_error"].keys() - {"ai_creation_res_code"}
            or not ability_matches(message["chat_ability"], strategy, duration, ratio)
            or conflicting_text(text)
            or not re.search(r"(?:使用|采用|绑定|依据|按)[^。！？；]{0,18}(?:参考图|图片|原图|图1)", text)):
        return False
    return video.matches_video_offer(message, duration=duration, ratio=ratio, attachments=count)


def reference_sequence(values, originals):
    """仅比较可读列表的排列。回执字段顺序不能证明成片按此顺序使用素材。"""
    if not values or not originals:
        return "unknown"
    if len(set(values)) != len(values):
        return "duplicate"
    if set(values) != set(originals):
        return "different"
    return "same" if values == originals else "reordered"


def observe(trial, messages, delegated, vid):
    """只记观察时刻与有限枚举。历史轮次会在同一会话的不同快照中反复出现。"""
    now = time.time()
    turns = trial.setdefault("turns", [])
    for m in messages:
        if not m["bot"]:
            continue
        name = m.get("agent_name")
        role = name if name in ("Agent-GeneralTask", "Agent-Creation", "豆包") else "其他"
        if role != "其他":
            trial.setdefault("first_role", role)
        turn = [m["index"], role]
        if turn not in turns and len(turns) < 32:
            turns.append(turn)
        if m.get("tools"):
            trial.setdefault("tool_at", now)
            trial.setdefault("first_tool_status", m["tools"][0]["status"])
        if m.get("generating") or any(t["status"] in (1, 2, 3, 4) for t in m.get("tools", [])):
            trial.setdefault("execution_at", now)
    if delegated:
        trial.setdefault("delegated_at", now)
    if vid:
        trial.setdefault("video_at", now)
