"""创作确认的纯判断。取回路径永远不持有首轮快照或发送能力。"""
from __future__ import annotations

import json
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


def creator_reply(receipt):
    """仅确认已核实的原方案，不复制剧情、重挂视频技能或重传素材。"""
    return (f"确认生成视频。请由视频创作智能体按刚才的方案调用视频生成工具，"
            f"按原顺序沿用首轮上传的全部 {receipt.count} 张参考图和原分镜，"
            f"仅生成 1 条视频。模型 {video.FAST}，比例 {receipt.ratio}，时长 {receipt.duration} 秒，720p。")


def direct_creator_offer(messages, receipt, conversation):
    """带图直提的首轮创作追问。上层仍须先通过付费、授权、改参及拒绝检查。"""
    if (receipt.trial or not receipt.count or receipt.ratio not in plan.RATIOS
            or not receipt.duration or not messages or not clarification(messages[-1])):
        return False
    offer = messages[-1]
    if (not offer["text_only"] or offer["other_block"] or not offer["section"]
            or re.search(r"回复|输入|发送.{0,8}确认生成", offer["text"][-80:])):
        return False
    # 豆包将附件和提示词拆成两条，也可能合在同一条。只匹配首轮，不能跨轮拼图。
    inputs = messages[:-1]
    if (len(inputs) not in (1, 2) or any(m["user_type"] != "1" for m in inputs)
            or not inputs[-1]["text"] or inputs[0]["references"] != receipt.count
            or sum(m["references"] for m in messages) != receipt.count):
        return False
    previous = 0
    for m in messages:
        if (m["index"] <= previous or not m["message_id"] or m["conversation"] != conversation
                or m["section"] != offer["section"] or m["thread_id"] not in ("", "0")
                or not m["finished"] or not m["confirmed_finish"] or m["extra_action"]
                or m["buttons"] or m["tools"] or m["usage_model"] or m["generating"] or m["vids"]
                or (m["upstream_error"] and (not m["bot"] or set(m["upstream_error"]) != {"ai_creation_res_code"}))):
            return False
        try:
            ability = json.loads(m["chat_ability"])
        except (TypeError, ValueError, RecursionError):
            return False
        if (not isinstance(ability, dict) or str(ability.get("ability_type")) != "17"
                or video.ability_model(ability) != video.FAST_ABILITY
                or not video.fast_ability_matches(ability, receipt.duration, receipt.ratio)):
            return False
        previous = m["index"]
    return True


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
            or video.is_paid_request(last["text"], last["buttons"])
            or video.requests_separate_transaction(re.sub(r"[\s*]+", "", last["text"]))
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
