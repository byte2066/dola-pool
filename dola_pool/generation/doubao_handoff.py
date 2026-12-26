"""D+ v3 首次确认后的纯判断。取回路径永远不持有首轮快照或发送能力。"""
from __future__ import annotations

import re
import unicodedata

from dola_pool.dialogue import doubao_plan as plan, doubao_video as video
from dola_pool.generation import doubao_receipts as receipts


def expired(report, now, seconds):
    trial = report.get("trial") or {}
    since = trial.get("followup_ack_at") or trial.get("reply_ack_at")
    return bool(seconds > 0 and since and trial.get("version") == 3 and trial.get("strategy") == plan.DPLUS
                and receipts.observed_stage(report) == "acknowledged" and now - since >= seconds)


def plain_promise(text):
    return any(s in text for s in ("正在启动生成", "现在提交生成任务", "请稍候等待视频渲染完成"))


def clarification(message):
    return (message["bot"] and message["agent_name"] == "Agent-Creation"
            and message.get("clarifying") and message["resCode"] == plan.CREATION_PREFLIGHT
            and message["finished"] and message["confirmed_finish"])


def _specs_match(text, receipt):
    """硬约束仅核对数值和型号。启动意图、图像用途等自然语言由 AI 判断。"""
    if not text or len(text) > 12000 or receipt.ratio not in plan.RATIOS:
        return False
    value = unicodedata.normalize("NFKC", text).replace("*", "")
    # 只比较完整的参数值，避免 14 秒、19:16 或分镜结束时间冒充请求值。
    # 图号可能按人物、道具、场景分组，或以区间合写。真实顺序由上传回显核实，
    # 文字中是否漏图、调换用途由结构化语义判断核实。
    ratio = receipt.ratio.replace(":", r"\s*:\s*")
    return (set(video.stated_models(value)) == {video.FAST}
            and re.search(r"(?<![\d.])720\s*p(?![a-z0-9])", value, re.I)
            and re.search(rf"(?<![\d.]){ratio}(?![\d.])", value)
            and re.search(rf"(?<![\d.～~–—-]){receipt.duration}\s*(?:秒|s(?![a-z]))", value, re.I)
            and not video.conflicting_specs(value)
            and not video.confirm_mismatch(value, duration=receipt.duration, model_display=video.FAST,
                                           ratio=receipt.ratio))


def eligible(messages, original, receipt, echo, conversation, uploads):
    """完整的四条消息，首轮不变，本次确认回显后才出现新追问。"""
    trial = receipt.trial
    if (not original or len(messages) != 4 or messages[:2] != original or not receipt.confirmed
            or trial.get("version") != 3 or trial.get("strategy") != plan.DPLUS
            or trial.get("confirmation_block") or trial.get("followup_intent_at")
            or trial.get("offer_role") != "Agent-Creation" or not trial.get("reply_ack_at")
            or receipts.observed_stage(receipt.report) != "acknowledged"
            or receipt.tools or receipt.models or receipt.search or receipt.input_conflict
            or receipt.unreadable or receipt.has_video or not 2 <= receipt.count <= plan.FAST_MAX_IMAGES
            or len(uploads) != receipt.count or uploads != receipt.upload_order
            or receipt.count != receipt.submitted_count):
        return False
    user, offer, reply, last = messages
    if ([m["user_type"] for m in messages] != ["1", "2", "1", "2"]
            or len({m["message_id"] for m in messages}) != 4
            or not 0 < user["index"] < offer["index"] == trial["offer_index"] < reply["index"] < last["index"]
            or not clarification(offer) or not clarification(last) or last["text"] == offer["text"]
            or reply["text"] != echo or user["references"] != receipt.count):
        return False
    for m in messages:
        if (not m["message_id"] or not m["section"] or m["section"] != last["section"]
                or m["conversation"] != conversation or m["thread_id"] not in ("", "0")
                or not m["finished"] or not m["confirmed_finish"] or m["buttons"] or m["tools"]
                or m["usage_model"] or m["generating"] or m["vids"] or m["extra_action"]
                or m["consent_block"] or m["payment_block"]
                or not plan.ability_matches(m["chat_ability"], plan.DPLUS, receipt.duration, receipt.ratio)
                or (m is not user and (not m["text_only"] or m["other_block"] or m["references"]))
                or (m["upstream_error"] and (not m["bot"] or set(m["upstream_error"]) != {"ai_creation_res_code"}))):
            return False
    return _specs_match(last["text"], receipt)
