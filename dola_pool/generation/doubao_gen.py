"""豆包（doubao.com）号的纯 API 出片。

协议与 dola 同一套（见 protocol/doubao_site.py），但对话流程不一样，所以单独一条路径，
dola 那边的 30 秒拼接 / 时长吸附 / 额度点数一概不碰：

1. 提交「生成视频：<提示词>，<N>s」+ chat_ability（模型/比例/时长）。豆包从文字里读时长。
2. 豆包追问是否开始生成时核对规格。带图 Fast 首轮创作追问明确确认原方案，其他场景按原流程回复。
3. 免费额度用完时再问一次「今日视频生成免费额度已用完，本次将消耗付费额度。是否继续生成？」
   → DOUBAO_ALLOW_PAID 开着就再回「确认生成」，关着就判这个号今天额度用完、换号。
4. 免费号请求会员模型（2.0 标准版 / 2.5）时回「当前无法使用 Seedance 2.5 模型……是否改用 Mini？」
   → **绝不确认**（会悄悄降级），抛 DoubaoModelLockedError，号池记下这个号不是会员、换号。
5. 出片后用官方接口 /creativity/resource/get_without_watermark 取无水印原片下载。

以上话术均为 2026-10-18 实测（会员号 + 免费号各一个）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from typing import Any, Callable

import config
from dola_pool.dialogue import doubao_plan, doubao_video, upstream_error
from dola_pool.dialogue.doubao_video import (
    confirm_mismatch, is_confirmation as looks_like_confirm_request, is_paid_request as looks_like_paid_prompt,
)
from dola_pool.dialogue import dola_responder
from dola_pool.dialogue.prompt_context import AI_REFERENCE_NOTE
from dola_pool.generation import doubao_handoff, doubao_receipts, doubao_threads, request_audit, sites, video_trace
from dola_pool.identity import doubao_account
from dola_pool.network.account_transport import redact_error
from dola_pool.dialogue.generation_errors import (
    OfferReviewError, OfficialDeliveryError, UpstreamGenerationFailed, UpstreamReplyError, VideoSkillUnavailableError,
)
from dola_pool.dialogue.upstream_reply import final_generation_failure, reply_failure
from dola_pool.generation.pure_api_gen import (
    PureApiError, PureLoginExpired,
    UnsupportedDurationError, _emit_note_text, _emit_upstream_note, _load_state,
    _media_duration, _progress_heartbeat, _timeout_for_upstream_wait,
    _wait_seconds_from_texts, clip_is_short,
)

log = logging.getLogger("dola.doubao")

CONFIRM_REPLY = "确认生成"
PAID_SCENE = doubao_video.DOWNGRADE_SCENE
# 参考图里有人物时，豆包确认参数之后可能再弹一张「素材均已获充分授权」的确认卡，点了才开始生成
AUTH_SCENE = doubao_video.AUTH_SCENE
LOGIN_EXPIRED_CODES = ("710012001",)
THROTTLE_CODES = doubao_receipts.THROTTLE_CODES


class DoubaoReadTimeout(TimeoutError):
    """跨 asyncio 线程边界保留原尝试的回执和原图核验上下文。"""


class DoubaoHandoffTimeout(DoubaoReadTimeout):
    """普通回复未交接到视频工具。短暂冷却，原会话仍然只能读取。"""


@contextmanager
def _timed_request(stage, on_poll):
    """仅记录慢请求的阶段和耗时，不记录请求内容。"""
    started = monotonic()
    try:
        yield
    finally:
        elapsed = monotonic() - started
        if elapsed >= 15:
            _emit_note_text(on_poll, f"豆包：{stage}耗时 {elapsed:.1f} 秒")


class DoubaoTransferEOF(PureApiError):
    """首轮视频提交前的二进制上传断连。不能据此重复同一个素材 POST。"""


def _upload_error(exc, index):
    """仅落库步骤和错误类型。上传地址含对象键，申请和提交地址含查询参数。"""
    from urllib.parse import urlsplit, parse_qs
    from requests.exceptions import RequestException, SSLError

    stage = "unknown"
    request = exc.request if isinstance(exc, RequestException) else None
    if request is None:
        # 协议错误的正文可能是带授权参数的 JSON。仅识别本地协议封装生成的标签。
        labels = {"prepare_upload": "prepare", "ApplyImageUpload": "apply",
                  "TOS upload": "transfer", "CommitImageUpload": "commit"}
        for prefix, label in labels.items():
            if str(exc).startswith(prefix + " "):
                stage = label
                break
    else:
        try:
            url = urlsplit(request.url or "")
        except ValueError:
            return PureApiError(f"参考图上传失败（第{index}张）: unknown InvalidURL")
        action = parse_qs(url.query).get("Action", [""])[0]
        if request.method == "POST" and url.path.startswith("/upload/v1/"):
            stage = "transfer"
        elif url.path == "/alice/resource/prepare_upload":
            stage = "prepare"
        elif action in ("ApplyImageUpload", "CommitImageUpload"):
            stage = "apply" if action == "ApplyImageUpload" else "commit"
    kind = type(exc).__name__
    if isinstance(exc, SSLError) and "SSLEOFError(" in str(exc):
        kind = "SSLError(SSLEOFError)"
    error = DoubaoTransferEOF if stage == "transfer" and kind == "SSLError(SSLEOFError)" else PureApiError
    failure = error(f"参考图上传失败（第{index}张）: {stage} {kind}")
    if isinstance(failure, DoubaoTransferEOF):
        from dola_pool.network.upload_probe import transfer_metadata
        failure.storage_target = transfer_metadata(exc).get("target")
    return failure


class DoubaoQuotaError(PureApiError):
    """豆包号今天出不了片了：免费额度用完且（没开付费 / 付费额度也没有）。号池按「每日上限」处理。"""


class DoubaoModelLockedError(PureApiError):
    """这个号用不了请求的模型（免费号请求 2.0 标准版 / 2.5）。号池记下「非会员」，换号重派。"""


class DoubaoPlanUnavailableError(PureApiError):
    """上游明确拒绝当前套餐的创作权限；暂停该号，不当作登录失效或等待出片。"""


def _site():
    from protocol import doubao_site
    from dola_pool.generation.pure_signer import install_site
    module = doubao_site.load()
    install_site(module, doubao_site.SITE, doubao_site.SIGNER_ENV)
    return module


def _session(dp, state_file, proxy: str):
    from protocol import doubao_site
    session, ctx, headers = dp.setup_session(region=doubao_site.REGION, pc_version=doubao_site.PC_VERSION,
                                             proxy=proxy or "", login_pure=True, login_state_file=str(state_file))
    stage = "身份初始化"
    try:
        data = dp.dola_api_post_json(session, ctx, "/alice/user/get_web_anon_id", {},
                                     label="doubao_session_identity", referer=f"{dp.BASE}/chat/")
        if str(data.get("code")) in LOGIN_EXPIRED_CODES:
            raise PureLoginExpired("豆包登录态已失效，尚未提交生成")
        dp.assert_ok(data, "doubao_session_identity")
        identity = data.get("data") if isinstance(data.get("data"), dict) else data
        dp.apply_anon_id_to_ctx(ctx, identity)
        if identity.get("device_id"):
            ctx["device_id"] = str(identity["device_id"])
        stage = "会话启动"
        launch = dp.dola_api_post_json(session, ctx, "/alice/user/launch", {},
                                       label="doubao_session_launch", referer=f"{dp.BASE}/chat/")
        if str(launch.get("code")) in LOGIN_EXPIRED_CODES:
            raise PureLoginExpired("豆包登录态已失效，尚未提交生成")
        dp.assert_ok(launch, "doubao_session_launch")
        session._doubao_launch = launch
        stage = "保存账号上下文"
        state_path = Path(state_file)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        saved = state.get("ctx") if isinstance(state.get("ctx"), dict) else {}
        state["ctx"] = saved
        saved.update({key: ctx[key] for key in ("fp", "web_id", "tea_uuid", "device_id") if ctx.get(key)})
        # Keep an interrupted write from truncating the account's imported login state.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=state_path.parent,
                                         prefix=".cookie_state_", suffix=".tmp", delete=False) as saved_file:
            temp_path = Path(saved_file.name)
            try:
                temp_path.chmod(0o600)
                saved_file.write(json.dumps(state, ensure_ascii=False, indent=2))
            except BaseException:
                saved_file.close()
                temp_path.unlink(missing_ok=True)
                raise
        try:
            os.replace(temp_path, state_path)
        finally:
            temp_path.unlink(missing_ok=True)
        return session, ctx, headers
    except PureLoginExpired:
        session.close()
        raise
    except Exception as exc:
        session.close()
        raise PureApiError(f"豆包{stage}失败（{type(exc).__name__}），尚未提交生成") from None


# ---------------------------------------------------------------- 会话解析

def _video_tools(ext: dict) -> list[dict]:
    """视频工具的结构化结果（状态 / 失败码 / 原因枚举）；图片等其他工具不算。"""
    out = []
    for record in doubao_receipts.records(ext):
        if not isinstance(record, dict) or record.get("file_type") not in (None, "", "video"):
            continue
        if record.get("tool_name") and "video" not in str(record["tool_name"]).lower():
            continue
        status = str(record.get("status") or "")
        reason = str(record.get("failure_reason") or "")
        out.append({"model": doubao_video.tool_model(record), "status": int(status) if re.fullmatch(r"[0-9]{1,3}", status) else 0,
                    "task_id": str(record.get("task_id") or ""),
                    "failCode": str(record.get("fail_code") or ""),
                    "reason": reason if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason) else ""})
    return out


def needs_portrait_auth(prompt, images) -> bool:
    """人物素材按调用方的来源说明或明确的人物参考要求判断，不上传图片做探测。"""
    if not images:
        return False
    text = str(prompt or "")
    if AI_REFERENCE_NOTE in text:
        return True
    # 只去掉被否定的对象，保留“不要改变人脸”“不出现其他人，保留原角色五官”等正向约束。
    text = re.sub(r"(?:没有|无|无需|不含|不需要|不要|不得|禁止|不|避免|去掉|排除|避开)"
                  r"(?:再|出现|显示|展示|包含|添加|使用|拍摄|露出|有|任何|其他|新的|额外的)*"
                  r"(?:人物|人脸|人像|角色|肖像|真人|五官|脸部特征|面部特征)", " ", text)
    return bool(re.search(
        r"人脸|肖像|五官|脸部特征|面部特征|人物参考|角色参考|角色造型锁定|"
        r"(?:人物|角色|真人|人像|脸部|面部)(?:的)?(?:照片|图片|照|图|特写)|"
        r"(?:参考图|图\s*\d+)[^，。；\n]{0,12}(?:人物|人像|角色|真人)", text))


def material_refusal(text: str) -> bool:
    text = re.sub(r"[\s*]+", "", text or "")
    return bool(re.search(
        r"(?:被判定|检测到|生成失败).{0,20}不符合规定的人脸|"
        r"(?:未开启|未打开|需要开启|请开启|请打开)素材合规承诺|"
        r"打开素材合规承诺后[，,]?再(?:重新)?(?:发起|生成|提交|重试)", text))


def final_failure(msgs: list[dict]) -> dict | None:
    """会话最后一条机器人消息的视频工具已判失败、且整个会话没有视频时，返回失败详情。

    工具 status=5 通常带非零 fail_code。素材合规失败可能只带 tool_failed 和明确拒绝原因。
    「额度未扣除」这类话本身不能证明会话已结束，ai_creation_res_code 单独非 0 也不算失败。
    """
    latest = next((m for m in reversed(msgs) if m["bot"]), None)
    if not latest or latest["index"] <= max((m["index"] for m in msgs if not m["bot"]), default=-1):
        return None                       # 之后又有人在会话里回过话：等新的结果
    if (latest["finished"] and latest["tools"] and all(t["status"] == 5 for t in latest["tools"])
            and material_refusal(latest["text"]) and not any(m["bot"] and m["vids"] for m in msgs)):
        code = next((t["failCode"] for t in latest["tools"] if t["failCode"] not in ("", "0")), "")
        return dict(code=code, category="素材合规", text=latest["text"], index=latest["index"],
                    reason="", not_charged=False, retryable=False)
    if not any(t["failCode"] not in ("", "0") for t in latest["tools"]):
        return None
    failure = final_generation_failure(latest, any(m["bot"] and m["vids"] for m in msgs))
    if failure:
        tool = next(t for t in reversed(latest["tools"]) if t["failCode"] not in ("", "0"))
        failure.update(code=tool["failCode"], reason=tool["reason"], index=latest["index"])
    return failure


def _extra_text_content(content: dict) -> bool:
    """普通文字也会带空的展示字段。仅接受实测的空字符串，未知字段即使为空也要核对。"""
    if any(key != "text_block" and (key != "pc_event_block" or value != "")
           for key, value in content.items()):
        return True
    words = content.get("text_block")
    return not isinstance(words, dict) or not isinstance(words.get("text"), str) or any(
        key != "text" and (key not in {"icon_url", "icon_url_dark", "summary"} or value != "")
        for key, value in words.items())


# 两条原会话中完全相同的“已查看相关技能”展示对（10040 + 10019）。
# 只核对已观察到的静态展示内容，不执行、转存或泛化放行文件操作。
_SKILL_DISPLAY_SHA256 = "145d7a4f3016962ec06ee72dca6bf1d73ae4fecb59844b2d2003a3d8f9027a0a"


def _general_display(blocks):
    """通用助手在文字前折叠显示耗时，有时同时显示一次已结束的技能查阅。"""
    if not blocks or not all(isinstance(b, dict) and isinstance(b.get("content"), dict) for b in blocks):
        return ""
    types = [str(b.get("block_type")) for b in blocks]
    if types not in (["10091", "10000"], ["10091", "10040", "10019", "10000"]):
        return ""
    if _extra_text_content(blocks[-1]["content"]):
        return ""
    for block in blocks:
        control = block.get("control_info", {})
        if (block.keys() - {"block_id", "parent_id", "block_type", "content", "control_info", "extra_info",
                            "meta_info", "append_fields", "is_finish"}
                or block.get("extra_info", {}) != {} or block.get("append_fields", []) != []
                or block.get("meta_info", []) != [] or not isinstance(control, dict)
                or control.keys() - {"is_collapsed", "collapse_block_id"}
                or not isinstance(control.get("is_collapsed", True), bool)
                or not isinstance(control.get("collapse_block_id", ""), str)):
            return ""
    content = blocks[0]["content"]
    elapsed = content.get("elapsed_block")
    if (content.keys() - {"elapsed_block", "pc_event_block"} or content.get("pc_event_block", "") != ""
            or not isinstance(elapsed, dict) or elapsed.keys() != {
                "visible", "style", "display_text", "start_time_s", "end_time_s"}
            or elapsed["visible"] is not False or elapsed["style"] != 1 or elapsed["display_text"] != "已完成"
            or not all(isinstance(elapsed[k], str) and re.fullmatch(r"[0-9]{10}", elapsed[k])
                       for k in ("start_time_s", "end_time_s"))
            or any(b.get("is_finish") is not True for b in blocks[:-1])):
        return ""
    if len(blocks) == 2:
        return "elapsed"
    pair = json.dumps([b["content"] for b in blocks[1:3]], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "elapsed_skill" if hashlib.sha256(pair.encode()).hexdigest() == _SKILL_DISPLAY_SHA256 else ""


def _messages(chain: Any) -> list[dict]:
    """/im/chain/single 回包 → 按会话序号排好的消息（只取用得到的字段）。"""
    found: dict[str, dict] = {}

    def walk(obj):
        if isinstance(obj, dict):
            if "index_in_conv" in obj and "message_id" in obj and isinstance(obj.get("content_block"), list):
                found[str(obj["message_id"])] = obj
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    walk(chain)
    out = []
    for raw in found.values():
        texts: list[str] = []
        buttons: list[dict] = []
        vids: list[str] = []
        generating = False
        block_keys = set()
        finished = True
        finished_blocks = []
        for block in raw.get("content_block") or []:
            if not isinstance(block, dict):
                continue
            finished_blocks.append(str(block.get("is_finish", "")).lower())
            if block.get("is_finish") is False:
                finished = False
            content = block.get("content") or {}
            block_keys.update(content)
            text = (content.get("text_block") or {}).get("text")
            if isinstance(text, str) and text.strip():
                texts.append(text.strip())
            button = content.get("button_block")
            if isinstance(button, dict):
                buttons.append(button)
            generating = generating or isinstance(content.get("creation_block"), dict)
            for item in doubao_threads.creation_items(content):
                vid = doubao_threads.video_id(item)
                if vid and vid not in vids:
                    vids.append(vid)
        try:
            index = int(raw.get("index_in_conv") or 0)
        except (TypeError, ValueError):
            index = 0
        ext = raw.get("ext") if isinstance(raw.get("ext"), dict) else {}
        out.append({
            "index": index,
            "created_at": raw.get("create_time"),
            "conversation": str(raw.get("conversation_id") or ""),
            "section": str(raw.get("section_id") or ""),
            "user_type": str(raw.get("user_type") or ""),
            "clarifying": str(ext.get("is_creation_clarifying")) == "1",
            "extra_action": bool(ext.get("commerce_model_data_v1") or ext.get("user_creation")
                                 or ext.get("ai_creation_tool_list") not in (None, "", "[]", [])
                                 or block_keys - {"attachment_block", "text_block", "pc_event_block"}),
            "message_id": str(raw.get("message_id") or ""),
            "thread_id": str(raw.get("thread_id") or ""),
            "chat_ability": (json.dumps(ext["chat_ability"]) if isinstance(ext.get("chat_ability"), dict)
                             else ext.get("chat_ability") or ""),
            "upstream_error": upstream_error.from_message(raw),
            "bot": str(raw.get("user_type")) == "2",
            "text": "\n".join(texts),
            "general_display": (_general_display(raw["content_block"])
                                if ext.get("agent_name") == "Agent-GeneralTask" else ""),
            "text_only": bool(texts) and all(
                isinstance(block, dict) and block.get("block_type") in (None, 10000, "10000")
                and isinstance(block.get("content"), dict)
                and isinstance(block["content"].get("text_block"), dict)
                and not any(v for k, v in block["content"].items() if k != "text_block")
                for block in raw["content_block"]),
            "consent_block": bool(block_keys & {"consent_block", "authorization_block"}),
            "payment_block": bool(block_keys & {"payment_block", "pay_block"}),
            "other_block": any(
                not isinstance(block, dict) or block.get("block_type") not in (None, 10000, "10000")
                or not isinstance(block.get("content"), dict) or _extra_text_content(block["content"])
                for block in raw["content_block"]),
            "buttons": buttons,
            "vids": vids,
            "resCode": str(ext.get("ai_creation_res_code") or ""),
            "tools": _video_tools(ext),
            "usage_model": doubao_video.usage_model(ext),
            "finished": finished and str(ext.get("is_finish", "1")).lower() in {"1", "true"},
            "confirmed_finish": (all(v in {"", "1", "true"} for v in finished_blocks)
                                 and (str(ext.get("is_finish", "")).lower() in {"1", "true"}
                                      or bool(finished_blocks) and all(finished_blocks))),
            # 哪个智能体回的：视频创作是 Agent-Creation（带 use_creation），普通对话是 seed_main
            "agent_intention": str(ext.get("agent_intention") or ""),
            "input_skill": video_trace.input_skill(ext.get("input_skill")),
            "agent_name": str(ext.get("agent_name") or ""),
            "creation": bool(str(ext.get("use_creation") or "") == "1" or str(ext.get("has_video_gen") or "") == "1"
                             or str(ext.get("agent_name") or "") == "Agent-Creation"),
            "generating": generating or str(ext.get("has_video_gen") or "") == "1",
            "references": sum(len((block.get("content") or {}).get("attachment_block", {}).get("attachments") or [])
                              for block in raw.get("content_block") or [] if isinstance(block, dict)),
        })
    out.sort(key=lambda m: m["index"])
    return out


def _followup_question(trial, message):
    """创作助手回显的二次分镜可能含有剧情台词。协议明确在追问时只看结构化执行证据。"""
    return (trial.get("version") == 3 and trial.get("strategy") == doubao_plan.DPLUS
            and trial.get("reply_ack_at") and message["index"] > trial.get("offer_index", 0)
            and doubao_handoff.clarification(message) and not message["tools"]
            and not message["usage_model"] and not message["generating"] and not message["vids"])


def _observe_video_receipts(delegation, msgs):
    """轮询及发送前最后一次读链都可能是唯一一次读到受理或模型凭据。"""
    trial = delegation.receipt.trial
    for index, m in enumerate(msgs):
        if not m["bot"]:
            # 重启后从原会话恢复「已确认、尚未看到委派」状态。首轮普通助手的
            # 接管短确认不算方案确认，否则会跳过随后真正的通用任务方案。
            previous = msgs[index - 1] if index else None
            if (not delegation.receipt.trial and previous and previous["bot"] and previous.get("agent_name") == "Agent-GeneralTask"
                    and looks_like_confirm_request(previous["text"]) and m["text"].strip() == CONFIRM_REPLY):
                delegation.confirmed = True
            continue
        if m.get("agent_name") == "Agent-GeneralTask" and (m["vids"] or _creation_accepted(m)):
            delegation.active = True
        if (not delegation.active and trial.get("reply_ack_at") and trial.get("version") == 3
                and not trial.get("post_ack_execution_notice") and m["index"] > trial.get("offer_index", 0)
                and not _followup_question(trial, m)
                and (m["usage_model"] or _creation_accepted(m) or doubao_plan.submitted_text(m["text"])
                     or doubao_plan.execution_notice(m["text"]) or doubao_plan.safety_kind(m) == "execution_signal")):
            # 文字受理提示或用量可能在后续快照中消失。保留等待依据，不把它当作实际工具调用。
            trial["post_ack_execution_notice"] = True
        if not m["vids"]:
            # 先到的用量和已完成工具记录可能在成片卡出现时从快照消失。
            delegation.usage_models.update(doubao_video.receipt_models(m))


def _result_model_error(msgs, vid, requested, delegation):
    receipt = delegation.receipt
    if receipt.trial:
        return (doubao_video.result_model_error(msgs, vid, requested, delegation.usage_models)
                or (receipt.fast_error() if requested == doubao_video.FAST else ""))
    # 普通直提和原会话取回共用规则。没有披露模型就留空，不猜测，也不据此扣下成片。
    return doubao_video.result_model_error(msgs, vid, requested, delegation.usage_models | receipt.models,
                                           require_evidence=False)


def _wrong_conversation(main, conversation_id):
    return any(str(m.get("conversation_id") or conversation_id) != str(conversation_id)
               for m in _iter_raw_messages(main))


def _video_snapshot(dp, session, ctx, conversation_id, main, delegation):
    """主会话和线程独立判终态，不能把两个会话的消息序号混排。"""
    if _wrong_conversation(main, conversation_id):
        raise TimeoutError("原会话标识不符，只读复查，不重新提交")
    children = delegation.read(dp, session, ctx, conversation_id, main)
    groups = [_messages(source) for source in [main, *children]]
    _remember_creator_acceptance(groups[0], delegation)
    if delegation.receipt.direct_accepted:
        delegation.execution_seen = True
        delegation.confirmed = True
    msgs = [m for group in groups for m in group]
    _observe_video_receipts(delegation, msgs)
    vids = list(dict.fromkeys(v for m in msgs if m["bot"] for v in m["vids"]))
    chain = [main, *children] if children else main
    failed = None
    if not vids:
        # 无码失败无法确定多个并行委派的总结果。其他线程仍在执行或缺失时继续等。
        latest_bots = [next((m for m in reversed(group) if m["bot"]), None) for group in groups]
        active_tool = any(m and any(t["status"] in (1, 2, 3, 4) for t in m["tools"]) for m in latest_bots)
        for group in reversed(groups):
            failed = final_failure(group)
            terminal = next((m for m in reversed(group) if m["bot"]), None)
            # 通用委派可以只有 status=5 而没有错误码。走同一条连续两次判定路径，
            # 保留明确额度、授权、合规拒绝原有的处理语义。
            if (not failed and delegation.read_only and not active_tool
                    and len(children) == len(delegation.ids) and terminal and terminal["finished"]
                    and terminal["tools"] and all(t["status"] == 5 and t["failCode"] in ("", "0")
                                                  for t in terminal["tools"])
                    and terminal["index"] > max((m["index"] for m in group if not m["bot"]), default=-1)
                    and not wants_authorization(terminal) and not _video_quota_evidence(terminal)
                    and reply_failure(terminal["text"]) != "内容拒绝"):
                failed = dict(code="", category="上游生成失败", index=terminal["index"],
                              text=terminal["text"] or "后台视频工具报告失败", reason="", not_charged=False)
            if failed:
                failed["identity"] = (terminal["thread_id"], terminal["message_id"], terminal["index"],
                                      failed["code"], failed["category"], failed["text"],
                                      tuple((t["task_id"], t["reason"]) for t in terminal["tools"]))
                failed["upstream_error"] = terminal["upstream_error"]
                failed["quota"] = _video_quota_evidence(terminal)
                break
    return chain, msgs, vids, failed


def _delivery_source(chain, delegation, vid):
    if not delegation.read_only and not delegation.receipt.trial:
        return chain
    # 已知成片 ID 时，下载接口失效也不能取到别的线程或用户输入里的视频。
    return [item for raw in _iter_raw_messages(chain) if str(raw.get("user_type")) == "2"
            for block in raw["content_block"] if isinstance(block, dict)
            for item in doubao_threads.creation_items(block.get("content") or {})
            if doubao_threads.video_id(item) == vid]


def _v3_confirmation(display, ratio, duration):
    return f"确认生成视频，使用 {display} 模型，比例：{ratio}，时长：{duration} 秒，720p。"


_MISSING_VIDEO_PROMPT = "豆包已收到参数确认，但仍要求提供视频提示词，未见视频工具受理，未重复发送"


_NO_HANDOFF = "已收到方案确认回执，尚未见视频工具接管，已保留原会话，未重复提交"


def _after_ack_observation(msgs, delegation):
    """仅识别已确认但还没执行的本轮消息。前台和取回都要求连续两次一致。"""
    receipt = delegation.receipt
    trial = receipt.trial
    if (not delegation.confirmed or delegation.active or not msgs
            or trial.get("strategy") != doubao_plan.DPLUS or trial.get("version") != 3
            or trial.get("followup_intent_at") or not trial.get("offer_index") or receipt.models or delegation.usage_models
            or doubao_receipts.observed_stage(receipt.report) != "acknowledged"):
        return None
    last = msgs[-1]
    # 确认后只看到了旧提案或本次确认的回显，并没有新回复。不能把它当作执行失败。
    if (config.RECOVER_TIMEOUT_SECONDS > 0 and config.NO_ACK_SECONDS > 0
            and time.time() - trial["reply_ack_at"] >= config.NO_ACK_SECONDS
            and trial.get("offer_role") == "豆包" and last["thread_id"] in ("", "0")
            and last["message_id"] and last["finished"] and last["confirmed_finish"]
            and last["text_only"] and not last["buttons"] and not last["upstream_error"]
            and not last["other_block"] and not last["tools"] and not last["references"]):
        old_offer = (last["bot"] and last["agent_name"] == "豆包" and plain_chat_reply(last)
                     and last["index"] == trial["offer_index"]
                     and last["text"] == (trial.get("review") or {}).get("text"))
        echo = (not last["bot"] and last["index"] > trial["offer_index"]
                and last["text"] == _v3_confirmation(doubao_video.FAST, receipt.ratio, receipt.duration))
        if old_offer or echo:
            return "stalled", last["message_id"], last["index"], last["text"]
    if len(msgs) < 2:
        return None
    reply = msgs[-2]
    if (reply["bot"] or not last["bot"] or not plain_chat_reply(last)
            or not trial["offer_index"] < reply["index"] < last["index"]
            or reply["text"] != _v3_confirmation(doubao_video.FAST, receipt.ratio, receipt.duration)
            or any(m["thread_id"] not in ("", "0") or not m["message_id"] or not m["finished"]
                   or not m["confirmed_finish"] or not m["text_only"] or m["other_block"]
                   or m["buttons"] or m["upstream_error"] for m in (reply, last))):
        return None
    # 追问前只允许参数回显，避免把示例、条件句或其他任务的追问当成本次终态。
    text = re.sub(r"[\s*]+", "", last["text"])
    if re.fullmatch(r"(?:收到[，,]参数确认[：:])?"
                    r"(?:✅?模型[：:]Seedance2\.0Fast|✅?(?:画幅|比例)[：:]\d+:\d+(?:竖屏|横屏)?|"
                    r"✅?时长[：:]\d+秒|✅?(?:分辨率|清晰度)[：:]720p){0,4}"
                    r"请(?:把视频提示词(?:（画面内容描述）)?发给我|(?:提供|补充)视频提示词)"
                    r"(?:[，,]我就可以继续生成)?[。！!？?]*", text):
        kind = "prompt"
    elif doubao_handoff.plain_promise(text):
        kind = "promise"
    elif plain_skill_handoff_candidate(text):
        kind = "stalled"
    else:
        return None
    return kind, reply["message_id"], reply["index"], last["message_id"], last["index"], last["text"]


def _standalone_quota_refusal(message):
    """独立的额度拒绝可能也带追问标记。完整创作方案中的用量说明和剧情不能据此停号。"""
    if message["tools"] or message["generating"] or doubao_video.stated_models(message["text"]):
        return {}
    return _video_quota_evidence(message)


def _delegated_refusal(msgs, delegation) -> tuple[str, dict]:
    # 已委派后普通对话的确认、权限提示不再决定生成状态。
    latest = next((m for m in reversed(msgs)
                   if m["bot"] and (not delegation.active or not plain_chat_reply(m))), None)
    if not latest or not latest["finished"] or wants_authorization(latest):
        return "", {}
    if not delegation.active and _followup_question(delegation.receipt.trial, latest):
        quota = _standalone_quota_refusal(latest)
        return (latest["text"], quota) if quota else ("", {})
    if reply_failure(latest["text"]) == "内容拒绝" or (
            not latest["tools"] and material_refusal(latest["text"])):
        return latest["text"], {}
    # 委派子线程可能只有创作端的文字拒绝，没有视频工具卡。普通助手无权终止委派。
    if quota := _video_quota_evidence(latest):
        return latest["text"], quota
    if not delegation.active and (looks_like_quota_exhausted(latest["text"])
                                  or looks_like_plan_unavailable(latest["text"])):
        return latest["text"], {}
    return "", {}


def quota_message_time(value) -> float:
    """普通聊天和工作模式都按原拒绝回执的秒或毫秒时间戳计算。"""
    stamp = str(value or "")
    return int(stamp) / (1000 if len(stamp) == 13 else 1) if re.fullmatch(r"[0-9]{10}(?:[0-9]{3})?", stamp) else 0


def _video_quota_evidence(message: dict) -> dict:
    """只认创作端的明确额度拒绝，不把普通回复、付费选择或受理通知记为耗尽。"""
    text = message.get("text", "")
    if (not message.get("bot") or not message.get("finished") or plain_chat_reply(message)
            or not (message["creation"] or message["tools"] or message["agent_name"] == "Agent-GeneralTask")
            or message["vids"] or any(t["status"] != 5 for t in message["tools"])
            or not looks_like_quota_exhausted(text) or looks_like_paid_prompt(text, message["buttons"])
            or wants_authorization(message) or reply_failure(text) == "内容拒绝"):
        return {}
    # 原会话回放可能已跨日。只保存对应机器人的拒绝，不复用包含历史对话的 detail。
    at = quota_message_time(message.get("created_at"))
    return {"doubao_quota_blocked": True, "quota_reason": doubao_plan.review_text(text)[:300], "quota_observed_at": at}


_RECOVER_RE = re.compile(r"预计\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(\d{1,2})\s*[:：]\s*(\d{2})\s*恢复")


def quota_recover_at(text: str, now: float | None = None) -> float | None:
    """豆包额度用完时给的恢复时刻（北京时间）→ 时间戳；没说就返回 None。

    2026-11-03 体验套餐原话：「近 7 天额度已用完，预计11月5日 01:59 恢复。升级到标准套餐畅享更多额度。」
    额度按 7 天算，不是每天零点重置，所以要锁到它说的时刻。
    """
    m = _RECOVER_RE.search(text or "")
    if not m:
        return None
    import datetime as _dt
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Shanghai")
    except Exception:  # noqa: BLE001 - 没有 tzdata 时用固定 +8
        tz = _dt.timezone(_dt.timedelta(hours=8))
    now = time.time() if now is None else now
    year = _dt.datetime.fromtimestamp(now, tz).year
    month, day, hour, minute = (int(x) for x in m.groups())
    try:
        at = _dt.datetime(year, month, day, hour, minute, tzinfo=tz).timestamp()
        if at < now - 86400:               # 跨年：12 月底说「1月2日恢复」
            at = _dt.datetime(year + 1, month, day, hour, minute, tzinfo=tz).timestamp()
    except ValueError:
        return None
    return at


def _compact(text: str) -> str:
    return re.sub(r"[\s*]+", "", text or "")


def looks_like_model_locked(text: str) -> bool:
    c = _compact(text)
    return "无法使用" in c and ("模型" in c or "seedance" in c.lower())


def plain_chat_reply(message: dict) -> bool:
    """普通助手的最终文字没有调用视频技能，权限和等待话术均不作创作回执。"""
    return bool(message.get("finished") and message.get("text") and not message.get("creation")
                and not message.get("generating") and (message.get("agent_name") == "豆包"
                    or message.get("agent_intention") == "seed_main"))


def _fast_confirmation_offer(text):
    return wants_creation_confirmation(text) or looks_like_confirm_request(text)


def _creator_exchange(msgs, delegation):
    """只匹配主会话末轮的原方案、确认回显和后续回复。"""
    if len(msgs) < 3 or delegation.active or delegation.receipt.trial:
        return False
    offer, echo, last = msgs[-3:]
    return (offer["bot"] and offer["agent_name"] == "Agent-Creation" and _fast_confirmation_offer(offer["text"])
            and echo["user_type"] == "1"
            and echo["text"] in (CONFIRM_REPLY, doubao_handoff.creator_reply(delegation.receipt))
            and offer["index"] < echo["index"] < last["index"]
            and len({m["section"] for m in (offer, echo, last) if m["section"]}) <= 1
            and all(m["thread_id"] in ("", "0") for m in (offer, echo, last)))


def _remember_creator_acceptance(msgs, delegation):
    """明确的受理回执可能只出现一轮。仅用于等待，不能作为工具、委派、绑定或成片凭据。"""
    if not _creator_exchange(msgs, delegation):
        return
    offer, echo, last = msgs[-3:]
    submitted = re.fullmatch(r"(?:本次)?视频生成已提交(?:[，,]请确认接收提醒)?[。！!]?", _compact(last["text"]))
    if (last["bot"] and last["agent_name"] == "Agent-Creation" and last["finished"]
            and offer["section"] and offer["section"] == echo["section"] == last["section"]
            and not (last["buttons"] or last["payment_block"] or last["consent_block"] or last["vids"])
            and not (wants_authorization(last) or reply_failure(last["text"]) or reference_failure(last["text"])
                     or looks_like_quota_exhausted(last["text"]) or doubao_video.extra_consent(last["text"])
                     or (not submitted and doubao_video.awaiting_confirmation(last["text"])))
            and not looks_like_plan_unavailable(last["text"])
            and (submitted or last["generating"]
                 or any(t["status"] in (1, 2, 3, 4) for t in last["tools"]))):
        delegation.receipt.direct_accepted = True
        delegation.confirmed = True


def _creator_handoff_at(dp, msgs, delegation):
    """只读取回时从本轮确认回显计时，不能把首轮普通对话或已受理任务判成未接管。"""
    if delegation.execution_seen or delegation.receipt.direct_accepted or not _creator_exchange(msgs, delegation):
        return 0
    echo, last = msgs[-2:]
    if (last["bot"] and plain_chat_reply(last) and not last["buttons"] and not last["tools"]
            and not last["payment_block"] and not last["consent_block"]
            and not reply_failure(last["text"]) and not material_refusal(last["text"])
            and not dp.looks_like_content_refusal(last["text"]) and not reference_failure(last["text"])
            and not looks_like_quota_exhausted(last["text"]) and not looks_like_paid_prompt(last["text"])
            and not any(m["bot"] and _creation_accepted(m) for m in msgs)):
        return quota_message_time(echo["created_at"]) or quota_message_time(last["created_at"])
    return 0


def reference_failure(text: str) -> str:
    """A required image was rejected, unavailable, or explicitly dropped from creation."""
    if doubao_receipts.denies_originals(text):
        return text[-1200:]
    value = doubao_video.offer_constraints(text or "")
    # Questions and conditional advice are not a report that the supplied image failed.
    value = re.sub(r"(?:如果|若|假如|当(?!前)).{0,60}?(?:[，,。；;]|$)", "", value)
    value = re.sub(r"(?:不会|并未|没有|无需|不要|避免|防止).{0,8}(?:放弃|忽略|不使用|不参考|丢失|失效|无法读取)", "", value)
    patterns = (
        r"(?:参考图|参考图片|图片资源|图像资源|上传的图片|参考素材).{0,24}(?:无法读取|不可读取|无法访问|不可用|已失效|失效素材|不存在|未找到|丢失|加载失败)",
        r"(?:无法读取|无法访问|无法使用|无法识别|未能读取|未能访问).{0,16}(?:参考图|参考图片|上传的图片|图片资源|参考素材)",
        r"(?:不再引用|不使用|不参考|放弃|忽略).{0,12}(?:参考图|参考图片|上传的图片|失效素材)",
        r"(?:改为|改成|改用|先按|直接按|仅按).{0,12}(?:纯文字|纯文本|文字设定|文字描述).{0,12}生成",
        r"(?:改为|改成|改用|切换(?:为|成|到)?|转[为成]?)(?:纯?文字|纯?文本|文字设定|文字描述)生成",
    )
    return text[-1200:] if any(re.search(pattern, value) for pattern in patterns) else ""


_NOT_A_VIDEO = r"(?!提示词|脚本|方案|文案|指令)"


def wants_creation_confirmation(text: str) -> bool:
    """普通助手问「要不要/要我…生成视频」「要我直接帮你发起这个视频生成吗」：回「确认生成」。"""
    value = _compact(text)
    if re.search(_REFUSES_VIDEO, value):
        return False
    return bool(re.search(
        r"(?:要不要|是否|需要我|要我|可以.{0,8}直接).{0,24}"
        r"(?:生成.{0,8}视频|视频.{0,4}生成|(?:发起|开始|启动|提交)(?:这个|这条|该)?生成)" + _NOT_A_VIDEO, value))


_REFUSES_VIDEO = r"(?:无法|不能|没办法|没法|不支持|暂不支持|没有).{0,16}(?:(?:生成|导出|发起|调用).{0,10}视频|视频.{0,6}(?:生成|执行能力))"


def plain_skill_handoff_candidate(text: str, *, fast=False) -> bool:
    """普通助手在催促后仍自称无视频生成能力、且不含会员/付费限制时，可用「确认生成」触发 multi_agent 切入创作代理。"""
    value = _compact(text)
    if re.search(r"升级|开通|会员|付费|购买|套餐|充值|订阅", value):
        return False
    return bool(re.search(_REFUSES_VIDEO, value) or dola_responder._CANT.search(value)
                or (fast and re.search(r"(?:无法|不能|没有|没法|没办法).{0,32}(?:调度|唤起|调用|触发|执行|渲染|出片)", value)))


_OFFERS_LAUNCH = r"(?:要不要|是否|需要我|要我|你想|想要).{0,16}(?:出片|发起|开始生成|生成(?:这个|这条|该)?视频(?!提示词))"


def offers_only_prompt(text: str) -> bool:
    """普通助手只整理了提示词 / 脚本（常追问要不要再优化、补负面提示词），没有拒绝生成。

    2026-12-04 acc156：这类回复后明确要求「不要提示词，直接生成视频」，豆包会转去出片。
    自称不能生成视频、要求付费或升级的回复不算，照原规则结束。
    """
    value = _compact(text)
    if re.search(_REFUSES_VIDEO, value) or re.search(r"升级|开通|会员|付费|购买|套餐", value):
        return False
    # 问「要我直接发起 / 现在就出片吗」的是在等确认，交给确认规则和 AI，不在这里催
    if wants_creation_confirmation(text) or re.search(_OFFERS_LAUNCH, value):
        return False
    return bool(re.search(r"提示词|prompt|脚本|分镜", value, re.I))


def _fast_plain_reply(message, *, pushed, ratio, duration, attachments):
    """普通助手只给文字时，在原会话提示一次，再用一次网页短确认请求接管。"""
    text = message["text"]
    value = _compact(text)
    if (message["buttons"] or message["tools"] or message["resCode"] or message["usage_model"]
            or message["payment_block"] or message["consent_block"]
            or looks_like_paid_prompt(text) or doubao_video.extra_consent(value)
            or re.search(r"升级|套餐|降档|降级", value)
            or re.search(r"请(?:你|您)?(?:重新|补充|再次|先)?上传|缺少素材", value)):
        raise UpstreamReplyError("创作权限未确认", "普通助手未提供可核实的 Fast 创作回执，未确认或重提",
                                 generation_started=False, allow_account_retry=False)
    if pushed and "提交给视频创作智能体" in value and "image_to_video" in value:
        # 普通助手的执行承诺只能请求接管，不能据此认定受理。
        if doubao_video.matches_plain_handoff(message, duration=duration, ratio=ratio, attachments=attachments):
            return CONFIRM_REPLY
        raise UpstreamReplyError("创作未确认", "普通助手的图生视频参数未核实，未确认或重提",
                                 generation_started=False, allow_account_retry=False)
    if wants_creation_confirmation(text):
        return CONFIRM_REPLY
    if pushed:
        # 原会话中也有「已提交」的纯文字承诺。真正的工具、用量、委派及成片在外层优先处理。
        if (plain_skill_handoff_candidate(text, fast=True)
                or (doubao_video.FAST in doubao_video.stated_models(text)
                    and re.search(r"(?:已|现在|现已|直接).{0,12}提交.{0,18}(?:生成|渲染)", value))):
            return CONFIRM_REPLY
        raise UpstreamReplyError("创作未确认", "普通助手仍在回复文字，未取得创作回执，未重复提交",
                                 generation_started=False, allow_account_retry=False)
    return dola_responder.direct_video_reply(ratio, duration, attachments)


def ends_with_question(text: str) -> bool:
    return bool(re.search(r"[?？吗呢][\s*）)」”]*$", (text or "").strip()))


def creation_reference_error(messages: list[dict], has_images: bool, *, redact=False) -> str:
    if not has_images:
        return ""
    for message in reversed(messages):
        if message.get("bot") and message.get("finished") and (reason := reference_failure(message.get("text") or "")):
            # 先脱敏再截尾，避免截掉敏感字段名后把对应值写入报错。
            return doubao_plan.review_text(message["text"])[-1200:] if redact else reason
    return ""


def _iter_raw_messages(chain: Any) -> list[dict]:
    """主会话与线程可复用消息 ID。原始证据全部保留，交付时才按 VID 去重。"""
    found = []

    def walk(obj):
        if isinstance(obj, dict):
            if "index_in_conv" in obj and "message_id" in obj and isinstance(obj.get("content_block"), list):
                found.append(obj)
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    walk(chain)
    return found


def _uploaded_sequence(chain: Any, *, include_missing=False) -> list[str]:
    """只有主线程单条用户消息能证明原图集合；不同消息不能拼成一份完整提交。"""
    batches = []
    for raw in _iter_raw_messages(chain):
        if (str(raw.get("user_type")) != "1" or str(raw.get("thread_id") or "") not in ("", "0")
                or not doubao_receipts.complete_message(raw)):
            continue
        uris = []
        for block in raw.get("content_block") or []:
            if not isinstance(block, dict):
                continue
            attachments = ((block.get("content") or {}).get("attachment_block") or {}).get("attachments") or []
            for att in attachments:
                image = att.get("image") if isinstance(att, dict) else None
                value = image.get("uri") if isinstance(image, dict) else None
                uri = value.strip() if isinstance(value, str) else ""
                uris.append(uri)
        if uris:
            batches.append(uris)
    if len(batches) != 1:
        # 仅记录疑似回显的条目数，显式保留证据不完整，不能退化为无回显。
        return [""] * sum(map(len, batches)) if include_missing else []
    return batches[0] if include_missing or all(batches[0]) else []


def uploaded_reference_uris(chain: Any) -> set[str]:
    """从会话的用户附件消息中提取本次实际上传的参考图 URI。"""
    return set(_uploaded_sequence(chain))


def reference_substitution_error(chain: Any, vid: str, uploaded_uris=None, *, has_images=False) -> str:
    """按指定成片核对原始上传与实际绑定，主会话、子线程各自保留证据。"""
    expected = set(uploaded_uris or ()) or uploaded_reference_uris(chain)
    if not vid or not (expected or has_images):
        return ""
    receipt = doubao_receipts.Receipt()
    receipt.expect(expected, len(expected) or 1)
    receipt.observe(_iter_raw_messages(chain), [], False, vid)
    return receipt.error()


_REVIEW_REASONS = {
    "generation": "纯文字视频生成方案通过核对",
    "awaiting_ai": "基础参数已核实，等待 AI 核对首轮方案",
    "authorization": "涉及素材授权或权益声明，需人工核对",
    "payment": "要求确认使用付费额度或涉及独立交易，未代答",
    "downgrade": "包含降档选项，未代答",
    "unknown_card": "无法核实按钮或非文字内容，未代答",
    "sensitive": "涉及验证或敏感信息，未代答",
    "conflict": "存在否定、附加条件或参数冲突",
    "execution_signal": "已出现提交或执行信号，仅续查原会话",
    "reference_conflict": "原图数量、顺序或用途存在冲突",
    "rate_limited": "上游返回请求受限",
    "quota_exhausted": "上游明确回复生成额度已耗尽",
    "intervening_reply": "原会话已有其他回复",
    "parameters": "原始请求的能力回显不符",
    "refusal_or_error": "上游拒绝或返回错误",
    "stale": "确认前原会话发生变化，已取消确认",
}


def _review(trial, message, kind, reason=""):
    # 已阻断的原因和当时的回执一起固定，后续干净快照不能把它改成可确认。
    if trial.get("review", {}).get("blocked"):
        return
    display = message.get("general_display")
    if kind == "generation":
        kind = "generation" if trial.get("first_verdict") == "confirm" else "awaiting_ai"
        if kind == "generation":
            reason = dola_responder.FIRST_REASONS["confirm"]
    trial["review"] = dict(kind=kind, reason=reason or _REVIEW_REASONS.get(kind, "无法核实生成方案"),
                           display=display or ("button" if message["buttons"] else
                                               "other" if message["other_block"] else "text"),
                           blocked=bool(trial.get("confirmation_block")), index=message["index"],
                           text_only=message["text_only"] and not message["other_block"],
                           finished=message["finished"] and message["confirmed_finish"],
                           text=doubao_plan.review_text(message["text"]))


def _review_first_offer(responder, receipt, turn, on_poll):
    """只审核当前完整快照。二读、恢复和其余轮次不会在这里发起新判断。"""
    trial = receipt.trial
    if (trial.get("confirmation_block") or trial.get("first_review_at") or trial.get("intent_at")
            or receipt.tools or receipt.models or receipt.has_video or receipt.unreadable
            or trial.get("echo_order") != "same" or trial.get("echo_count") != receipt.count):
        raise UpstreamReplyError("创作参数未确认", "首轮回执存在冲突或原图不全，未确认或重提",
                                 generation_started=False, allow_account_retry=False)
    _emit_note_text(on_poll, "豆包：AI 正在核对首轮方案、逐图用途和启动意图")
    trial["first_review_at"] = time.time()
    verdict, images = asyncio.run(responder.review_offer(turn["text"]))
    if not dola_responder.enabled():
        verdict, images = "disabled", []
    _record_first_review(receipt, turn, on_poll, verdict, images)


def _record_first_review(receipt, turn, on_poll, verdict, images):
    trial = receipt.trial
    trial["first_verdict"] = verdict
    reason = dola_responder.FIRST_REASONS[verdict]
    if images:
        trial["first_issue_images"] = images
        reason += "（" + "、".join(f"图{i}" for i in images) + "）"
    if verdict != "confirm":
        trial["confirmation_block"] = "first_review"
    _review(trial, turn, "generation" if verdict == "confirm" else "unverified", reason)
    receipt.report = {**receipt.report, "trial": dict(trial)}
    _notify_receipt(receipt, on_poll)
    if verdict != "confirm":
        raise OfferReviewError(reason)


def _remember_trial_blocks(receipt, msgs):
    """短快照可能只剩最后一轮方案。任何一次读到的阻断证据都不能被它覆盖。"""
    trial = receipt.trial
    if not trial or trial.get("intent_at"):
        return
    first_bot = min((m["index"] for m in msgs if m["bot"]), default=None)
    dplus = trial["strategy"] == "dialogue_specs"
    v3 = dplus and trial.get("version") == 3
    for m in msgs:
        if not m["bot"]:
            if first_bot is not None and m["index"] >= first_bot:
                trial.setdefault("confirmation_block", "intervening_reply")
            if not doubao_plan.ability_matches(m["chat_ability"], trial["strategy"], receipt.duration, receipt.ratio):
                trial.setdefault("confirmation_block", "parameters")
            continue
        preflight = dplus and m["resCode"] == doubao_plan.CREATION_PREFLIGHT
        proposal = doubao_plan.checklist_for_review(m, receipt.duration) if v3 else m
        text = proposal["text"]
        kind = doubao_plan.safety_kind(proposal) if v3 else ""
        if not kind and looks_like_paid_prompt(m["text"], m["buttons"]):
            kind = "payment"
        issue = ""
        if m["resCode"] in THROTTLE_CODES:
            trial["confirmation_block"] = "rate_limited"
            trial["limit_code"] = m["resCode"]
        elif v3 and m["confirmed_finish"] and _standalone_quota_refusal(m):
            trial.setdefault("confirmation_block", "quota_exhausted")
        elif v3 and doubao_plan.generation_declined(text):
            trial.setdefault("confirmation_block", "refusal_or_error")
        elif kind in ("execution_signal", "conflict"):
            trial.setdefault("confirmation_block", kind)
        elif kind and kind != "unknown_card":
            trial.setdefault("confirmation_block", "permission_or_payment")
        elif (m["buttons"] or m["payment_block"] or m["consent_block"]
              or (not v3 and doubao_video.extra_consent(_compact(text)))
              or (dplus and not v3 and doubao_video.sensitive_preflight(text))):
            trial.setdefault("confirmation_block", "permission_or_payment")
        elif (m["resCode"] not in ("", "0") and not preflight) or reply_failure(text) or material_refusal(text):
            trial.setdefault("confirmation_block", "refusal_or_error")
        elif (m["tools"] or m["usage_model"] or _creation_accepted(m) or doubao_plan.submitted_text(text)
              or (dplus and doubao_plan.execution_notice(text))):
            trial.setdefault("confirmation_block", "execution_signal")
        elif kind == "unknown_card" and (m["finished"] or m["other_block"]):
            trial.setdefault("confirmation_block", "permission_or_payment")
        elif (doubao_plan.conflicting_text(text) or (v3 and doubao_video.conflicting_specs(text))
              or not doubao_plan.ability_matches(m["chat_ability"], trial["strategy"], receipt.duration, receipt.ratio)
              or confirm_mismatch(text, duration=receipt.duration, model_display=doubao_video.FAST, ratio=receipt.ratio)):
            trial.setdefault("confirmation_block", "conflict")
        elif v3 or m["finished"]:
            try:
                doubao_receipts.guard_offer(text, receipt.count)
            except UpstreamReplyError:
                trial.setdefault("confirmation_block", "reference_conflict")
            if (preflight or v3) and m["finished"] and (not v3 or m["confirmed_finish"]):
                issue = doubao_plan.offer_issue(m, trial["strategy"], receipt.duration, receipt.ratio,
                                                receipt.count, trial.get("version"))
                if preflight and issue:
                    trial.setdefault("confirmation_block", "unverified_preflight")
        if v3:
            block = trial.get("confirmation_block")
            if block == "permission_or_payment":
                _review(trial, m, kind or "unknown_card")
            elif block:
                _review(trial, m, block, issue if block == "unverified_preflight" else "")
            elif m["finished"] and m["confirmed_finish"]:
                _review(trial, m, "unverified" if issue else "generation", issue)


def _report_receipt(watch, chain, msgs, vid="", on_poll=None):
    receipt = watch.receipt
    receipt.confirmed = watch.confirmed
    # 曾出现过的执行线索即使从下次快照消失，也必须否决直提未受理结论。
    if not receipt.trial and receipt.count:
        section = msgs[-1]["section"] if msgs else ""
        if (watch.active or watch.execution_seen or watch.usage_models or vid
                or any(m["bot"] and (m["tools"] or m["usage_model"] or m["generating"] or
                       ((not section or m["section"] in ("", section)) and
                        (_creation_accepted(m) or doubao_plan.execution_notice(m["text"])
                         or doubao_plan.submitted_text(m["text"])))) for m in msgs)):
            receipt.direct_activity = True
    # 子线程可重复主消息，不把它的用户附件拼入主会话，也不靠成片列表推断上传顺序。
    primary = chain[0] if watch.active and isinstance(chain, list) and chain else chain
    receipt.observe_echo(_uploaded_sequence(primary, include_missing=True))
    _remember_trial_blocks(receipt, msgs)
    report = receipt.observe(_iter_raw_messages(chain), msgs, watch.active, vid)
    video_trace.snapshot("会话回执", msgs, report, creator_reply=doubao_handoff.creator_reply(receipt))
    _notify_receipt(receipt, on_poll)
    return report


def _notify_receipt(receipt, on_poll):
    report = receipt.report
    if on_poll and report and report != receipt.previous:
        try:
            on_poll(time.time(), doubao_receipt=report)
            receipt.previous = report
        except TypeError:
            # 旧调用者的 on_poll 只接受进度文字。
            pass
        except Exception as exc:
            log.warning("豆包回执记录失败 (%s)", type(exc).__name__)


def video_ratio_error(video_model: str, ratio: str | None) -> str:
    if not ratio or not re.fullmatch(r"\d{1,2}:\d{1,2}", ratio):
        return ""
    try:
        from dola_pool.media import video_link
        meta = video_link.meta_from_model(video_model, None, None, ratio)
        width, height = meta.get("video_width"), meta.get("video_height")
        left, right = map(int, ratio.split(":"))
        if width and height and right and abs(width / height - left / right) > (left / right) * .02:
            return f"实际视频为 {width}×{height}，画幅与请求 {ratio} 不符，已保留成片，未补做"
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    return ""


def looks_like_plan_unavailable(text: str) -> bool:
    c = _compact(text)
    return bool(re.search(r"(?:套餐|订阅|权益).{0,20}(?:不可|不能|不支持|无法).{0,12}(?:创作|生成视频|视频生成)", c))


def wants_authorization(message: dict) -> bool:
    """停在素材/肖像授权确认卡上：只认按钮 scene，不从文案推断。"""
    return any(str((b or {}).get("scene")) == AUTH_SCENE for b in message.get("buttons") or [])


def authorization_request(messages: list[dict], card: dict) -> tuple[str, str, dict | None]:
    """授权卡的「确认生成」按钮 → (原请求文字, creation_btn_rely_info, 原请求的 chat_ability)。

    网页点这个按钮（command=SendInvisibleMsg）不是发一句话，而是把卡片指向的原请求
    （creation_btn_rely_info.raw_req_msg_id）连同它的 chat_ability 以隐藏消息重发一次，
    并在请求 ext 里带上按钮的 creation_btn_rely_info。拿不到按钮凭据或原请求时返回空串。
    """
    button = next((b for b in card.get("buttons") or [] if str((b or {}).get("scene")) == AUTH_SCENE), None)
    rely = ((button or {}).get("extra") or {}).get("creation_btn_rely_info")
    if not isinstance(rely, str) or not rely:
        return "", "", None
    try:
        raw_id = str(json.loads(rely).get("raw_req_msg_id_str") or "")
    except (TypeError, ValueError, AttributeError):
        return "", "", None
    source = next((m for m in messages if not m["bot"] and raw_id and m.get("message_id") == raw_id), None)
    if not source or not source["text"]:
        return "", "", None
    try:
        ability = json.loads(source.get("chat_ability") or "")
    except (TypeError, ValueError):
        ability = None
    return source["text"], rely, ability if isinstance(ability, dict) and ability.get("ability_param") else None


def _submitted(text: str) -> bool:
    # 已提交后的提醒、通知订阅不需要再回复。套餐拒绝仍优先于文字回执。
    return "视频生成已提交" in _compact(text) and not looks_like_plan_unavailable(text)


def looks_like_accepted(text: str) -> bool:
    if _submitted(text):
        return True
    if looks_like_plan_unavailable(text) or doubao_video.awaiting_confirmation(text):
        return False
    c = _compact(text)
    return any(k in c for k in ("本次生成将消耗", "将消耗付费额度，并", "视频生成好后",
                                "我会主动发送给你", "本次使用Seedance"))


def _creation_accepted(message: dict) -> bool:
    if message["generating"] or _submitted(message["text"]):
        return True
    if any(tool["status"] in (1, 2, 3, 4) for tool in message.get("tools", [])):
        return True
    if doubao_video.awaiting_confirmation(message["text"], message["buttons"]):
        return False
    if message.get("usage_model"):
        return True
    return not plain_chat_reply(message) and looks_like_accepted(message["text"])


QUOTA_EXHAUSTED_MARKERS = (
    "额度已用完", "额度不足", "次数已用完", "今日已达上限",
)


def looks_like_quota_exhausted(text: str) -> bool:
    c = _compact(text)
    if looks_like_paid_prompt(text) or looks_like_accepted(text):
        return False
    for clause in re.split(r"[。！？!?\n；;]", c):
        for marker in QUOTA_EXHAUSTED_MARKERS:
            before, found, after = clause.partition(marker)
            if not found:
                continue
            if re.search(r"并非|并不是|不是|并无|并未|没有|未出现|不代表|无法确认|不确定|可能|如果|若|假如|倘若|是否", before):
                continue
            if after.startswith(("时", "的话", "怎么办", "吗", "是否", "的情况下")):
                continue
            return True
    return False


# ---------------------------------------------------------------- 上游接口

def _keep_reply_text(dp, text: str):
    """视频模式会把文字改写成「生成视频：…，比例，时长」；确认只发原话（输入框原文也是原话）。"""
    def hook(payload):
        for message in payload.get("messages") or []:
            for block in message.get("content_block") or []:
                text_block = (block.get("content") or {}).get("text_block")
                if isinstance(text_block, dict):
                    text_block["text"] = text
        ability = payload.get("chat_ability")
        if isinstance(ability, dict) and ability.get("ability_param"):
            param = json.loads(ability["ability_param"])
            if isinstance(param.get("input_box_content"), dict):
                param["input_box_content"]["user_input_content"] = text
            ability["ability_param"] = dp.compact_json(param)
    return hook


# 网页输入框里的普通回话（2026-10-18 网页抓包 2-image.har 的「确认」）带的会话参数
_WEB_GENERAL_TASK = {"runtime_type": 0, "agent_task_param": {}, "project_id": "", "server_do_compare": True}


def _web_followup(dp):
    """会话里的回话照网页输入框发：纯文字，不带 chat_ability、不带附件，option/ext 带 agent_mode=2。

    视频创作智能体接着用首条消息里的参考图。2026-11-27 / 11-30 实测：带 chat_ability 的「确认生成」
    被当成一次新的创作提交，只看这一轮的附件——不带图回「未检测到可用的"图1"素材」，带图则跳过原确认重新提交。
    同一天手动网页回的「确认生成」回读没有 ability_type，正常出片。
    """
    def hook(payload):
        payload.pop("chat_ability", None)
        option = payload.setdefault("option", {})
        option.pop("conversation_mode", None)
        option.update({
            "collect_id": "", "agent_mode": 2, "is_from_click_softlink": False,
            "support_lazy_fetch_stream": True, "is_old_user": True,
            "general_task_param": dict(_WEB_GENERAL_TASK),
            "model_config": {"model_item_key": "0", "model_extra_params": {}, "reasoning_effort": 5},
            "aggregate_params": {"mention_skill_list": "[]", "mention_plugin_list": "[]", "mention_ext": "[{}]",
                                 "conversation_mode": "", "mode_id": "1", "model_item_key": "0",
                                 "agent_mode": "2", "reasoning_effort": "5", "provider_id": ""},
        })
        ext = payload.setdefault("ext", {})
        ext.pop("sub_conv_firstmet_type", None)
        ext.update({"agent_mode": "2", "use_deep_think": "0",
                    "general_task_param": dp.compact_json(_WEB_GENERAL_TASK),
                    "collection_id": "", "is_finish": "1", "commerce_credit_config_enable": "0"})
    return hook


def _hidden_resend(base, *, ability: dict | None, extra_ext: dict):
    """按钮式确认：消息设为隐藏（MessageStatus_INVISIBLE=1），沿用原请求的 chat_ability，ext 带按钮凭据。"""
    def hook(payload):
        if base:
            base(payload)
        for message in payload.get("messages") or []:
            message["message_status"] = 1
        if ability:
            payload["chat_ability"] = dict(ability)
        payload.setdefault("ext", {}).update(extra_ext)
    return hook


def throttle_signal(code, message):
    """仅识别明确的上游限流，排除笼统的服务繁忙、稍后重试。"""
    if str(code) in THROTTLE_CODES:
        return str(code)
    text = str(message or "").strip()
    if match := re.search(r"(?<!\d)(71002200[24])(?!\d)|\bHTTP\s+(429)\b", text, re.I):
        return match[1] or match[2]
    # Dola 的 status=rate_limited 也用于余额不足的报价，不能单凭该状态停调。
    if re.search(r"\b(?:rate limited|rate limit exceeded|too many requests)\b"
                 r"|(?:请求|访问)(?:过于|太)?频繁|上游限流", text, re.I):
        return "rate limited"


def _submission_throttle(result):
    """只看上游错误字段。错误帧可能不带描述，也可能被后续帧覆盖。"""
    found = throttle_signal(getattr(result, "error_code", ""), getattr(result, "error", ""))
    for event in getattr(result, "events", None) or []:
        data = event.get("data") if isinstance(event, dict) else None
        if isinstance(data, dict) and found not in THROTTLE_CODES:
            found = throttle_signal(data.get("error_code"), data.get("error_msg")) or found
    return found


def _submit_throttle(code, *, established=False):
    """初次提交被限流。已有会话时保留只读恢复，不把提交码写成确认回复码。"""
    code = str(code) if str(code) in THROTTLE_CODES else ""
    kind = "HTTP 429" if code == "429" else code or "rate limited"
    if established:
        exc = TimeoutError(f"豆包提交受限（{kind}），只读核对原会话，未重复提交")
    else:
        exc = UpstreamReplyError("提交受限", f"豆包拒绝本次提交（{kind}），未重发或换号",
                                 generation_started=False, allow_account_retry=False)
    exc.reply_throttled = True
    exc.failure_code = code or None
    return exc


def _reply_failure(code, *, limited=False):
    """业务异常只带数字错误码，管理端诊断另存脱敏消息。"""
    diagnostic = upstream_error.normalize({"reply_error_code": code})
    code = diagnostic.get("reply_error_code")
    if limited or code in THROTTLE_CODES:
        kind = "HTTP 429" if code == "429" else code or "rate limited"
        exc = UpstreamReplyError("确认请求受限", f"豆包拒绝本次回复（{kind}），未重发或换号",
                                 generation_started=False, allow_account_retry=False)
        exc.reply_throttled = True
    else:
        detail = f"（错误码 {code}）" if code else ""
        exc = TimeoutError(f"豆包确认回复未取得有效回执{detail}，保留原会话核对，未重复提交")
    if code:
        exc.failure_code = code
    return upstream_error.attach(exc, diagnostic)


def _reply(dp, session, ctx, headers, conversation_id: str, text: str = CONFIRM_REPLY, *, expected_turn: dict,
           delegation: doubao_threads.Delegation,
           on_poll=None, plan_strategy=None, expected_pair=None,
           model: str = "", duration: int = 5, ratio: str | None = None,
           button_ext: dict | None = None, ability: dict | None = None, images: list | None = None):
    """在会话里回一句话。

    确认、付费确认和 AI 代答都照网页输入框发（见 _web_followup）：纯文字，不带技能和附件。
    按钮式确认（button_ext）重发原请求：沿用原 chat_ability，images 是本任务的参考图。
    model / duration / ratio 只用于按钮式确认。
    """
    try:
        chain = dp.fetch_single_chain(session, ctx, conversation_id)
    except Exception as exc:
        video_trace.record("确认前读链失败", exception=type(exc).__name__)
        raise TimeoutError(f"豆包确认前读取原会话失败（{type(exc).__name__}），保留原会话核对，未重复提交") from None
    # 等待 AI 或二次读链期间可能已经受理、拒稿或收到新参数，不能拿旧确认去答新问题。
    if _wrong_conversation(chain, conversation_id):
        raise UpstreamReplyError("创作参数未确认", "回复前读取的会话标识不符，未确认或重提",
                                 generation_started=None, allow_account_retry=False)
    delegation.observe(chain)
    current = _messages(chain)
    _observe_video_receipts(delegation, current)
    trial = delegation.receipt.trial
    if (plan_strategy and trial.get("version") == 3 and not trial.get("intent_at")
            and (_uploaded_sequence(chain) != delegation.receipt.upload_order
                 or sum(m["references"] for m in current if not m["bot"]) != delegation.receipt.count)):
        trial.setdefault("confirmation_block", "reference_conflict")
    _report_receipt(delegation, chain, current, on_poll=on_poll if trial.get("version") == 3 else None)
    if expected_pair and not plan_strategy:
        if any(row["vids"] or _creation_accepted(row) for row in current if row["bot"]):
            delegation.execution_seen = True
            video_trace.record("确认前已有执行信号", read_only=True)
            return False
        if delegation.read_only:
            return False
        # 明确确认会引用首轮原图及分镜。不可在重读时退回短确认，或把旧方案套给新一轮。
        if (current != expected_pair or len(_iter_raw_messages(chain)) != len(current)
                or dp.find_latest_section_id(chain) != expected_turn["section"]
                or dp.find_latest_message_index(chain) != expected_turn["index"]
                or _uploaded_sequence(chain) != delegation.receipt.upload_order):
            video_trace.record("创作确认已取消", status="stale_creator_offer", read_only=True)
            raise TimeoutError("确认前首轮消息、原图或会话位置变化，取消原方案确认，只读核对原会话")
        video_trace.record("创作确认已核对", status="creator_specs", offer=expected_turn["index"],
                           refs=delegation.receipt.count)
    if (delegation.read_only or not current or current[-1] != expected_turn or final_failure(current)
            or (expected_pair and (expected_pair != current or len(_iter_raw_messages(chain)) != len(expected_pair)))
            or any(row["vids"] or _creation_accepted(row) for row in current if row["bot"])):
        if plan_strategy:
            if trial.get("version") == 3 and not trial.get("intent_at"):
                block = trial.setdefault("confirmation_block", "stale")
                _review(trial, current[-1] if current and current[-1]["bot"] else expected_turn, block)
                delegation.receipt.report = {**delegation.receipt.report, "trial": dict(trial)}
            _notify_receipt(delegation.receipt, on_poll)
            raise TimeoutError("确认前会话状态变化，取消旧确认，只读核对原会话")
        return False
    confirm_plan = plan_strategy or (text == CONFIRM_REPLY and expected_turn["agent_name"] == "Agent-GeneralTask")
    if confirm_plan and any(str(raw.get("thread_id") or "") not in ("", "0") for raw in _iter_raw_messages(chain)):
        raise UpstreamReplyError("创作参数未确认", "确认方案与原会话不符，未确认或重提",
                                 generation_started=False, allow_account_retry=False)
    if model == doubao_video.FAST_ABILITY:
        if delegation.receipt.count and (delegation.receipt.search or delegation.receipt.input_conflict):
            raise UpstreamReplyError("参考图不可用", "发现搜图或原图回显不符，已停止确认和重提",
                                     generation_started=False, allow_account_retry=False)
        doubao_receipts.guard_offer(expected_turn["text"], delegation.receipt.count)
        for msg in current:
            selected = doubao_video.ability_model(msg["chat_ability"])
            if not msg["bot"] and selected and selected != model:
                raise UpstreamReplyError("参数不符", "原会话回显的输入模型与 Fast 不符，停止回复",
                                         generation_started=False, allow_account_retry=False)
            if (not msg["bot"] and confirm_plan and not (
                    doubao_plan.ability_matches(msg["chat_ability"], plan_strategy, duration, ratio)
                    if plan_strategy else doubao_video.fast_ability_matches(msg["chat_ability"], duration, ratio))):
                raise UpstreamReplyError("参数不符", "原会话回显的创作参数与 Fast 请求不符，未确认",
                                         generation_started=False, allow_account_retry=False)
    if button_ext:
        if ability:
            skill = bool(model)
            hook = _hidden_resend(_keep_reply_text(dp, text) if model else None, ability=ability, extra_ext=button_ext)
        else:
            # 卡片指向普通回话（如 _web_followup 发出的「确认生成」，原消息无 chat_ability）时，
            # 照原消息以隐藏 _web_followup + creation_btn_rely_info 重发：不凭空构造 ability_type=17，
            # 也不重复附带隐藏参考图消息，避免触发二次参数确认导致豆包丢弃原图改走 image_search。
            skill, images = False, []
            hook = _hidden_resend(_web_followup(dp), ability=None, extra_ext=button_ext)
    else:
        skill, images, hook = False, [], _web_followup(dp)
    if plan_strategy:
        receipt = delegation.receipt
        if (_uploaded_sequence(chain) != receipt.upload_order
                or sum(m["references"] for m in current if not m["bot"]) != receipt.count):
            raise UpstreamReplyError("参考图不可用", "回显原图数量或顺序不符，未确认或重提",
                                     generation_started=False, allow_account_retry=False)
        block = receipt.trial.get("confirmation_block")
        if block == "rate_limited":
            raise _submit_throttle(receipt.trial["limit_code"])
        if block == "execution_signal":
            raise TimeoutError("原会话已出现提交或执行信号，未再次确认，只读核对原会话")
        if (block or not on_poll or receipt.trial.get("intent_at") or receipt.tools or receipt.models
                or (receipt.trial.get("version") == 3 and (
                    receipt.trial.get("first_verdict") != "confirm" or not expected_pair or receipt.unreadable))
                or not doubao_plan.matches_offer(expected_turn, plan_strategy, duration, ratio, receipt.count,
                                                 receipt.trial.get("version"))):
            raise UpstreamReplyError("创作参数未确认", "原会话存在冲突或无法记录确认，未回复或重提",
                                     generation_started=False, allow_account_retry=False)
        if receipt.trial.get("version") == 3 and not dola_responder.enabled():
            _record_first_review(receipt, expected_turn, on_poll, "disabled", [])
        if plan_strategy in doubao_plan.DIALOGUE:
            hook = doubao_plan.dialogue_payload
        # 先持久化意图。收到同一会话的成功回执之前，不能给出 confirmed 交付凭据。
        receipt.trial.update(intent_at=time.time(), offer_index=expected_turn["index"],
                             offer_role=expected_turn["agent_name"])
        receipt.report = {**receipt.report, "trial": dict(receipt.trial)}
        # 意图只经这一次同步写入。若写入失败，异常处理的普通进度通知也不能补写成已发。
        receipt.previous = receipt.report
        on_poll(time.time(), doubao_receipt=receipt.report)
    elif confirm_plan:
        # 即便请求超时也可能已被上游收到。此后仅保留原会话查询，绝不再次确认。
        delegation.confirmed = True
        delegation.receipt.report = {**delegation.receipt.report, "confirmed": True}
        _notify_receipt(delegation.receipt, on_poll)
    result = _post_reply(dp, session, ctx, headers, conversation_id, chain, text, on_poll, hook,
                         skill=skill, images=images, duration=duration, model=model, ratio=ratio)
    if plan_strategy:
        # submit_result_from_events 在没有 SSE_ACK 时也会回填请求会话号。
        if not doubao_plan.acknowledged(getattr(result, "events", None), conversation_id):
            raise _reply_failure(None)
        delegation.confirmed = True
        receipt.trial["reply_ack_at"] = time.time()
        receipt.report = {**receipt.report, "trial": dict(receipt.trial), "confirmed": True}
        _notify_receipt(receipt, on_poll)
    return True


def _post_reply(dp, session, ctx, headers, conversation_id, chain, text, on_poll, hook, *,
                skill=False, images=None, duration=5, model="", ratio=None, stage="视频确认"):
    try:
        with _timed_request("回复请求", on_poll):
            result = request_audit.submit(stage, dp,
                session, ctx, headers, images=list(images or []), audios=[], prompt=text, duration=duration if skill else 5,
                model=model if skill else "", ratio=ratio if skill else None, timeout_sec=180, video_ability=skill,
                conversation_id=conversation_id, section_id=dp.find_latest_section_id(chain) or "",
                last_message_index=dp.find_latest_message_index(chain), payload_hook=hook)
    except Exception as exc:
        status = re.match(r"chat/completion HTTP (\d{3})\b", str(exc))
        raise _reply_failure(status[1] if status else None) from None
    code = getattr(result, "error_code", "")
    error = getattr(result, "error", "")
    if limited := _submission_throttle(result):
        raise _reply_failure(limited, limited=True)
    if error or (code and str(code) != "0"):
        raise _reply_failure(code)
    if not result or str(getattr(result, "conversation_id", "")) != str(conversation_id):
        raise _reply_failure(None)
    return result


def _confirm_clarification(dp, session, ctx, headers, conversation_id, chain, receipt, index, on_poll):
    """只在首次执行线程内，原会话二读一致并原子占用唯一补充确认机会后回复。"""
    now = time.time()
    if not dola_responder.enabled():
        raise DoubaoReadTimeout("AI 代答已关闭，未补充确认，仅查询原会话")
    trial = {**receipt.trial, "followup_intent_at": now, "followup_index": index}
    report = {**receipt.report, "trial": trial}
    try:
        if on_poll(now, doubao_receipt=report, doubao_followup=True) is not True:
            raise RuntimeError("未取得发送许可")
    except Exception:
        raise DoubaoReadTimeout("补充确认意图未能核实，未发送，仅查询原会话") from None
    receipt.trial = dict(trial)  # 后续状态不能改写上次已通知的快照
    receipt.report = receipt.previous = report
    try:
        result = _post_reply(dp, session, ctx, headers, conversation_id, chain, CONFIRM_REPLY,
                             on_poll, doubao_plan.dialogue_payload, stage="补充确认")
        if not doubao_plan.acknowledged(getattr(result, "events", None), conversation_id):
            raise _reply_failure(None)
    except Exception as exc:
        # 网络错误、限流或回执缺失都不能证明这句话没有送达。
        error = DoubaoReadTimeout("补充确认结果待核对，仅查询原会话，未重复发送")
        for key in ("failure_code", "reply_throttled", "upstream_error"):
            if hasattr(exc, key):
                setattr(error, key, getattr(exc, key))
        raise error from None
    receipt.note_handoff("followup_ack_at", time.time())
    _notify_receipt(receipt, on_poll)
    _emit_note_text(on_poll, "豆包：补充确认已送达，等待原会话执行凭据")


def _confirm_authorization(send, msgs: list[dict], card: dict, *, authorized: bool,
                           model: str, duration: int, ratio: str | None, images: list):
    """素材授权确认卡：按网页点「确认生成」的方式确认一次。确认不了或再次出现时在生成前结束，不换号重提。

    网页按钮重发时带上卡片所指消息里的附件。网页上图和文字在同一条消息里，卡片指回它，图就跟着重发；
    号池的图单独一条，卡片常指向后来回的「确认生成」（不带图）。只重发文字时豆包会回「需要你上传图1」
    （2026-11-27 acc154 实测），所以这里带上本任务已上传的参考图，效果与网页图文同条一致。
    """
    text = card["text"]
    if not config.DOUBAO_CONFIRM_MATERIAL_AUTH:
        why = "未开启自动确认（DOUBAO_CONFIRM_MATERIAL_AUTH=0）"
    elif authorized:
        why = "已确认过一次，豆包再次要求确认，未重复确认"
    else:
        request, rely, ability = authorization_request(msgs, card)
        if request:
            if ability:
                try:
                    params = json.loads(ability["ability_param"])
                except (ValueError, TypeError, KeyError):
                    params = None
                if (not isinstance(params, dict) or params.get("model", model) != model
                        or (model == doubao_video.FAST_ABILITY and params.get("model") != model)
                        or str(params.get("duration", duration)) != str(duration)
                        or (ratio and ratio != "auto" and params.get("ratio", ratio) != ratio)):
                    raise UpstreamReplyError("参数不符", "授权卡指向的创作参数与原请求不一致，未确认",
                                             generation_started=False, allow_account_retry=False)
            return send(card, request, button_ext={"creation_btn_rely_info": rely}, ability=ability, images=images)
        why = "卡片缺少确认凭据，无法按按钮方式确认"
    request_audit.note_confirmation_guard("consent_card")
    raise UpstreamReplyError(
        "素材授权待确认", f"豆包要求确认参考图素材（含人物肖像）已获授权后才开始生成；尚未生成，{why}。上游原文：{text[:800]}",
        generation_started=False, allow_account_retry=False)


def nowatermark_url(dp, session, ctx, vid: str) -> tuple[str, float | None]:
    """官方无水印下载地址（网页「下载」按钮用的同一个接口）。"""
    resource = nowatermark_resource(dp, session, ctx, vid)
    return resource["url"], resource["duration"]


_ORIG_NOWATERMARK_URL = nowatermark_url


def nowatermark_resource(dp, session, ctx, vid: str) -> dict:
    """调用官方下载接口并返回 URL、时长与原始条目信息（不执行任何解密或改写）。"""
    from dola_pool.media import video_link
    data = dp.dola_api_post_json(session, ctx, "/creativity/resource/get_without_watermark",
                                 {"vid": [vid]}, label="get_without_watermark",
                                 referer=f"{dp.BASE}/chat/")
    info = (((data.get("data") or {}).get("download_video") or {}).get(vid) or {})
    if not isinstance(info, dict):
        info = {}
    mismatch = video_link.info_vid_mismatch(info, vid)
    if mismatch:
        return {
            "url": "", "duration": None, "info": info, "vid_mismatch": mismatch,
            "error": f"官方下载接口内部视频标识（{mismatch}）与请求（{vid}）不一致",
        }
    url = str(info.get("download_url") or "")
    try:
        seconds = float(info.get("duration")) if info.get("duration") is not None else None
    except (TypeError, ValueError):
        seconds = None
    return {"url": url, "duration": seconds, "info": info}


def _official_resource(dp, session, ctx, vid: str) -> dict:
    if nowatermark_url is not _ORIG_NOWATERMARK_URL:
        url, seconds = nowatermark_url(dp, session, ctx, vid)
        return {"url": url, "duration": seconds, "info": None}
    return nowatermark_resource(dp, session, ctx, vid)


def refresh_download_source(state_file, proxy: str, vid: str, *,
                            require_unwatermarked: bool = False,
                            account_setting: bool | None = None,
                            strict: bool = False,
                            source_strategy: str | None = None,
                            allow_source_fallback: bool | None = None,
                            video_model: str = "",
                            expected_source_kind: str | None = None,
                            high_bitrate_candidates: list[dict] | None = None) -> dict | None:
    """只刷新官方已生成视频的下载地址，不重新提交任务、不执行解密或下载。"""
    from dola_pool.media import video_link
    dp = _site()
    _load_state(Path(state_file))
    session, ctx, _ = _session(dp, state_file, proxy)
    try:
        if strict and video_model and expected_source_kind in (None, "", "high_bitrate"):
            from dola_pool.media import doubao_native_link
            effective_strategy = source_strategy or getattr(config, "DOUBAO_SOURCE_STRATEGY", "high_bitrate_preferred")
            if doubao_native_link.applicable(effective_strategy):
                setting = account_setting
                if setting is None:
                    try:
                        setting = watermark_off(dp, session, ctx)
                    except Exception:  # noqa: BLE001
                        setting = None
                native = doubao_native_link.resolve_native_source(
                    video_model, expected_vid=vid, account_setting=setting,
                    require_unwatermarked=require_unwatermarked, http_session=session,
                    allow_unknown=bool(getattr(config, "DOUBAO_NATIVE_ALLOW_UNKNOWN", False)),
                )
                if native.get("ok"):
                    strat, allow_fb = video_link.normalize_source_options(source_strategy, allow_source_fallback)
                    return {
                        **native, "source_strategy": strat, "allow_source_fallback": int(allow_fb),
                        "source_fallback_used": 0, "source_fallback_reason": "",
                    }
        resource = _official_resource(dp, session, ctx, vid)
        if resource.get("vid_mismatch"):
            return None
        if not strict:
            return video_link.official_source(resource["url"])
        setting = account_setting
        if setting is None:
            try:
                setting = watermark_off(dp, session, ctx)
            except Exception:  # noqa: BLE001 - 设置读失败不影响按官方响应字段校验
                setting = None
        if source_strategy or expected_source_kind or high_bitrate_candidates is not None:
            info = resource.get("info") if isinstance(resource.get("info"), dict) else {}
            eff_vm = video_model or (info.get("video_model") if isinstance(info.get("video_model"), str) else "")
            checked = video_link.select_official_candidate(
                official_download=(
                    {"url": resource["url"], "info": info, "duration": resource.get("duration"), "video_model": eff_vm}
                    if resource.get("url") else None
                ),
                high_bitrate_candidates=high_bitrate_candidates,
                source_strategy=source_strategy,
                allow_source_fallback=allow_source_fallback,
                require_unwatermarked=require_unwatermarked,
                account_setting=setting,
                video_model=eff_vm,
                expected_vid=vid,
                expected_source_kind=expected_source_kind,
            )
            return checked if checked.get("ok") else None
        checked = video_link.inspect_official_source(
            resource["url"], info=resource.get("info"), account_setting=setting,
            require_unwatermarked=require_unwatermarked, duration=resource.get("duration"),
            source_origin="doubao_official_download", expected_vid=vid,
        )
        return checked if checked.get("ok") else None
    finally:
        session.close()


def _deliver_link_only(dp, session, ctx, conversation_id: str, vid: str, duration: int | None,
                       video_model: str, validation_error: str, *, account: str = "",
                       require_unwatermarked: bool = True, no_watermark_setting: bool | None = None,
                       doubao_paid: bool = False, source_origin: str = "doubao_official_download",
                       source_strategy: str | None = None,
                       allow_source_fallback: bool | None = None,
                       high_bitrate_candidates: list[dict] | None = None) -> dict:
    """严格仅直链交付：按豆包来源策略筛选授权合格候选，绝不解密 qAAB、改写 fallback_api 或下载。"""
    from dola_pool.media import video_link
    strat, allow_fb = video_link.normalize_source_options(source_strategy, allow_source_fallback)
    from dola_pool.media import doubao_native_link
    checked = None
    eff_vm = video_model
    if doubao_native_link.applicable(strat):
        try:
            checked = doubao_native_link.resolve_native_source(
                video_model, expected_vid=vid, account_setting=no_watermark_setting,
                require_unwatermarked=require_unwatermarked, duration=duration,
                http_session=session,
                allow_unknown=bool(getattr(config, "DOUBAO_NATIVE_ALLOW_UNKNOWN", False)),
            )
        except Exception:  # noqa: BLE001 - 实验源失败时继续既有合格来源，不外泄签名或令牌
            checked = None
        if checked and checked.get("ok"):
            checked = {
                **checked, "source_strategy": strat, "allow_source_fallback": int(allow_fb),
                "source_fallback_used": 0, "source_fallback_reason": "",
            }
    if not (checked and checked.get("ok")):
        resource: dict = {"url": "", "duration": None, "info": None}
        resource_err = None
        need_official_call = not (strat == "high_bitrate_only" and high_bitrate_candidates)
        if need_official_call:
            try:
                resource = _official_resource(dp, session, ctx, vid)
            except Exception as exc:  # noqa: BLE001
                resource_err = exc
                log.warning("doubao 官方直链获取失败 %s: %s", vid, redact_error(exc, limit=200))
        if resource.get("vid_mismatch"):
            raise OfficialDeliveryError(
                f"视频已生成，但{resource.get('error') or '官方响应视频标识不一致'}；已保留原会话与视频标识，未下载、未换号、未重提",
                delivery_status="link_unavailable", watermark_status="unknown",
                watermark_reason="官方接口内部视频标识与原任务不一致",
                source_origin=source_origin, account=account, conversation_id=conversation_id,
                doubao_download_vid=vid, video_model=video_model,
                no_watermark_setting=no_watermark_setting, doubao_paid=doubao_paid,
                validation_error=validation_error,
                source_strategy=strat, allow_source_fallback=allow_fb,
            )
        info = resource.get("info") if isinstance(resource.get("info"), dict) else {}
        eff_vm = video_model or (info.get("video_model") if isinstance(info.get("video_model"), str) else "")
        checked = video_link.select_official_candidate(
            official_download=(
                {"url": resource["url"], "info": info, "duration": resource.get("duration"), "video_model": eff_vm}
                if resource.get("url") else None
            ),
            high_bitrate_candidates=high_bitrate_candidates,
            source_strategy=strat,
            allow_source_fallback=allow_fb,
            require_unwatermarked=require_unwatermarked,
            account_setting=no_watermark_setting,
            video_model=eff_vm,
            expected_vid=vid,
        )
    if not checked.get("ok"):
        status = checked.get("delivery_status") or "link_unavailable"
        reason = checked.get("reason") or "官方直链不符合仅直链交付要求"
        if resource_err is not None and not resource.get("url") and not checked.get("video_url"):
            reason = f"{reason}（官方接口请求异常：{type(resource_err).__name__}）"
        prefix = "视频已生成，交付未完成：" if status == "link_unavailable" else "视频已生成，交付未完成："
        raise OfficialDeliveryError(
            f"{prefix}{reason}；已保留原会话与视频标识，未下载、未换号、未重提",
            delivery_status=status,
            watermark_status=checked.get("watermark_status") or "unknown",
            watermark_reason=checked.get("watermark_reason") or reason,
            source_origin=checked.get("source_origin") or source_origin,
            account=account, conversation_id=conversation_id,
            doubao_download_vid=vid,
            video_duration=checked.get("video_duration"),
            video_size=checked.get("video_size"),
            video_width=checked.get("video_width"),
            video_height=checked.get("video_height"),
            video_codec=checked.get("video_codec") or "",
            video_bitrate=checked.get("video_bitrate"),
            video_bitrate_estimated=checked.get("video_bitrate_estimated") or 0,
            video_link=checked.get("video_url") or "",
            link_expires_at=checked.get("link_expires_at"),
            video_model=eff_vm,
            no_watermark_setting=no_watermark_setting, doubao_paid=doubao_paid,
            validation_error=validation_error,
            source_strategy=checked.get("source_strategy") or strat,
            allow_source_fallback=checked.get("allow_source_fallback", allow_fb),
            source_fallback_used=0,
            source_fallback_reason="",
        )
    actual = checked.get("video_duration")
    if duration and actual and clip_is_short(actual, duration):
        validation_error = "; ".join(filter(None, (
            validation_error,
            f"豆包实际生成 {actual:.1f} 秒（请求 {duration} 秒），已保留直链信息，未补做",
        )))
    if not eff_vm and actual:
        eff_vm = json.dumps({"video_duration": actual})
    return {
        "video_url": checked["video_url"],
        "local_path": "",
        "delivery": "link",
        "delivery_policy": "link_only",
        "delivery_status": "delivered",
        "source_origin": checked.get("source_origin") or source_origin,
        "source_strategy": checked.get("source_strategy") or strat,
        "allow_source_fallback": checked.get("allow_source_fallback", int(allow_fb)),
        "source_fallback_used": checked.get("source_fallback_used") or 0,
        "source_fallback_reason": checked.get("source_fallback_reason") or "",
        "watermark_status": checked["watermark_status"],
        "watermark_reason": checked["watermark_reason"],
        "doubao_download_vid": vid,
        "video_model": eff_vm,
        "video_size": checked.get("video_size"),
        "video_width": checked.get("video_width"),
        "video_height": checked.get("video_height"),
        "video_duration": actual,
        "video_codec": checked.get("video_codec") or "",
        "video_bitrate": checked.get("video_bitrate"),
        "video_bitrate_estimated": checked.get("video_bitrate_estimated") or 0,
        "link_expires_at": checked["link_expires_at"],
        "unwatermarked": checked["watermark_status"] == "unwatermarked",
        "validation_error": validation_error,
    }


def _deliver(dp, session, ctx, conversation_id: str, vid: str, chain: Any, out_path: Path,
             duration: int | None, validation_error: str, *, policy: str | None = None) -> dict:
    """在下载前验证官方原地址。缺少时长或无法直连时仍保存原文件。"""
    from dola_pool.media import video_link
    with video_link.policy_scope(policy):
        link_allowed = video_link.enabled()
    url, seconds = "", None
    try:
        url, seconds = nowatermark_url(dp, session, ctx, vid)
    except Exception as exc:  # noqa: BLE001
        log.warning("doubao 下载地址获取失败 %s: %s", vid, redact_error(exc, limit=200))
    official = bool(url)
    if (official and link_allowed and not validation_error and seconds and 0 < seconds < 86400
            and not (duration and clip_is_short(seconds, duration))):
        source = video_link.official_source(url)
        if source:
            return {**source, "delivery": "link", "local_path": "", "doubao_download_vid": vid,
                    "video_model": json.dumps({"video_duration": seconds}), "video_duration": seconds,
                    "unwatermarked": False}
    if not url:
        urls = dp.find_video_urls(chain)
        url = urls[0] if urls else ""
    if not url:
        raise PureApiError(f"豆包出片了（vid={vid}），但拿不到下载地址")
    saved = dp.download_video(url, str(out_path), referer=f"{dp.BASE}/chat/{conversation_id}", proxy="")
    return {"local_path": str(saved), "download_url": url, "unwatermarked": official}


def _post_plain(dp, session, ctx, endpoint: str, body: dict) -> dict:
    """网页对 /privacy/* 这类设置接口不加 a_bogus 签名，照抄（签名器也不认这个路径）。"""
    headers = {**dp.headers_base(f"{dp.BASE}/chat/"), **dp.ajax_headers(),
               "Accept": "application/json, text/plain, */*", "Content-Type": "application/json",
               "agw-js-conv": "str"}
    resp = dp.send_with_cookie_header(session, "POST", dp.build_url(endpoint, ctx), headers=headers,
                                      data=dp.compact_json(body), timeout=30)
    return dp.request_json(resp, endpoint)


def _creation_config(dp, session, ctx):
    data = dp.dola_api_post_json(session, ctx, "/creativity/user_config/get", {}, label="user_config_get",
                                 referer=f"{dp.BASE}/chat/")
    if any(str(data.get(k, 0)) != "0" for k in ("code", "status_code")):
        return {}
    config_map = (data.get("data") or {}).get("config_map")
    return config_map if isinstance(config_map, dict) else {}


def _portrait_auth(config_map) -> bool | None:
    """账号级素材合规承诺。缺项或未知枚举不能视为关闭。"""
    option = config_map.get("2")
    portrait = option.get("portrait_auth") if isinstance(option, dict) else None
    status = portrait.get("status") if isinstance(portrait, dict) else None
    return {"1": True, "0": False}.get(str(status))


def ensure_portrait_auth(dp, session, ctx, *, settings=None) -> bool | None:
    """只对明确关闭的账号发一次开启请求，以豆包读回的状态为准。"""
    if settings is None:
        settings = _creation_config(dp, session, ctx)
    current = _portrait_auth(settings)
    if current is not False:
        return current
    try:
        dp.dola_api_post_json(session, ctx, "/creativity/user_config/set",
                              {"config_type": 2, "config_value": {"portrait_auth": {"status": 1}}},
                              label="portrait_auth_set", referer=f"{dp.BASE}/chat/")
    except Exception as exc:
        # 请求超时也可能已经生效。只回读，不重发。
        log.warning("豆包素材合规承诺写入未确认（%s），正在回读", type(exc).__name__)
    return _portrait_auth(_creation_config(dp, session, ctx))


_portrait_locks = defaultdict(threading.Lock)


def _init_portrait_auth(dp, session, ctx, state_file) -> None:
    """只初始化新导入的账号。成功后尊重用户后续手动修改，失败留待下次验证或探测。"""
    pending = Path(state_file).with_name(doubao_account.PORTRAIT_AUTH_PENDING)
    try:
        if not config.DOUBAO_AUTO_PORTRAIT_AUTH or not pending.is_file():
            return
        # 面板探测和登录验证可能同时进行。等待方拿到锁后重新检查标记。
        with _portrait_locks[pending.resolve()]:
            if not config.DOUBAO_AUTO_PORTRAIT_AUTH or not pending.is_file():
                return
            if ensure_portrait_auth(dp, session, ctx) is True:
                pending.unlink(missing_ok=True)
                return
            log.warning("豆包 %s 素材合规承诺尚未确认开启，待下次验证或探测", pending.parent.name)
    except Exception as exc:
        # 创作设置不可用不代表登录失效。不要将上游响应或凭据写入日志。
        log.warning("豆包 %s 素材合规承诺初始化未完成（%s）", pending.parent.name, type(exc).__name__)


def _watermark_option(config_map) -> bool | None:
    if not config_map:
        return None
    option = ((config_map.get("1") or {}).get("watermark_option") or {})
    return bool(option.get("is_on"))


def watermark_off(dp, session, ctx) -> bool | None:
    """这个号的「AI 生成水印管理 → 图片、视频」是不是「无水印」（读不到返回 None）。

    /creativity/user_config/get 的 config_map["1"].watermark_option.is_on：true = 无水印（2026-10-18 实测：
    关掉后出片干净；没有这一项 / false = 右下角「豆包AI生成」）。"""
    return _watermark_option(_creation_config(dp, session, ctx))


def set_no_watermark(dp, session, ctx) -> None:
    """和网页里点「无水印」发的两条请求一样（3-test.har）：隐私设置 object=150 → 1，创作设置 is_on → true。"""
    _post_plain(dp, session, ctx, "/privacy/watermark_config/set",
                {"configs": [{"object": 150, "value": 1, "version": 0}]})
    dp.dola_api_post_json(session, ctx, "/creativity/user_config/set",
                          {"config_type": 1, "config_value": {"watermark_option": {"is_on": True}}},
                          label="user_config_set", referer=f"{dp.BASE}/chat/")


def ensure_no_watermark(dp, session, ctx, account: str = "", *, observed=None, settings=None) -> bool | None:
    """读水印设置；没关且 DOUBAO_AUTO_NO_WATERMARK 开着就替号关掉。返回最终是不是「无水印」（读不到 None）。"""
    try:
        if settings is None:
            settings = _creation_config(dp, session, ctx)
        if observed is not None:
            observed["portrait_auth"] = _portrait_auth(settings)
        off = _watermark_option(settings)
    except Exception as exc:  # noqa: BLE001 - 读设置失败不影响出片
        log.info("doubao 水印设置读取失败 %s: %s", account, redact_error(exc, limit=160))
        return None
    if off or off is None or not config.DOUBAO_AUTO_NO_WATERMARK:
        return off
    try:
        set_no_watermark(dp, session, ctx)
        off = watermark_off(dp, session, ctx)
        log.info("doubao %s 已关闭 AI 生成明水印 → %s", account, "成功" if off else "未生效")
    except Exception as exc:  # noqa: BLE001
        log.warning("doubao %s 关闭水印失败: %s", account, redact_error(exc, limit=160))
    return off


def _check_login(dp, session, ctx) -> tuple[bool, str]:
    """用额度查询接口判登录（不发消息、不花额度）。返回 (已登录, 原因)。"""
    resp = dp.dola_api_post_response(session, ctx, "/alice/commerce/sale/subscription/quota/summary/",
                                     {"product_line": "membership"}, label="quota_summary",
                                     referer=f"{dp.BASE}/chat/")
    data = dp.request_json(resp, "quota_summary")
    code = str(data.get("code"))
    if code == "0":
        return True, "logged_in"
    msg = str(data.get("msg") or data.get("message") or "")
    if code in LOGIN_EXPIRED_CODES or "登录" in msg:
        return False, f"被登出（{code} {msg}）"
    raise PureApiError(f"豆包额度查询失败 {code} {msg}"[:200])


# ---------------------------------------------------------------- 对外入口

def probe_employee_login(state_file, proxy: str) -> bool | None:
    """只检查登录，代理/请求异常时保留上次状态。重登核对期间不修改上游偏好。"""
    return inspect_employee_login(state_file, proxy)[0]


def _compare_mobile(mobile, expected: str) -> str:
    """仅比较官方资料里可见的数字。掩码相符不能确认完整手机号。"""
    if not isinstance(mobile, str):
        return "unavailable"
    value = re.sub(r"[ ()-]", "", mobile).removeprefix("+86")
    if not re.fullmatch(r"[0-9]{3}[0-9*]{6}[0-9]{2}", value):
        return "unavailable"
    if any(a != "*" and a != b for a, b in zip(value, expected, strict=True)):
        return "mismatch"
    return "partial_match" if "*" in value else "full_match"


def inspect_employee_login(state_file, proxy: str, expected_phone: str = "") -> tuple[bool | None, str]:
    """用本次登录的同一会话核对绑定号码，不上传申请号码，不返回用户资料。"""
    if not proxy:
        return None, "not_checked"
    session = None
    try:
        dp = _site()
        session, ctx, _ = _session(dp, state_file, proxy)
        ok, _ = _check_login(dp, session, ctx)
        if not ok or not expected_phone:
            return ok, "not_checked"
        try:
            response = dp.dola_api_post_response(
                session, ctx, "/alice/user/get_account_info", {}, label="employee_account_info",
                referer=f"{dp.BASE}/chat/", timeout=5)
            data = dp.request_json(response, "employee_account_info")
            if str(data.get("code")) in LOGIN_EXPIRED_CODES:
                return False, "not_checked"
            if str(data.get("code")) == "0":
                mobile = data["data"]["base_account_info"]["mobile"]
                return True, _compare_mobile(mobile, expected_phone)
        except Exception:
            # 不把请求异常或原始账号资料写入诊断。资料不可读不等于号码匹配。
            pass
        return True, "unavailable"
    except PureLoginExpired:
        return False, "not_checked"
    except Exception:
        return None, "not_checked"
    finally:
        if session is not None:
            session.close()


def probe_login(state_file, proxy: str = "") -> tuple[bool, str]:
    """导入 / 面板「验证」用：核实登录后初始化新号的素材合规承诺，不提交生成。"""
    dp = _site()
    session = None
    try:
        _load_state(Path(state_file))
        session, ctx, _ = _session(dp, state_file, proxy)
        ok, reason = _check_login(dp, session, ctx)
        if ok:
            _init_portrait_auth(dp, session, ctx, state_file)
            kind = doubao_account.from_file(state_file)
            try:
                if proxy:
                    data = getattr(session, "_doubao_launch", None) or dp.dola_api_post_json(
                        session, ctx, "/alice/user/launch", {}, label="account_modes")
                    kind = doubao_account.launch_type(data, kind)
                doubao_account.remember(state_file, kind)
            except Exception:  # 入口识别失败保留 Cookie 分类，不改变登录验证结果。
                pass
        return ok, reason
    except Exception as exc:  # noqa: BLE001
        return False, redact_error(exc, limit=300).replace("\n", " ")
    finally:
        if session is not None:
            session.close()


def hello_probe(state_file, proxy: str = "", **_ignored) -> dict[str, Any]:
    """派单前探测（与 dola 的「你好」探测同构）。豆包号只查登录态，不发消息：
    发「你好」会在号里多出一条对话，也没必要 —— 豆包登出时额度接口直接报 710012001。"""
    started = time.time()
    dp = _site()
    session = None
    status, login_ok, reason = "error", False, ""
    no_watermark = None
    observed = {}
    try:
        _load_state(Path(state_file))
        session, ctx, _ = _session(dp, state_file, proxy)
        login_ok, reason = _check_login(dp, session, ctx)
        status = "ok" if login_ok else "logged_out"
        if login_ok:
            _init_portrait_auth(dp, session, ctx, state_file)
            no_watermark = ensure_no_watermark(dp, session, ctx, observed=observed)
    except Exception as exc:  # noqa: BLE001
        reason = redact_error(exc, limit=200).replace("\n", " ") or exc.__class__.__name__
    finally:
        if session is not None:
            session.close()
    return {"ok": status == "ok", "status": status, "login_ok": login_ok, "replied": login_ok,
            "reason": "豆包登录有效" if status == "ok" else reason, "reply": "",
            "no_watermark": no_watermark, "portrait_auth": observed.get("portrait_auth"),
            "elapsed": round(time.time() - started, 2)}


def generate_doubao_video(
    *,
    account: str,
    prompt: str,
    ratio: str | None,
    duration: int,
    model: str,
    cookie_state_path: str | Path,
    proxy: str = "",
    output_dir: str | Path = "",
    timeout: int | None = None,
    poll_interval: int | None = None,
    on_conversation_id: Callable | None = None,
    on_poll: Callable | None = None,
    on_balance: Callable | None = None,      # 豆包不报剩余条数，保留参数只为与 dola 路径同签名
    reference_image_paths: list | None = None,
    delivery_policy: str | None = None,
    require_unwatermarked: bool | None = None,
    source_strategy: str | None = None,
    allow_source_fallback: bool | None = None,
    doubao_strategy: str = "default",
    doubao_version: int | None = None,
    before_submit=None,
) -> dict[str, Any]:
    if error := doubao_plan.reference_limit_error(model, len(reference_image_paths or [])):
        raise ValueError(error)
    trial = doubao_strategy != "default"
    if doubao_version is None:
        doubao_version = doubao_plan.current_version(doubao_strategy)
    v3 = doubao_strategy == doubao_plan.DPLUS and doubao_version == 3
    use_plan = trial and doubao_strategy != "baseline"
    if trial:
        doubao_plan.validate(doubao_strategy, model, duration, ratio, len(reference_image_paths or []))
        if not on_poll or not on_conversation_id:
            raise ValueError("对照测试需要记录会话和确认状态")
    spec = sites.doubao_spec(model)
    if spec is None:
        raise PureApiError(f"不是豆包模型: {model}")
    upstream_model, max_seconds, _member_only, display = spec
    duration = int(duration or 5)
    if not (sites.DOUBAO_MIN_DURATION <= duration <= max_seconds):
        raise UnsupportedDurationError(
            f"{model} 支持 {sites.DOUBAO_MIN_DURATION}~{max_seconds} 秒（收到 {duration} 秒）")
    timeout = int(timeout or config.PURE_API_TIMEOUT)
    poll = max(3, int(poll_interval or config.DOUBAO_POLL_INTERVAL))
    state_file = Path(cookie_state_path)
    video_trace.record("初始化", strategy=doubao_strategy, model=display, duration=duration,
                       ratio=ratio if re.fullmatch(r"[0-9]{1,2}:[0-9]{1,2}", str(ratio)) else None,
                       references=len(reference_image_paths or []), proxy=bool(proxy), poll_seconds=poll)
    try:
        _load_state(state_file)
        dp = _site()
        session, ctx, headers = _session(dp, state_file, proxy)
    except Exception as exc:
        video_trace.record("初始化失败", exception=type(exc).__name__)
        raise
    delegation = doubao_threads.Delegation()
    diagnostic = {}
    try:
        from protocol import doubao_site
        log.info("doubao prepare account=%s model=%s duration=%s ratio=%s references=%s client=%s proxy_bound=%s",
                 account, upstream_model, duration, ratio, len(reference_image_paths or []),
                 doubao_site.PC_VERSION, bool(proxy))
        # 水印是按号的设置，出片时生效：提交前确认这个号已关（没关就替它关）
        settings = None
        if needs_portrait_auth(prompt, reference_image_paths):
            # 固定账号不经过自动选路。自动派发也要防止探测后设置发生变化。
            try:
                settings = _creation_config(dp, session, ctx)
                portrait = _portrait_auth(settings)
            except Exception:
                portrait = None
            if portrait is not True:
                reason = "未开启" if portrait is False else "无法核实"
                raise UpstreamReplyError("素材合规", f"{account} {reason}素材合规承诺，未上传或提交视频",
                                         generation_started=False, allow_account_retry=False)
            _emit_note_text(on_poll, "豆包：已核实账号开启素材合规承诺")
        no_watermark = ensure_no_watermark(dp, session, ctx, account, settings=settings)
        images: list[dict[str, Any]] = []
        for path in (dp.normalize_image_paths(reference_image_paths) if reference_image_paths else []):
            upload_start = monotonic()
            try:
                images.append(dp.upload_image(session, ctx, headers, path))
            except Exception as exc:  # noqa: BLE001
                video_trace.record("上传失败", index=len(images) + 1, exception=type(exc).__name__,
                                   ms=int((monotonic() - upload_start) * 1000))
                request_audit.upload_transport(session, exc)
                raise _upload_error(exc, len(images) + 1) from None
            video_trace.record("上传完成", index=len(images), ms=int((monotonic() - upload_start) * 1000))
        if images:
            request_audit.upload_transport(session)
        log.info("doubao references account=%s requested=%s uploaded=%s", account,
                 len(reference_image_paths or []), len(images))
        _emit_note_text(on_poll, f"豆包：准备提交视频创作，参考图 {len(images)} 张")
        expected_uris = {str(img.get("uri") or "").strip() for img in images
                         if isinstance(img, dict) and str(img.get("uri") or "").strip()}
        if display == doubao_video.FAST and reference_image_paths and (
                len(expected_uris) != len(images) or len(images) != len(reference_image_paths)):
            raise UpstreamReplyError("参考图不可用", "原图上传标识缺失、重复或张数不符，未提交",
                                     generation_started=False, allow_account_retry=False)
        delegation.receipt.expect(expected_uris, len(images), duration=duration, ratio=ratio)
        # 普通任务按原版携带视频能力和原提示词直提。仅对照实验改写首轮。
        request_text = prompt
        submit_options = {}
        if use_plan:
            request_text = doubao_plan.prompt_for_plan(prompt, duration, ratio, len(images), v3=v3)
            submit_options["payload_hook"] = doubao_plan.first_payload(
                doubao_strategy, len(images), _keep_reply_text(dp, request_text))
        elif trial and display == doubao_video.FAST:
            body = prompt.removeprefix("生成视频：")
            preference = doubao_receipts.reference_instruction(len(images))
            request_text = f"请由视频创作智能体使用 {display} 生成，不要切换模型。{preference}\n{body}"
        if before_submit:
            before_submit()
        try:
            with _timed_request("提交请求", on_poll):
                submit = request_audit.submit("视频提交", dp,
                    session, ctx, headers, images=images, audios=[], prompt=request_text, duration=duration,
                    model=upstream_model, ratio=ratio, timeout_sec=180,
                    video_ability=doubao_strategy not in doubao_plan.DIALOGUE, **submit_options)
        except Exception as exc:
            if re.match(r"chat/completion HTTP 429\b", str(exc)):
                raise _submit_throttle("429") from None
            raise
        conversation_id = submit.conversation_id
        limited = _submission_throttle(submit)
        if not conversation_id:
            if limited:
                raise _submit_throttle(limited)
            if submit.error:
                message = doubao_plan.review_text(submit.error) if v3 else submit.error
                msg = redact_error(f"{submit.error_code or 'upstream'}: {message}", limit=300)
                if any(k in msg.lower() for k in ("login", "登录", "未登录", "anonymous", "710012001")):
                    raise PureLoginExpired(f"{account} 豆包会话失效: {msg[:200]}")
                raise PureApiError(f"{account} 提交失败: {msg[:300]}")
            raise TimeoutError(f"{account} 提交未返回会话标识，结果待核对，未自动重发")

        delegation.receipt.submitted_count = len(expected_uris)
        submitted_at = time.time()
        deadline = submitted_at + timeout
        if trial or display == doubao_video.FAST:
            delegation.receipt.upload_order = [str(img["uri"]).strip() for img in images]
        if trial:
            delegation.receipt.trial = dict(strategy=doubao_strategy, version=doubao_version,
                                            conversation_at=submitted_at)
        if on_conversation_id:
            try:
                on_conversation_id(account, conversation_id, deadline)
            except Exception:  # noqa: BLE001
                if trial:
                    raise TimeoutError("原会话记录失败，已停止回复，未重复提交") from None
                pass
        _emit_note_text(on_poll, "豆包：会话已建立，等待视频创作受理")
        if limited:
            raise _submit_throttle(limited, established=True)
        if submit.error or (trial and str(getattr(submit, "error_code", "") or "") not in ("", "0")):
            raise TimeoutError(f"{account} 豆包会话已建立但回执异常，保留原会话核对，未重复提交")

        handled: set[int] = set()
        confirms = 0
        paid = False
        accepted = False
        replied_any = False
        seen_texts: list[str] = []
        chain: Any = None
        vid = ""
        reference_error = ""
        plain_seen: set[int] = set()
        failure_seen: tuple = (None, 0)
        prior_observation = None
        original_offer = candidate = None
        render_started = False
        creation_confirmation = False
        handoff_rechecked = False
        creator_recheck = False
        creator_sent = False
        video_pushed = False      # 已要求普通助手直接生成视频
        skill_handoff = False     # 催促后普通助手仍自称无法生成视频时，已用「确认生成」尝试切入创作代理
        plain_pushes = 0          # 普通助手只给文字时已催过几次（AI 优先最多两次：AI 一次 + AI 换说法一次）
        authorized = False
        redirected = False
        correction_used = False
        last_role = ""
        responder = dola_responder.DialogueResponder(
            prompt=prompt, ratio=ratio, duration=duration, attachments=len(images), model=display, site="豆包")

        def note_local_stop(turn, reason):
            receipt = delegation.receipt
            if (display == doubao_video.FAST and not (accepted or delegation.read_only or trial
                    or receipt.direct_activity or confirms or paid or authorized or redirected or creation_confirmation)
                    and turn is msgs[-1] and _fast_confirmation_offer(turn["text"])
                    and doubao_handoff.direct_creator_offer(msgs, receipt, conversation_id)):
                receipt.report = {**receipt.report, "direct_stop": reason}

        def send(turn, text=CONFIRM_REPLY, **kwargs):
            if (display == doubao_video.FAST and plain_chat_reply(turn)
                    and text != CONFIRM_REPLY and not kwargs and display not in text):
                text += f" 请交给视频创作智能体，仅使用 {display}，不要改换模型。"
                text += doubao_receipts.reference_instruction(len(images))
            if v3 and kwargs.get("plan_strategy"):
                kwargs["expected_pair"] = msgs
            sent = _reply(dp, session, ctx, headers, conversation_id, text, expected_turn=turn,
                          delegation=delegation, on_poll=on_poll,
                          model=upstream_model, duration=duration, ratio=ratio, **kwargs)
            _notify_receipt(delegation.receipt, on_poll)
            if not sent:
                handled.discard(turn["index"])
                _emit_note_text(on_poll, "豆包：会话已更新，取消旧回复，重新读取最新消息")
            return sent

        with _progress_heartbeat(on_poll):
            while time.time() < deadline:
                try:
                    with _timed_request("查询原会话", on_poll):
                        chain = dp.fetch_single_chain(session, ctx, conversation_id)
                except dp.DolaNoDataError as exc:
                    video_trace.record("轮询无数据", read_only=delegation.read_only)
                    if not delegation.read_only:
                        if before_submit:
                            raise TimeoutError("暂未取得原会话内容，仅续查原会话") from None
                        raise PureApiError(f"{account} 豆包会话已失效: {redact_error(exc, limit=200)}") from None
                    chain = {}  # 主会话暂不可读也继续查询之前发现的线程
                except Exception as exc:  # noqa: BLE001
                    video_trace.record("轮询异常", exception=type(exc).__name__, read_only=delegation.read_only)
                    log.info("doubao 轮询异常 %s（继续等）: %s", account, redact_error(exc, limit=160))
                    if not delegation.read_only:
                        time.sleep(poll)
                        continue
                    chain = {}
                chain, msgs, vids, failed = _video_snapshot(dp, session, ctx, conversation_id, chain, delegation)
                target = next((m["vids"][0] for m in reversed(msgs) if m["bot"] and m["vids"]), "")
                _report_receipt(delegation, chain, msgs, target, on_poll)
                diagnostic = next((m["upstream_error"] for m in reversed(msgs) if m["bot"]), {})
                was_accepted = accepted
                observed = [m for m in msgs if not _followup_question(delegation.receipt.trial, m)]
                accepted = (accepted or delegation.active or delegation.execution_seen
                            or any(m["bot"] and _creation_accepted(m) for m in observed))
                if accepted and not was_accepted:
                    log.info("doubao creation account=%s accepted=true references=%s", account, len(images))
                    if v3 and not delegation.receipt.tools and not vids:
                        _emit_note_text(on_poll, "豆包：已收到执行提示，等待视频工具或成片凭据")
                    else:
                        _emit_note_text(on_poll, "豆包：视频创作已受理，等待生成")
                previous_reference_error = reference_error
                reference_error = reference_error or creation_reference_error(observed, bool(images), redact=v3)
                if reference_error and not previous_reference_error:
                    _emit_upstream_note(on_poll, dp, [reference_error])
                if (trial or delegation.read_only) and len(vids) > 1:
                    raise UpstreamReplyError("成片标识不一致", "委派会话返回多个视频，未自动选择或重提",
                                             generation_started=True, allow_account_retry=False)
                if vids:
                    vid = target
                    if delegation.read_only:
                        _emit_note_text(on_poll, "豆包：已从原委派任务取回视频，正在校验成片")
                    break
                if reference_error and not accepted and not delegation.read_only:
                    raise UpstreamReplyError("参考图不可用", reference_error,
                                             generation_started=False, allow_account_retry=False)
                if failed:
                    original_offer = None
                    prior_observation = None
                    diagnostic = failed["upstream_error"]
                    key = failed["identity"]
                    failure_seen = (key, failure_seen[1] + 1 if failure_seen[0] == key else 1)
                    if failure_seen[1] >= 2:      # 同一条失败卡片连续两次读到才算终态
                        reason = f"（{failed['reason']}）" if failed["reason"] else ""
                        category = failed["category"]
                        if category == "内容拒绝":
                            category = doubao_video.review_stage(failed["text"])
                        failure_text = doubao_plan.review_text(failed["text"]) if v3 else failed["text"]
                        if not failed["code"]:
                            _emit_note_text(on_poll, f"豆包：{category}，停止确认及重提")
                            raise UpstreamReplyError(category, failure_text[:1000],
                                                     generation_started=True, allow_account_retry=False)
                        _emit_note_text(on_poll, f"豆包：视频工具失败，{category}，错误码 {failed['code']}")
                        error = UpstreamGenerationFailed(
                            category, (failure_text[:1000] or "豆包视频工具返回失败") + reason,
                            code=failed["code"], conversation_id=conversation_id,
                            retryable=False, not_charged=failed["not_charged"])
                        # 失败原因上游没有公开说明，换号重提可能再耗一份额度：直接结束，交给用户决定
                        error.allow_account_retry = False
                        error.generation_started = True
                        error.doubao_quota = failed["quota"]
                        raise error
                    # 第一轮失败卡只读复核，不能因文字含「确认」或「付费」再发消息。
                    time.sleep(poll)
                    continue
                else:
                    failure_seen = (None, 0)
                if delegation.read_only:
                    if delegation.active and last_role != "后台委派":
                        _emit_note_text(on_poll, "豆包：已委派后台视频任务，只读查询主会话和子线程，等待上游结果")
                        last_role = "后台委派"
                        replied_any = True
                    refusal, quota = _delegated_refusal(msgs, delegation)
                    if refusal:
                        category = (doubao_video.review_stage(refusal) if reply_failure(refusal) == "内容拒绝"
                                    else "上游生成失败")
                        if material_refusal(refusal):
                            category = "素材合规"
                        if v3:
                            refusal = doubao_plan.review_text(refusal)
                        if v3 and quota:
                            delegation.receipt.note_handoff("terminal_refusal", "quota")
                            category = "豆包额度不足"
                        error = UpstreamReplyError(category, refusal[:1000], generation_started=delegation.active,
                                                   allow_account_retry=False)
                        error.doubao_quota = quota
                        raise error
                    if creator_recheck and not (accepted or delegation.receipt.tools or delegation.receipt.models):
                        raise DoubaoHandoffTimeout(
                            f"{account} 确认回复被普通对话接走，保留原会话核对，未重复提交")
                    receipt = delegation.receipt
                    info = receipt.trial
                    stage = doubao_receipts.observed_stage(receipt.report)
                    waiting = (v3 and stage == "acknowledged" and not accepted and not receipt.models
                               and not delegation.usage_models)
                    if v3 and not waiting and not render_started and (accepted or stage in (
                            "executing", "delegated", "execution_notice")):
                        render_started = True
                        receipt.note_handoff("render_started_at", time.time())
                        _notify_receipt(receipt, on_poll)
                        waits = [m["text"] for m in msgs if m["bot"] and _creation_accepted(m)]
                        wait = _wait_seconds_from_texts(dp, waits, latest=True)
                        deadline = max(deadline, time.time() + _timeout_for_upstream_wait(timeout, wait))
                        if before_submit:
                            on_poll(time.time(), render_deadline=deadline, wait_seconds=wait)
                    if original_offer:
                        # 缺帧、改口、乱序、疑似已发或第二次读取不一致都会永久丢弃发送资格。
                        echo = _v3_confirmation(display, ratio, duration)
                        if (not waiting or reference_error or len(_iter_raw_messages(chain)) != len(msgs)
                                or time.time() >= deadline or not msgs
                                or _uploaded_sequence(chain) != receipt.upload_order
                                or doubao_handoff.expired(receipt.report, time.time(), config.DOUBAO_HANDOFF_SECONDS)
                                or (candidate and msgs != candidate)):
                            original_offer = None
                        elif msgs == original_offer:
                            pass
                        elif (doubao_handoff.eligible(msgs, original_offer, receipt, echo, conversation_id,
                                                       _uploaded_sequence(chain))
                              and dp.find_latest_message_index(chain) == msgs[-1]["index"]
                              and dp.find_latest_section_id(chain) == msgs[-1]["section"]):
                            if candidate:
                                original_offer = None
                                _confirm_clarification(dp, session, ctx, headers, conversation_id, chain,
                                                       receipt, msgs[-1]["index"], on_poll)
                                prior_observation = None
                                time.sleep(poll)
                                continue
                            # 在两次读链之间只做一次语义判断。AI 等待期间的消息变化会取消确认。
                            receipt.note_handoff("clarification_at", time.time())
                            receipt.note_handoff("clarification_index", msgs[-1]["index"])
                            _notify_receipt(receipt, on_poll)
                            _emit_note_text(on_poll, "豆包：AI 代答正在核对二次追问")
                            verdict = asyncio.run(responder.review_followup(msgs[1]["text"], msgs[-1]["text"]))
                            receipt.note_handoff("clarification_verdict", verdict)
                            _notify_receipt(receipt, on_poll)
                            if verdict == "confirm":
                                candidate = msgs
                            else:
                                original_offer = None
                        else:
                            original_offer = None
                    if (waiting and not original_offer and msgs and doubao_handoff.clarification(msgs[-1])
                            and msgs[-1]["index"] > info.get("followup_index", info.get("offer_index", 0))):
                        receipt.note_handoff("clarification_blocked_at", time.time())
                        _notify_receipt(receipt, on_poll)
                        if config.RECOVER_TIMEOUT_SECONDS > 0:
                            raise DoubaoHandoffTimeout(doubao_receipts.clarification_hint(receipt.trial))
                    observation = _after_ack_observation(msgs, delegation)
                    if observation and observation == prior_observation:
                        if observation[0] == "prompt":
                            raise UpstreamReplyError("需要补充信息", _MISSING_VIDEO_PROMPT,
                                                     generation_started=False, allow_account_retry=False)
                        # 无后台接续时一直在前台等到原时限，连续两次普通回复也可能早于成片。
                        if config.RECOVER_TIMEOUT_SECONDS > 0:
                            if observation[0] == "promise":
                                receipt.note_handoff("plain_promise_at", time.time())
                                raise DoubaoHandoffTimeout("普通助手仅口头承诺生成，尚未见视频执行凭据，仅查询原会话")
                            raise DoubaoHandoffTimeout(_NO_HANDOFF)
                    if (waiting and before_submit and config.RECOVER_TIMEOUT_SECONDS > 0
                            and doubao_handoff.expired(receipt.report, time.time(), config.DOUBAO_HANDOFF_SECONDS)):
                        raise DoubaoHandoffTimeout(_NO_HANDOFF)
                    prior_observation = observation
                    time.sleep(poll)
                    continue
                if reference_error:
                    _emit_note_text(on_poll, "豆包：参考图未被使用，只读取回已受理任务，不再确认或补做")
                    time.sleep(poll)
                    continue
                # 只处理最新一条。历史提问可能已回答，或被后面的拒绝、确认卡取代。
                for m in msgs[-1:]:
                    if not m["bot"] or m["index"] in handled or not m["finished"] or (v3 and not m["confirmed_finish"]):
                        continue
                    if not m["text"]:
                        review = delegation.receipt.trial.get("review", {})
                        if v3 and not accepted and review.get("blocked"):
                            raise UpstreamReplyError("创作参数未确认", review["reason"],
                                                     generation_started=False, allow_account_retry=False)
                        continue
                    handled.add(m["index"])
                    replied_any = True
                    text = m["text"]
                    visible = doubao_plan.review_text(text) if v3 else text
                    seen_texts.append(visible)
                    _emit_upstream_note(on_poll, dp, [visible])
                    role = ("通用任务助手" if m["agent_name"] == "Agent-GeneralTask" else
                            "视频创作智能体" if m["creation"] else
                            "普通对话助手" if plain_chat_reply(m) else "其他助手")
                    if role != last_role:
                        _emit_note_text(on_poll, f"豆包：{role}回复，当前请求 {display}，{duration} 秒，{ratio or '自动画幅'}")
                        last_role = role
                    # 授权卡的法律声明并非拒绝，仍须核对其指向的请求。
                    auth_card = wants_authorization(m)
                    if not auth_card and not m["tools"] and material_refusal(text):
                        raise UpstreamReplyError("素材合规", visible[:1000], generation_started=accepted,
                                                 allow_account_retry=False)
                    label = reply_failure(text)
                    if ((v3 or (not trial and display == doubao_video.FAST)) and not accepted
                            and not auth_card and not m["tools"] and doubao_plan.generation_declined(text)):
                        raise UpstreamReplyError("上游拒绝生成", visible[:1000], generation_started=False,
                                                 allow_account_retry=False)
                    if label == "内容拒绝" and (not auth_card or re.search(
                            r"拒绝生成|无法生成|不符合规范|不能.{0,10}生成|审核不通过|请更换输入内容", text)):
                        category = doubao_video.review_stage(text)
                        _emit_note_text(on_poll, f"豆包：{category}，停止代答及重提")
                        raise UpstreamReplyError(category, visible[:1000], generation_started=accepted,
                                                 allow_account_retry=False)
                    quota = _video_quota_evidence(m) if accepted else (_standalone_quota_refusal(m) if v3 else {})
                    if quota:
                        if v3:
                            delegation.receipt.note_handoff("terminal_refusal", "quota")
                        error = UpstreamReplyError("豆包额度不足", visible[:1000], generation_started=accepted,
                                                   allow_account_retry=False)
                        error.doubao_quota = quota
                        raise error
                    if accepted:
                        # 受理后不再代答、确认或因另一条权限文案重发。
                        if looks_like_accepted(text):
                            wait = _wait_seconds_from_texts(dp, [text])
                            deadline = max(deadline, submitted_at + _timeout_for_upstream_wait(timeout, wait))
                        elif dp.looks_like_generation_failure(text):
                            raise UpstreamReplyError("上游生成失败", visible[:1000], generation_started=True,
                                                     allow_account_retry=False)
                        continue

                    mismatch = confirm_mismatch(text, duration=duration, model_display=display, ratio=ratio)
                    paid_prompt = looks_like_paid_prompt(text, m["buttons"])
                    if not plain_chat_reply(m) and looks_like_plan_unavailable(text):
                        raise DoubaoPlanUnavailableError(f"{account} 豆包套餐不支持创作：{visible[:300]}")
                    if not plain_chat_reply(m) and looks_like_model_locked(text):
                        raise DoubaoModelLockedError(f"{account} 用不了 {display}（豆包：{visible[:160]}）")
                    if label == "需要补充信息":
                        raise UpstreamReplyError(label, visible[:1000], generation_started=False, allow_account_retry=False)
                    if not trial and m["resCode"] in THROTTLE_CODES:
                        raise _submit_throttle(m["resCode"], established=True)
                    if display == doubao_video.FAST:
                        doubao_video.check_fast_request(m, auth=auth_card, paid=paid_prompt, confirmed=confirms > 0)
                    # 通用助手也能直接提出有效的 Mini 生成方案，无需先要求它切换助手、暂停生成。
                    mini_offer = (display == doubao_video.MINI and m["agent_name"] == "Agent-GeneralTask"
                                  and looks_like_confirm_request(text))
                    if (display == doubao_video.FAST or mini_offer) and images:
                        try:
                            doubao_receipts.guard_offer(text, len(images))
                        except UpstreamReplyError:
                            note_local_stop(m, "offer_conflict")
                            raise
                        if delegation.receipt.search or delegation.receipt.input_conflict:
                            raise UpstreamReplyError("参考图不可用", "上游已搜图或原图回显不符，未确认或重提",
                                                     generation_started=False, allow_account_retry=False)
                    if trial:
                        if (doubao_strategy == "dialogue_specs"
                                and delegation.receipt.trial.get("confirmation_block") == "execution_signal"):
                            if v3 and doubao_plan.direct_start(text):
                                _emit_note_text(on_poll, "豆包：已提示开始生成，等待原会话的视频工具或成片")
                                continue
                            raise TimeoutError("原会话已出现提交或执行信号，未再次确认，只读核对原会话")
                        if (auth_card or paid_prompt or mismatch or (not v3 and looks_like_quota_exhausted(text))
                                or not doubao_plan.matches_offer(m, doubao_strategy, duration, ratio, len(images),
                                                                 doubao_version)):
                            if (plain_chat_reply(m) and m["index"] not in plain_seen and not (
                                    auth_card or paid_prompt or mismatch or label or m["buttons"] or m["tools"]
                                    or looks_like_confirm_request(text) or looks_like_quota_exhausted(text))):
                                plain_seen.add(m["index"])
                                handled.discard(m["index"])
                                continue
                            reason = "未取得可核验的完整 Fast 方案，未确认或重提"
                            if delegation.receipt.trial.get("confirmation_block") == "unverified_preflight":
                                reason = "创作助手返回前置确认，无法核实为完整的纯文字生成方案，未确认或重提"
                            review = delegation.receipt.trial.get("review", {})
                            if review.get("blocked") or (review.get("kind") == "unverified"
                                                         and review.get("index") == m["index"]):
                                reason = review["reason"] + "，未确认或重提"
                            raise UpstreamReplyError("创作参数未确认", mismatch or reason,
                                                     generation_started=False, allow_account_retry=False)
                        reply = CONFIRM_REPLY
                        if v3:
                            if (len(_iter_raw_messages(chain)) != len(msgs)
                                    or _uploaded_sequence(chain) != delegation.receipt.upload_order):
                                raise UpstreamReplyError("参考图不可用", "首轮消息或原图回显不完整，未确认",
                                                         generation_started=False, allow_account_retry=False)
                            _review_first_offer(responder, delegation.receipt, m, on_poll)
                            if time.time() >= deadline:
                                raise TimeoutError("首轮语义复核时已到等待期限，取消确认")
                            reply = _v3_confirmation(display, ratio, duration)
                        elif doubao_strategy == "dialogue_specs":
                            reply = f"确认生成，使用 {display}，画幅 {ratio}，时长 {duration} 秒，720p。"
                        if send(m, reply, plan_strategy=doubao_strategy):
                            if (v3 and before_submit and len(msgs) == 2 and doubao_handoff.clarification(m)
                                    and len(_iter_raw_messages(chain)) == 2
                                    and _uploaded_sequence(chain) == delegation.receipt.upload_order):
                                original_offer = msgs
                            _emit_note_text(on_poll, "豆包：方案确认已收到回复回执，只读等待视频工具或成片")
                        continue
                    guard = doubao_video.combined_action_guard(m, auth=auth_card, paid=paid_prompt)
                    if guard:
                        request_audit.note_confirmation_guard(guard)
                        what = "独立交易" if guard == "transaction" else "额外授权或验证"
                        raise UpstreamReplyError("创作权限未确认", f"追问包含{what}，未代为确认",
                                                 generation_started=False, allow_account_retry=False)
                    if auth_card or paid_prompt:
                        if mismatch or redirected or m["agent_name"] == "Agent-GeneralTask":
                            raise UpstreamReplyError("参数不符", mismatch or f"尚未核实 {display}，不确认授权或付费",
                                                     generation_started=False, allow_account_retry=False)
                    elif not looks_like_quota_exhausted(text):
                        if creator_sent and not plain_chat_reply(m):
                            # 已明确确认过原方案。除单独的授权、付费卡外，不纠偏、不再交给代答。
                            if _fast_confirmation_offer(text):
                                raise TimeoutError("豆包反复要求确认，已确认过原方案，只读核对原会话")
                            continue
                        # 仅在原会话回答生成问题。已确认后普通助手的回复只做取回判断。
                        fast_offer = (display == doubao_video.FAST and "模型" not in mismatch
                                      and _fast_confirmation_offer(text))
                        if ((fast_offer or mini_offer) and not redirected
                                and not (paid or authorized)
                                and not (plain_chat_reply(m) and (confirms or creation_confirmation))):
                            if confirms >= 2:
                                raise TimeoutError(f"{account} 豆包反复要求确认，保留原会话核对：{text[:200]}")
                            if mismatch:
                                note_local_stop(m, "parameter_mismatch")
                                raise UpstreamReplyError("参数不符", mismatch, generation_started=False,
                                                         allow_account_retry=False)
                            doubao_video.check_direct_confirmation(
                                m, model=upstream_model, duration=duration, ratio=ratio,
                                on_block=request_audit.note_confirmation_guard)
                            if (fast_offer and doubao_handoff.clarification(m) and not confirms
                                    and any(not row["bot"] and not doubao_video.fast_ability_matches(
                                        row["chat_ability"], duration, ratio) for row in msgs)):
                                raise UpstreamReplyError("参数不符", "首轮输入规格与 Fast 请求不符，未确认",
                                                         generation_started=False, allow_account_retry=False)
                            contextual = (fast_offer and not confirms and not creation_confirmation
                                          and doubao_handoff.direct_creator_offer(msgs, delegation.receipt, conversation_id))
                            if contextual:
                                reply = doubao_handoff.creator_reply(delegation.receipt)
                                sent = send(m, reply, expected_pair=msgs)
                            else:
                                sent = send(m)
                            if sent:
                                creator_sent = contextual
                                if plain_chat_reply(m):
                                    creation_confirmation = True
                                    video_pushed = True
                                else:
                                    confirms += 1
                                _emit_note_text(on_poll, "豆包：已在原会话确认生成，等待视频创作回执")
                            continue
                        correction = "" if creator_sent else doubao_video.check_handoff(
                            m, model=display, duration=duration, ratio=ratio, attachments=len(images),
                            redirected=redirected, mismatch=mismatch)
                        if correction:
                            if correction_used:
                                raise UpstreamReplyError("创作参数未确认", f"已纠正过一次，仍未按 {display} 进入创作",
                                                         generation_started=False, allow_account_retry=False)
                            _emit_note_text(on_poll, f"豆包：{mismatch or role + '未进入视频创作'}，请求创作智能体核对 {display}")
                            if not send(m, correction):
                                continue
                            correction_used = redirected = True
                            responder.note(text, correction)
                            continue
                    if display == doubao_video.FAST and plain_chat_reply(m):
                        if confirms or creation_confirmation or authorized or paid:
                            # 普通助手的结束语可能先于创作代理到达。只复查一轮，绝不重发接管请求。
                            if (confirms and not (authorized or paid or creator_recheck)
                                    and _creator_handoff_at(dp, msgs, delegation)):
                                # 创作确认回显后普通助手可能抢先到达。冻结发送再读一次；
                                # 即使随后换成了新方案或授权卡，也绝不再代答。
                                creator_recheck = delegation.confirmed = True
                                video_trace.record("确认回显后普通助手回复", status="plain_after_creator", read_only=True)
                                _report_receipt(delegation, chain, msgs, on_poll=on_poll)
                                _emit_note_text(on_poll, "豆包：创作确认已回显，只读复查视频工具和委派回执")
                                continue
                            if creation_confirmation and not (confirms or authorized or paid):
                                if not handoff_rechecked:
                                    handoff_rechecked = True
                                    handled.discard(m["index"])
                                    _emit_note_text(on_poll, "豆包：接管后仍为普通回复，只读复查创作回执")
                                    continue
                                if re.search(r"(?:无法|不能|没有|未接入).{0,36}(?:执行生成|视频创作智能体|执行接口)", _compact(text)):
                                    raise DoubaoHandoffTimeout(
                                        f"{account} 视频创作智能体未接管，普通助手表示无法执行生成，保留原会话核对，未重复提交")
                            raise DoubaoHandoffTimeout(f"{account} 确认回复被普通对话接走，保留原会话核对，未重复提交")
                        if any(row["creation"] for row in msgs if row["bot"]):
                            continue
                        if mismatch and not (offers_only_prompt(text) and "时长" in mismatch):
                            raise UpstreamReplyError("参数不符", mismatch, generation_started=False,
                                                     allow_account_retry=False)
                        # 稳定读到同一轮后才处理；send 内还会复核临发送前的最新回执。
                        if m["index"] not in plain_seen:
                            plain_seen.add(m["index"])
                            handled.discard(m["index"])
                            continue
                        reply = _fast_plain_reply(m, pushed=video_pushed, ratio=ratio, duration=duration,
                                                  attachments=len(images))
                        if not send(m, reply):
                            continue
                        creation_confirmation = reply == CONFIRM_REPLY
                        video_pushed = True
                        note = "已发送一次「确认生成」请求接管" if creation_confirmation else "已重申原分镜和 Fast 要求"
                        _emit_note_text(on_poll, f"豆包：普通助手未调用视频工具，{note}，等待创作回执")
                        continue
                    if auth_card and paid_prompt:
                        request_audit.note_confirmation_guard("consent_card")
                        raise UpstreamReplyError("创作权限未确认", "素材授权和付费确认同时出现，未自动确认",
                                                 generation_started=False, allow_account_retry=False)
                    if auth_card:
                        # 卡片原文带「侵权」「违反」字样：先于拒稿分类处理。AI 优先时先请 AI 判断能否继续，
                        # AI 判结束 / 换号就照办；授权卡要点按钮，确认仍由程序完成
                        if dola_responder.ai_first() and not authorized:
                            _emit_note_text(on_poll, "豆包：AI 优先，正在请 AI 判断素材授权卡")
                            decision = asyncio.run(responder.decide(
                                text, situation="豆包弹出素材授权卡，需要点确认才继续生成"))
                            if decision and decision["action"] in ("stop", "switch_account"):
                                _emit_note_text(on_poll, f"豆包 AI 判断：{dola_responder.DECISION_ACTIONS[decision['action']]}，{decision['reason']}")
                                dola_responder.decision_reply(decision, text)
                        if not _confirm_authorization(send, msgs, m,
                                               authorized=authorized, model=upstream_model,
                                               duration=duration, ratio=ratio, images=images):
                            continue
                        authorized = True
                        _emit_note_text(on_poll, "豆包：已确认素材授权卡，等待生成")
                        continue
                    if (display == doubao_video.FAST and m["creation"] and not paid_prompt
                            and not looks_like_confirm_request(text) and not looks_like_quota_exhausted(text)):
                        # 创作代理未明确要求确认。交给通用代答会绕过上面的模型核对。
                        _emit_note_text(on_poll, "豆包：等待创作智能体给出 Fast 参数确认或受理回执，未自动代答")
                        continue
                    if (dola_responder.ai_first()
                            and not (plain_chat_reply(m) and (plain_pushes >= 2 or creation_confirmation or confirms))
                            and not (display == doubao_video.FAST and looks_like_confirm_request(text))
                            and not any(row["creation"] or row["generating"] for row in msgs if row["bot"])):
                        # 设置为「AI 优先」：文字话术先交给 AI；AI 判等待或不可用时，再走下面的程序规则。
                        # 付费确认、参数被改、只给提示词、已有创作记录仍由程序处理，AI 不能越过。
                        _emit_note_text(on_poll, "豆包：AI 优先，正在请 AI 判断上游回复")
                        # 参数被改、付费确认也先给 AI：AI 不能确认改动、不能同意付费（回复会被拦下），
                        # 判等待或失败时仍由下面的程序规则处理
                        situation = ""
                        if looks_like_paid_prompt(text, m["buttons"]):
                            situation = ("豆包要求使用付费额度继续；服务设置"
                                         + ("允许使用付费额度，判 wait 时程序会确认" if config.DOUBAO_ALLOW_PAID
                                            else "不允许付费，判 wait 时程序会结束本号的这次生成"))
                        decision = asyncio.run(responder.decide(text, situation=situation, mismatch=mismatch))
                        if situation and decision and decision["action"] == "reply":
                            decision = None           # 付费确认不发 AI 写的文字，按服务设置由程序处理
                        if decision and decision["action"] != "wait":
                            _emit_note_text(on_poll, f"豆包 AI 判断：{dola_responder.DECISION_ACTIONS[decision['action']]}，{decision['reason']}")
                            if (dola_responder.plain_switch() and plain_chat_reply(m) and decision["action"] == "stop"
                                    and decision["category"] not in ("content", "missing_input")):
                                # 普通助手说「调不了视频生成 / 去视频生成入口」：是这个号的网页端没开视频创作
                                # （2026-12-05 acc156 只有手机 App 能生成），暂停这个号、换号重试，不结束客户任务
                                raise VideoSkillUnavailableError(
                                    f"{account} 豆包由普通对话助手回复，未进入视频创作（AI 判断：{decision['reason']}）。"
                                    f"上游原文：{text[:1000]}")
                            reply = dola_responder.decision_reply(decision, text)   # 换号 / 结束在这里抛出
                            if reply:
                                if not send(m, reply):
                                    continue
                                if plain_chat_reply(m) and (video_pushed or offers_only_prompt(text)):
                                    # 只给提示词：AI 代替程序催直接生成；催过仍只给文字时 AI 换个说法再催一次
                                    video_pushed = True
                                    plain_pushes += 1
                                elif plain_chat_reply(m):
                                    creation_confirmation = True
                                _emit_note_text(on_poll, f"豆包：已 AI 代答：{reply}")
                                continue
                        elif not decision and responder.last_error:
                            _emit_note_text(on_poll, f"豆包：AI 判断失败（{responder.last_error[:80]}），改用程序规则")
                    # 草稿中的镜头时长不等于生成时长。只给文案时，下面的催生成会重述请求规格。
                    if mismatch and not (plain_chat_reply(m) and offers_only_prompt(text) and "时长" in mismatch):
                        if "时长" in mismatch and not plain_chat_reply(m):
                            raise UnsupportedDurationError(f"{mismatch}，未确认（不扣额度）")
                        raise UpstreamReplyError("参数不符", mismatch, generation_started=False, allow_account_retry=False)
                    if plain_chat_reply(m):
                        if confirms or creation_confirmation or authorized:
                            raise TimeoutError(
                                f"{account} 确认回复被普通对话接走，保留原会话核对，未重复提交：{text[:1000]}")
                        if any(row["creation"] or row["generating"] for row in msgs if row["bot"]):
                            _emit_note_text(on_poll, "豆包：已有创作记录，继续查询原会话")
                            continue
                        if looks_like_paid_prompt(text, m["buttons"]):
                            raise UpstreamReplyError("创作权限未确认", text[:1000],
                                                     generation_started=False, allow_account_retry=False)
                        if (wants_creation_confirmation(text) and not creation_confirmation
                                and not any(row["creation"] or row["generating"] for row in msgs if row["bot"])):
                            if not send(m):
                                continue
                            creation_confirmation = True
                            responder.note(text, CONFIRM_REPLY)
                            _emit_note_text(on_poll, "豆包：已确认视频创作，等待创作回执")
                            continue
                        # A completed answer offering only text has no active video task. Give
                        # a handoff one extra read, then temporarily pause this account.
                        if m["index"] not in plain_seen:
                            plain_seen.add(m["index"])
                            handled.discard(m["index"])
                            continue
                        # 只给了提示词（常追问要不要再优化 / 补负面提示词）：明确要求直接生成，只要求一次
                        if offers_only_prompt(text) and not video_pushed:
                            push = dola_responder.direct_video_reply(ratio, duration, len(images))
                            if not send(m, push):
                                continue
                            video_pushed = True
                            plain_pushes += 1
                            responder.note(text, push)
                            _emit_note_text(on_poll, f"豆包：普通对话只给了提示词，已要求直接生成视频：{push}")
                            continue
                        if video_pushed:
                            if not skill_handoff and plain_skill_handoff_candidate(text):
                                if not send(m):
                                    continue
                                skill_handoff = True
                                responder.note(text, CONFIRM_REPLY)
                                _emit_note_text(on_poll, "豆包：普通助手仍未切入视频创作，已发送「确认生成」触发创作代理")
                                continue
                            raise VideoSkillUnavailableError(
                                f"{account} 已要求豆包直接生成视频，仍由普通对话助手回复，未进入视频创作。上游原文：{text[:1000]}")
                        # 普通助手以提问收尾（例如问要不要发起生成）：先请 AI 判断，只代答一次；
                        # AI 识别到内容拒绝时直接结束，不能落入「视频技能未生效」换号。
                        decision = None
                        if dola_responder.enabled() and ends_with_question(text):
                            _emit_note_text(on_poll, "豆包：普通对话以提问收尾，正在请 AI 判断")
                            decision = asyncio.run(responder.decide(text))
                            reply = None
                            if decision:
                                _emit_note_text(on_poll, f"豆包 AI 判断：{dola_responder.DECISION_ACTIONS[decision['action']]}，{decision['reason']}")
                                if decision["action"] == "reply" or decision["category"] == "content":
                                    reply = dola_responder.decision_reply(decision, text)
                            if reply:
                                if not send(m, reply):
                                    continue
                                creation_confirmation = True
                                _emit_note_text(on_poll, f"豆包：已 AI 代答：{reply}")
                                continue
                        if not decision:
                            # AI 关闭或判断失败：程序规则只催一次（不能生成 / 追问细节 / 让选选项）
                            ruled = responder.rule(text)
                            if ruled and ruled["action"] == "reply":
                                if not send(m, ruled["reply"]):
                                    continue
                                video_pushed = True
                                plain_pushes += 1
                                _emit_note_text(on_poll, f"豆包：普通对话未开始生成，已程序代答：{ruled['reply']}")
                                continue
                        raise VideoSkillUnavailableError(
                            f"{account} 豆包由普通对话助手回复，未进入视频创作。上游原文：{text[:1000]}")
                    if paid_prompt:
                        if not config.DOUBAO_ALLOW_PAID:
                            raise DoubaoQuotaError(
                                f"{account} 豆包要求确认使用付费额度（未开启 DOUBAO_ALLOW_PAID，不走付费额度）")
                        if paid:
                            continue
                        if not send(m):
                            continue
                        paid = True
                        _emit_note_text(on_poll, "豆包：已按设置确认使用付费额度")
                        continue
                    if looks_like_quota_exhausted(text):
                        raise DoubaoQuotaError(f"{account} 豆包额度不足：{text[:200]}")
                    if looks_like_confirm_request(text):
                        if confirms >= 2:
                            raise TimeoutError(f"{account} 豆包反复要求确认，保留原会话核对：{text[:200]}")
                        if not send(m):
                            continue
                        # 二次读链发现旧消息失效时仍要核对下一条的全部参数。
                        redirected = False
                        confirms += 1
                        _emit_note_text(on_poll, f"豆包：已确认视频创作参数，等待 {display} 受理")
                        continue
                    decision = None
                    if dola_responder.enabled():
                        _emit_note_text(on_poll, "豆包：正在请 AI 判断上游回复")
                        decision = asyncio.run(responder.decide(text))
                    if not decision:
                        decision = responder.rule(text)
                        if not decision and dola_responder.enabled():
                            raise UpstreamReplyError("上游在等待回复",
                                f"豆包未开始生成，AI 判断失败（{responder.last_error}）：{text[:800]}",
                                generation_started=False)
                    if decision:
                        who = "程序" if decision.get("by") == "rules" else " AI "
                        _emit_note_text(on_poll, f"豆包{who}判断：{dola_responder.DECISION_ACTIONS[decision['action']]}，{decision['reason']}")
                        reply = dola_responder.decision_reply(decision, text)
                        if reply:
                            if not send(m, reply):
                                continue
                            _emit_note_text(on_poll, f"豆包：已{who}代答：{reply}")
                if not replied_any and time.time() - submitted_at > config.NO_ACK_SECONDS:
                    raise TimeoutError(
                        f"豆包 {config.NO_ACK_SECONDS} 秒内没有回应，保留原会话核对，未自动重发")
                time.sleep(poll if accepted else min(poll, 5))
        if not vid:
            if v3 and doubao_receipts.observed_stage(delegation.receipt.report) == "acknowledged":
                raise DoubaoHandoffTimeout(_NO_HANDOFF + "（已到等待时限）")
            waited = int((time.time() - submitted_at) // 60)
            raise TimeoutError(
                f"{account} 豆包等待出片超时：已等 {waited} 分钟仍未出片；豆包端可能仍在生成，"
                f"为避免重复扣额度不自动重提。豆包回执：{' | '.join(seen_texts)[-300:]}")

        from dola_pool.media import video_link
        from dola_pool.dialogue.work_reply import video_models
        source = _delivery_source(chain, delegation, vid)
        models = video_models(source)
        video_model = next((raw for raw in models
                            if doubao_threads.model_vid(json.loads(raw)) == str(vid)), "")
        sub_error = delegation.receipt.error()
        validation_error = "; ".join(filter(None, (
            _result_model_error(msgs, vid, display, delegation),
            f"参考图未用于生成：{reference_error}" if reference_error else "",
            sub_error,
            video_ratio_error(video_model, ratio))))
        delegated = {"doubao_receipt": delegation.receipt.report}
        if delegation.read_only:
            delegated["delegated_video"] = True
        policy, req_unwm = video_link.resolve_policy(model, requested=delivery_policy,
                                                     require_unwatermarked=require_unwatermarked)
        if policy == "link_only":
            delivered = _deliver_link_only(
                dp, session, ctx, conversation_id, vid, duration, video_model, validation_error,
                account=account, require_unwatermarked=req_unwm,
                no_watermark_setting=no_watermark, doubao_paid=paid,
                source_origin="doubao_official_download",
                source_strategy=source_strategy,
                allow_source_fallback=allow_source_fallback,
            )
            _emit_note_text(on_poll, "豆包：视频已生成，官方仅直链校验通过")
            return {
                **delivered, **delegated,
                "account": account,
                "conversation_id": conversation_id,
                "duration": duration,
                "model": upstream_model,
                "pure_api": True,
                "site": sites.DOUBAO,
                "no_watermark_setting": no_watermark,
                "doubao_paid": paid,
                "credits_used": None,
                "credits_left": None,
            }
        if policy == "link":
            for vm_str in models:
                vm = json.loads(vm_str)
                if doubao_threads.model_vid(vm) != str(vid):
                    continue
                with video_link.policy_scope("link"):
                    linked = asyncio.run(video_link.from_model(vm_str, account, conversation_id))
                if linked:
                    if clip_is_short(linked["video_duration"], duration):
                        validation_error = "; ".join(filter(None, (validation_error,
                            f"豆包实际生成 {linked['video_duration']:.1f} 秒（请求 {duration} 秒），已保留成片，未补做")))
                    _emit_note_text(on_poll, "豆包：视频已生成，高码率直链交付")
                    return {**linked, **delegated, "duration": duration, "model": upstream_model, "pure_api": True,
                            "validation_error": validation_error,
                            "site": sites.DOUBAO, "unwatermarked": bool(no_watermark),
                            "no_watermark_setting": no_watermark, "doubao_paid": paid,
                            "credits_used": None, "credits_left": None}
                break
        out_dir = Path(output_dir or config.DOWNLOAD_DIR)
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{account}_{uuid.uuid4().hex[:12]}.mp4"
        try:
            delivered = _deliver(dp, session, ctx, conversation_id, vid, source, out_path, duration, validation_error, policy=policy)
        except OfficialDeliveryError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TimeoutError(f"{account} 视频已生成但交付失败，保留原会话取回，不重新生成：{redact_error(exc, limit=200)}") from None
        if delivered.get("delivery") == "link":
            _emit_note_text(on_poll, "豆包：视频已生成，官方下载直链交付")
        actual = delivered.get("video_duration") or _media_duration(Path(delivered["local_path"]))
        if clip_is_short(actual, duration):
            validation_error = "; ".join(filter(None, (validation_error,
                f"豆包实际生成 {actual:.1f} 秒（请求 {duration} 秒），已保留成片，未补做")))
        return {
            **delivered, **delegated,
            "account": account,
            "conversation_id": conversation_id,
            "duration": duration,
            "model": upstream_model,
            "pure_api": True,
            "site": sites.DOUBAO,
            # 下载接口对没关水印的号也会给「无水印」地址，但画面里照样有「豆包AI生成」：以号的设置为准
            "unwatermarked": bool(delivered["unwatermarked"] and no_watermark),
            "no_watermark_setting": no_watermark,
            "doubao_paid": paid,
            "validation_error": validation_error,
            "credits_used": None,
            "credits_left": None,
        }
    except Exception as exc:
        video_trace.record("生成异常", exception=type(exc).__name__, read_only=delegation.read_only,
                           codes=upstream_error.normalize(getattr(exc, "upstream_error", None) or diagnostic))
        if (v3 and isinstance(exc, DoubaoHandoffTimeout)
                and not delegation.receipt.trial.get("clarification_blocked_at")):
            delegation.receipt.note_handoff("handoff_stalled_at", time.time())
        _notify_receipt(delegation.receipt, on_poll)
        if getattr(exc, "failure_code", None):
            _emit_note_text(on_poll, f"豆包：{getattr(exc, 'category', '回执异常')}，错误码 {exc.failure_code}")
        if delegation.read_only and isinstance(exc, UpstreamReplyError):
            exc.allow_account_retry = False
            if isinstance(exc, OfficialDeliveryError):
                exc.delegated_video = True
        if delegation.read_only and not isinstance(exc, UpstreamReplyError):
            # 已受理后协议解析、下载等异常也不能交给号池的通用换号重试。
            if not isinstance(exc, TimeoutError):
                timeout_error = DoubaoReadTimeout(f"豆包后台视频任务回执异常，保留原会话只读取回（{type(exc).__name__}）")
                timeout_error.delegation = delegation
                raise timeout_error from None
            if type(exc) is TimeoutError:
                # asyncio 在转交线程池原生 TimeoutError 时会新建异常，丢失只读取回所需的委派凭据。
                wrapped = DoubaoReadTimeout(*exc.args)
                vars(wrapped).update(vars(exc))
                wrapped.delegation = delegation
                upstream_error.attach(wrapped, diagnostic)
                raise wrapped from None
            exc.delegation = delegation
        upstream_error.attach(exc, diagnostic)
        raise
    finally:
        session.close()


def fetch_conversation_video(cookie_state_path, conversation_id: str, *, proxy: str = "",
                             output_dir: str | Path | None = None, reference_count: int = 0,
                             duration: int | None = None, ratio: str | None = None,
                             delivery_policy: str | None = None,
                             require_unwatermarked: bool | None = None,
                             source_strategy: str | None = None,
                             allow_source_fallback: bool | None = None,
                             account: str = "",
                             expected_model: str | None = None, expected_vid: str | None = None,
                             delegation: doubao_threads.Delegation | None = None) -> dict:
    """超时任务取回：只查已有会话，出片后按任务交付策略交付，不重新生成或回复确认。"""
    from dola_pool.media import video_link
    dp = _site()
    _load_state(Path(cookie_state_path))
    session, ctx, _ = _session(dp, cookie_state_path, proxy)
    try:
        delegation = delegation or doubao_threads.Delegation()
        delegation.receipt.expect(set(), reference_count, duration=duration, ratio=ratio)
        # 无码失败和普通助手文字都可能先于真正的成片卡出现。再读一次原会话，
        # 两次之间保留受理、模型和冲突凭据。仅凭不同轮次的两条回复不能判终态。
        previous = None
        for check in range(2):
            try:
                main = dp.fetch_single_chain(session, ctx, conversation_id)
            except Exception as exc:
                video_trace.record("取回读链异常", exception=type(exc).__name__, read_only=True)
                if not delegation.read_only:
                    raise
                main = {}
            chain, msgs, all_vids, failed = _video_snapshot(dp, session, ctx, conversation_id, main, delegation)
            target = str(expected_vid or "").strip() or (all_vids[0] if len(all_vids) == 1 else "")
            handoff_at = (_creator_handoff_at(dp, msgs, delegation)
                          if expected_model == doubao_receipts.FAST_ID and not (failed or all_vids or expected_vid) else 0)
            # 取回时兼容旧短确认和原方案确认。前台仍须处理创作助手随后发出的授权卡。
            if handoff_at:
                delegation.confirmed = True
            receipt = _report_receipt(delegation, chain, msgs, target)
            latest = next((m for m in reversed(msgs) if m["bot"]), {})
            uncertain = None
            observation = None
            decline = None
            if failed and not failed["code"] and failed["category"] == "上游生成失败":
                uncertain = failed["identity"]
            elif handoff_at:
                if isinstance(main, dict) and main.get("status_code") in (0, "0"):
                    decline = doubao_handoff.direct_decline(msgs, _iter_raw_messages(main),
                                                            delegation.receipt, conversation_id)
                uncertain = (handoff_at, latest["message_id"], latest["index"], latest["text"], decline)
            elif not all_vids and not failed and not expected_vid and delegation.read_only:
                observation = _after_ack_observation(msgs, delegation)
                uncertain = observation
            elif (not all_vids and not failed and expected_model == doubao_receipts.FAST_ID
                  and not delegation.read_only and plain_chat_reply(latest)
                  and not any(m["bot"] and _creation_accepted(m) for m in msgs)
                  and not wants_authorization(latest) and reply_failure(latest["text"]) != "内容拒绝"):
                uncertain = (latest["message_id"], latest["index"], latest["text"])
            prior = delegation.receipt.decline_observation
            if prior and decline != prior[0]:
                delegation.receipt.decline_observation = None
            if not uncertain or uncertain == previous:
                break
            if check:
                return {"status": "pending", "local_path": "", "final": False,
                        "detail": "原会话回执发生变化，继续只读核对", "conversation_id": conversation_id}
            previous = uncertain
            time.sleep(min(5, config.DOUBAO_POLL_INTERVAL))
        v3 = delegation.receipt.trial.get("version") == 3
        reference_error = creation_reference_error(
            msgs, bool(reference_count or any(m.get("references") for m in msgs if not m["bot"])), redact=v3)
        want_vid = str(expected_vid or "").strip()
        policy, req_unwm = video_link.resolve_policy(expected_model or "doubao-seedance-2.0-mini",
                                                     requested=delivery_policy,
                                                     require_unwatermarked=require_unwatermarked)
        if want_vid:
            if want_vid in all_vids:
                vid = want_vid
            elif all_vids:
                raise OfficialDeliveryError(
                    f"原会话中的视频标识（{'、'.join(all_vids[:3])}）与原任务（{want_vid}）不一致，已保留原任务，禁止覆盖",
                    delivery_status="link_unavailable", watermark_status="unknown",
                    watermark_reason="会话返回的视频标识与原任务不一致",
                    source_origin="doubao_official_download", account=account,
                    conversation_id=conversation_id, doubao_download_vid=want_vid,
                    validation_error=(f"参考图未用于生成：{reference_error}" if reference_error else ""),
                )
            else:
                vid = ""
        elif (delegation.read_only or delegation.receipt.trial) and len(all_vids) > 1 and policy != "link_only":
            return {"status": "failed", "local_path": "", "final": True,
                    "detail": "委派会话返回多个视频，未自动选择或重提", "conversation_id": conversation_id}
        elif policy == "link_only" and len(all_vids) > 1:
            raise OfficialDeliveryError(
                f"原会话包含多个视频标识（{'、'.join(all_vids[:3])}），且任务缺少原视频标识，无法唯一确认原片",
                delivery_status="link_unavailable", watermark_status="unknown",
                watermark_reason="会话存在多个候选视频，无法唯一确认原片",
                source_origin="doubao_official_download", account=account,
                conversation_id=conversation_id,
                validation_error=(f"参考图未用于生成：{reference_error}" if reference_error else ""),
            )
        else:
            vid = all_vids[0] if all_vids else ""
        texts = [m["text"] for m in msgs if m["bot"] and m["text"]]
        if v3:
            texts = [doubao_plan.review_text(t) for t in texts]
        detail = " | ".join(texts)[-300:]
        if vid:
            from dola_pool.dialogue.work_reply import video_models
            source = _delivery_source(chain, delegation, vid)
            vm = next((raw for raw in video_models(source)
                       if doubao_threads.model_vid(json.loads(raw)) == vid), "")
            sub_error = delegation.receipt.error()
            expected = sites.doubao_spec(expected_model or "")
            errors = [_result_model_error(msgs, vid, expected[3] if expected else "", delegation),
                      f"参考图未用于生成：{reference_error}" if reference_error else "",
                      sub_error,
                      video_ratio_error(vm, ratio)]
            if policy == "link_only":
                try:
                    no_wm = watermark_off(dp, session, ctx)
                except Exception:  # noqa: BLE001
                    no_wm = None
                delivered = _deliver_link_only(
                    dp, session, ctx, conversation_id, vid, duration, vm,
                    "; ".join(filter(None, errors)), account=account,
                    require_unwatermarked=req_unwm, no_watermark_setting=no_wm,
                    source_origin="doubao_official_download",
                    source_strategy=source_strategy,
                    allow_source_fallback=allow_source_fallback,
                )
                return {**delivered, "doubao_receipt": receipt, "status": "succeeded", "final": False,
                        "detail": detail, "conversation_id": conversation_id}
            out_dir = Path(output_dir or config.DOWNLOAD_DIR)
            out_dir.mkdir(parents=True, exist_ok=True)
            delivered = _deliver(dp, session, ctx, conversation_id, vid, source,
                                 out_dir / f"recovered_{uuid.uuid4().hex[:12]}.mp4", duration,
                                 "; ".join(filter(None, errors)), policy=policy)
            delivered.pop("download_url", None)
            if delegation.read_only:
                delivered["doubao_download_vid"] = vid
            actual = delivered.get("video_duration")
            if not actual and duration:
                actual = _media_duration(Path(delivered["local_path"]))
            if duration and clip_is_short(actual, duration):
                errors.append(f"豆包实际生成 {actual:.1f} 秒（请求 {duration} 秒），已保留成片，未补做")
            return {**delivered, "doubao_receipt": receipt, "status": "succeeded", "final": False,
                    "validation_error": "; ".join(filter(None, errors)),
                    "detail": detail, "conversation_id": conversation_id}
        latest = next((m for m in reversed(msgs) if m["bot"]), {})
        last = latest.get("text", "")
        plan_unavailable = bool(latest.get("finished") and looks_like_plan_unavailable(last))
        plain_chat = plain_chat_reply(latest) and not any(m["bot"] and _creation_accepted(m) for m in msgs)
        if plain_chat:
            plan_unavailable = False
        if handoff_at and not (receipt["tool"] or receipt["model"] or receipt["has_video"] or delegation.usage_models):
            # 普通助手口头承诺后，真实工具卡可能迟到。重启和首次取回使用同一时间窗。
            expired = 0 < config.DOUBAO_HANDOFF_SECONDS <= time.time() - handoff_at
            video_trace.record("核对创作接管", elapsed_seconds=round(time.time() - handoff_at, 1),
                               window_seconds=config.DOUBAO_HANDOFF_SECONDS, expired=expired, read_only=True)
            if delegation.receipt.direct_activity:
                expired = False
            elif decline:
                # 首次查到旧回执也从现在开始计时。断网等长时间空白不能算作连续观察。
                now = monotonic()
                since = prior[1] if prior and 0 <= now - prior[2] <= 300 else now
                delegation.receipt.decline_observation = (decline, since, now)
                if expired and now - since >= doubao_handoff.DECLINE_WATCH_SECONDS:
                    delegation.receipt.report = {**receipt, "direct_stop": "tool_unavailable"}
                    return {"status": "tool_unavailable", "final": True, "local_path": "",
                            "detail": "原会话明确无法调用视频工具，持续复查未见受理或成片",
                            "conversation_id": conversation_id}
                expired = False
            return {"status": "acceptance_unconfirmed" if expired else "pending", "final": expired,
                    "local_path": "", "detail": _NO_HANDOFF, "conversation_id": conversation_id}
        # 确认请求断线后，旧提案可能还停留在原处。等待迟到的工具卡，不能推断已确认。
        trial = delegation.receipt.trial
        if (trial.get("intent_at") and not delegation.read_only and not failed and latest
                and latest["index"] == trial.get("offer_index") and latest["agent_name"] == trial.get("offer_role")
                and not reference_error and not reply_failure(last)
                and doubao_plan.matches_offer(latest, trial["strategy"], duration, ratio, reference_count,
                                              trial.get("version"))):
            return {"status": "pending", "local_path": "", "final": False,
                    "detail": "确认回执不明，继续只读核对原会话", "conversation_id": conversation_id}
        # 停在确认 / 付费追问 / 模型锁 / 额度 / 拒稿上：没人回话就永远不会出片（也没扣额度），不用再盯
        if delegation.read_only and not failed:
            refusal, quota = _delegated_refusal(msgs, delegation)
            if v3 and refusal:
                # 后台拿到的最终拒绝取代暂时未接管的判断。仅持久化类别，不保存拒绝原文。
                reason = ("material" if material_refusal(refusal) else
                          "content" if reply_failure(refusal) == "内容拒绝" else "quota" if quota else "unavailable")
                delegation.receipt.note_handoff("terminal_refusal", reason)
            if observation and observation[0] == "prompt" and not refusal:
                return {"status": "failed", "local_path": "", "final": True,
                        "detail": "需要补充信息；" + _MISSING_VIDEO_PROMPT, "conversation_id": conversation_id}
            waiting = ("后台视频任务已委派，继续查原会话和子线程" if delegation.active
                       else "已确认通用任务，继续查原会话等待后台回执")
            if v3 and doubao_receipts.observed_stage(receipt) == "acknowledged":
                if (latest and doubao_handoff.clarification(latest)
                        and latest["index"] > trial.get("followup_index", trial.get("offer_index", 0))):
                    delegation.receipt.note_handoff("clarification_blocked_at", time.time())
                    waiting = "创作助手再次询问参数，取回阶段仅查询原会话，不发送任何确认"
                elif observation and observation[0] == "promise":
                    delegation.receipt.note_handoff("plain_promise_at", time.time())
                    waiting = "普通助手仅文字回应，继续只读查片"
                else:
                    waiting = _NO_HANDOFF if observation else "确认已送达，尚未观察到视频工具，继续只读查片"
            return {"status": "failed" if refusal else "pending", "local_path": "", "final": bool(refusal),
                    "detail": (doubao_plan.review_text(refusal) if v3 and refusal else refusal)[:300] or waiting,
                    "conversation_id": conversation_id, **quota, **upstream_error.failure_fields(latest)}
        if failed:
            stage = doubao_video.review_stage(failed["text"]) if failed["category"] == "内容拒绝" else failed["category"]
            prefix = f"fail_code={failed['code']}；" if failed["code"] else ""
            detail = f"{prefix}{stage}；{detail}"     # 放最前：落库时只截取开头
        waiting_auth = wants_authorization(latest) and not any(m["generating"] for m in msgs if m["bot"])
        user_index = max((m["index"] for m in msgs if not m["bot"]), default=-1)
        refused = (latest.get("finished") and latest["index"] > user_index and (
            reply_failure(last) == "内容拒绝" or (not latest["tools"] and material_refusal(last))))
        if refused and not failed and not waiting_auth:
            stage = "素材合规" if material_refusal(last) else doubao_video.review_stage(last)
            detail = f"{stage}；{detail}"
        elif (v3 and not failed and not waiting_auth and latest.get("finished") and latest["index"] > user_index
              and not latest["tools"] and doubao_plan.generation_declined(last)):
            refused = True
            detail = f"上游拒绝生成；{detail}"
        if waiting_auth:
            detail = f"停在素材授权确认，未生成；{detail}"
        final = bool(failed or refused or waiting_auth or (
            reference_error and not any(m["generating"] for m in msgs if m["bot"])))
        final = final or bool(last) and (plain_chat or plan_unavailable or looks_like_model_locked(last) or looks_like_quota_exhausted(last)
                                or looks_like_paid_prompt(last) or dp.looks_like_content_refusal(last)
                                or (looks_like_confirm_request(last) and not looks_like_accepted(last)))
        quota = failed["quota"] if failed else {}
        if final and not failed and latest.get("index", -1) > user_index:
            quota = _video_quota_evidence(latest)
        return {"status": "failed" if final else "pending", "local_path": "", "final": final,
                "detail": detail, "conversation_id": conversation_id, **quota,
                "plan_unavailable": plan_unavailable,
                **upstream_error.failure_fields(failed or latest)}
    finally:
        session.close()
