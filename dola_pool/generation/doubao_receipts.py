"""豆包视频实际执行凭据。D+ v3 另存脱敏后的确认文本，不保存原始结构块。"""
from __future__ import annotations

import hashlib
import json
import re

from dola_pool.dialogue import doubao_plan, doubao_video as video, upstream_error
from dola_pool.dialogue.generation_errors import UpstreamReplyError

FAST_ID = doubao_plan.FAST_ID
THROTTLE_CODES = {"710022004", "710022002", "429"}
TOOLS = {"image_to_video", "video_generation", "text_to_video"}
AGENTS = {"Agent-Creation", "Agent-GeneralTask"}
_WEB = r"(?:从|在|通过)?(?:联网|网络|网上|全网|在线|互联网|站外|外网|图库|第三方|外部)(?:上)?"
_LOOKUP = r"(?:搜图|搜索|检索|查找|搜集|寻找|搜寻|下载|获取|搜)"
# 同一短句内捕获“搜索合适的背景图”“使用网络图片”等，不能只列举固定修饰词。
_PICTURE_SEARCH = (
    rf"{_WEB}{_LOOKUP}|(?:{_LOOKUP}|{_WEB})[^，,。；;、！？!?]{{0,24}}?(?:图|素材|照片|相片)"
    r"|网图|搜图|image_search"
)
_NUMERALS = str.maketrans("零一二两三四五六七八九", "01223456789")


def reference_instruction(count):
    if not count:
        return ""
    return (f"请由视频创作智能体优先使用多图参考图生视频（image_to_video），"
            f"按上传顺序绑定全部 {count} 张原参考图，逐图对应原分镜。"
            "禁止联网搜图、替换、增删参考图或改用纯文字生成。无法全部使用时请停止并说明。")


def _decode(value, kind):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return kind()
    return value if isinstance(value, kind) else kind()


def records(ext):
    return [t for t in _decode(ext.get("ai_creation_tool_list"), list) if isinstance(t, dict)]


def searched(t):
    value = t.get("tool_name_list")
    names = _decode(value, list) or ([value] if isinstance(value, str) else [])
    return any(str(n).strip().lower() == "image_search" for n in [t.get("tool_name"), *names])


def guard_offer(text, count):
    """只拦截明确换图或少用图的方案，不把镜头中出现的角色数当作附件数。"""
    if not count:
        return
    clean = video.offer_constraints(text)
    # 只消去独立的否定承诺，不能把「不得不联网搜图」中的后半句抹掉。
    clean = re.sub(r"(^|[（(，,、。；;：:！!])(?:我(?:会)?|本次)?(?:不(?:会|要|再|允许)?|禁止|无需|避免|严禁)"
                   r"(?:使用|进行|调用|用|采用|引入)?(?:" + _PICTURE_SEARCH + ")", r"\1", clean, flags=re.I)
    # 即使前文确认了全部张数，也要检查后文的选图限制。不能把“一张桌子”当成一张原图。
    counts = re.findall(r"([\d零一二两三四五六七八九十]+)张(?:原始?|上传的?)?(?:参考图|素材|图|[，。；,;]|$)", clean)
    wrong = any(n.translate(_NUMERALS) != str(count) for n in counts)
    subset = count > 1 and re.search(
        r"(?:只|仅)(?:会|将)?(?:使用|选用|采用|保留|取|用|绑定)(?:其中|前|后|第|部分|首图|首张|最后|尾图|图[一二三四五六七八九\d])"
        r"|(?:舍弃|排除|跳过)(?:参考)?图[一二三四五六七八九\d]", clean)
    # 普通助手首轮也会直接问「是否确认生成」，此时没有后续方案核对兜底。
    changed = re.search(
        r"文生视频|text[_-]?to[_-]?video|(?:改为|改用|改成|切换到?)纯?(?:文字|文本)生成"
        r"|(?:替换|更换|增删|改用|换用)[^，,。；;、！？!?]{0,12}(?:图|素材|照片)", clean, re.I)
    if wrong or subset or changed or re.search(_PICTURE_SEARCH, clean, re.I):
        raise UpstreamReplyError("参考图不可用", "上游方案存在少图、换图、搜图或改用文生视频的冲突，停止确认及重提",
                                 generation_started=False, allow_account_retry=False)


def uris(obj):
    found = set()
    if isinstance(obj, dict):
        uri = obj.get("uri")
        if isinstance(uri, str) and uri.strip():
            found.add(uri.strip())
        for child in obj.values():
            found.update(uris(child))
    elif isinstance(obj, list):
        for child in obj:
            found.update(uris(child))
    return found


def _creations(raw):
    from dola_pool.generation.doubao_threads import creation_items
    return [item for block in raw["content_block"] if isinstance(block, dict)
            for item in creation_items(block.get("content") or {})]


def _scope(raw):
    return str(raw.get("conversation_id") or ""), str(raw.get("thread_id") or "")


def _binding_fields(raw):
    detail = _decode(raw, dict)
    if not detail and raw and raw not in ("{}", "null"):
        yield None
        return
    for field in ("ref_images", "ref_resources"):
        value = detail.get(field)
        if isinstance(value, str) and value.strip():
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                yield None
                continue
        if value:
            # 读不出标识不等于未披露。不同字段不能拼成完整匹配。
            yield uris(value) or None


def _bindings(cards, vid, owners, details):
    """同一会话及线程内按创作 ID 跨轮核对，明细与成片卡可先后到达。"""
    from dola_pool.generation.doubao_threads import video_id
    for raw, items in cards:
        for item in items:
            key = str(item.get("id") or "")
            owner = video_id(item)
            if key and owner:
                owners.setdefault((_scope(raw), key), set()).add(owner)
            if vid and owner == vid:
                yield from _binding_fields(item.get("gen_detail"))
    for raw, items in cards:
        payload = _decode(raw.get("ext"), dict).get("user_creation")
        entries = _decode(payload, dict)
        if vid and not entries and payload and payload not in ("{}", "null") and any(video_id(i) == vid for i in items):
            yield None
        # 无创作 ID 时仅允许原视频卡自身的一对一回执，不能借用另一条消息。
        inline = (vid and len(items) == 1 and video_id(items[0]) == vid
                  and not items[0].get("id") and len(entries) == 1)
        for key, entry in entries.items():
            identity = (_scope(raw), str(key))
            record = _decode(entry, dict)
            groups = list(_binding_fields(record.get("ref_content")))
            if not record and entry and entry not in ("{}", "null"):
                groups.append(None)
            if inline:
                if not owners.get(identity, set()) - {vid}:
                    yield from groups
            elif key and groups:
                # 同一消息会被重复拉取。仅在本次尝试的内存中保留各组，不拼接子集。
                details.setdefault(identity, set()).update(frozenset(g) if g else None for g in groups)
    for identity, targets in owners.items():
        if vid in targets:
            if len(targets) > 1:
                yield None
            else:
                yield from details.get(identity, ())


def _card_text(raw):
    parts = []
    for block in raw["content_block"]:
        content = block.get("content") if isinstance(block, dict) else None
        text = content.get("text_block") if isinstance(content, dict) else None
        if isinstance(text, dict) and isinstance(text.get("text"), str):
            parts.append(text["text"])
    return re.sub(r"[\s*]+", "", "".join(parts))


def denies_originals(text):
    """只认明确未使用原图的陈述，排除条件句、图外素材及图内文字等局部否定。"""
    value = re.sub(r"(?:如果|若|假如|当(?!前))[^，,。；;]*", "", video.offer_constraints(text or ""))
    image = r"(?:原参考图|参考图片?|上传的图片|参考素材|原图)(?!片|以外|之外|外的|中|上|里|内|的)"
    negative = r"(?:未(?:能)?|没有|没能|无法|不能)"
    use = r"(?:实际|成功|全部|完整)?(?:使用|用到|用上|采用|引用|用于|绑定)"
    return bool(re.search(rf"{negative}{use}[^，,。；;？?]{{0,18}}?{image}|{image}(?:并)?{negative}被?{use}", value))


def _execution_conflict(text, count):
    """只识别执行回执主动报告的用图变更，普通描述和缺少声明都不影响交付。"""
    for clause in re.split(r"[，,。；;：:！!]", video.offer_constraints(text)):
        if re.match(r"(?:本次|视频)?(?:实际|已经|已)?(?:改用文生视频|替换了?(?:原图|参考图))", clause):
            return True
        if count > 1 and re.match(r"(?:实际|已经|已)?(?:仅|只)(?:使用|采用|用)"
                                  r"(?:[前后][\d一二两三四五六七八九]+张(?:原图|参考图|$)|部分(?:原图|参考图))", clause):
            return True
        used = re.match(r"(?:已按(?:照)?|实际使用|按顺序绑定全部)([\d一二两三四五六七八九]+)张(?:原)?参考图", clause)
        if used and used[1].translate(_NUMERALS) != str(count):
            return True
    return False


class Receipt:
    """每个会话独立累积。精简的轮询快照不能抹掉已见的降档、搜图或不匹配证据。"""
    def __init__(self):
        self.expected = set()
        self.upload_order = []
        self.count = 0
        self.duration = None
        self.ratio = None
        self.agent = ""
        self.tools = set()
        self.models = set()
        self.search = False
        self.input_conflict = False
        self.has_video = False
        self.conflict_matches = None
        self.deferred_bindings = {}
        self.creation_owners = {}
        self.creation_details = {}
        self.confirmed = False
        self.submitted_count = 0
        self.unreadable = False
        self.previous = {}
        self.report = {}
        self.trial = {}

    def restore(self, report):
        """重启后仅继承同一尝试的已知凭据，绑定通过必须重新从原图核验。"""
        if self.report or not report:
            return
        self.models.update(set(str(report.get("model", "")).split(" / ")) & {video.FAST, video.MINI})
        self.tools.update(set(str(report.get("tool", "")).split(" / ")) & TOOLS)
        self.search = report.get("binding") == "search"
        self.input_conflict = report.get("binding") == "mismatch"
        self.has_video = bool(report.get("has_video"))
        self.submitted_count = report.get("submitted_count", 0)
        self.unreadable = bool(report.get("unreadable"))
        if self.input_conflict:
            self.conflict_matches = report.get("matched", 0)
        self.agent = report.get("agent", "") if report.get("agent") in AGENTS else ""
        self.previous = report
        if isinstance(report.get("trial"), dict):
            self.trial = dict(report["trial"])

    def expect(self, uploaded, count, *, duration=None, ratio=None):
        self.duration = self.duration or duration
        self.ratio = self.ratio or ratio
        if uploaded:
            if self.expected and self.expected != uploaded:
                self.input_conflict = True
            elif not self.expected:
                self.expected = set(uploaded)
        self.count = self.count or count or len(self.expected)

    def observe(self, raws, msgs, delegated, vid=""):
        from dola_pool.generation.doubao_threads import video_id

        for m in msgs:
            if not m["bot"] or (vid and m["vids"] and vid not in m["vids"]):
                continue
            if m.get("agent_name") in AGENTS:
                self.agent = m["agent_name"]
            elif not self.agent and m.get("agent_name") == "豆包":
                self.agent = "普通助手"
            # 实际模型仅取工具、用量两种结构化证据，不能把口头承诺显示为 Fast。
            if m.get("usage_model") and (m["vids"] or not video.awaiting_confirmation(m["text"], m["buttons"])):
                self.models.add(m["usage_model"])
            for tool in m.get("tools", []):
                if tool["model"] and (tool["status"] == 4 or
                                      tool["model"] == video.MINI and tool["status"] in (1, 2, 3)):
                    self.models.add(tool["model"])
        if delegated:
            self.agent = "Agent-GeneralTask"
        cards = []
        for raw in raws:
            if str(raw.get("user_type")) != "2":
                continue
            ext = _decode(raw.get("ext"), dict)
            dispatch = False
            for block in raw["content_block"]:
                content = block.get("content") if isinstance(block, dict) else None
                card = content.get("generic_tool_block") if isinstance(content, dict) else None
                if isinstance(card, dict) and searched(card):
                    self.search = True
                task = content.get("complex_task_block") if isinstance(content, dict) else None
                if isinstance(task, dict) and task.get("thread_id") and str(task.get("status")) in ("2", "4"):
                    dispatch = True
            for t in records(ext):
                name = str(t.get("tool_name") or "").lower()
                if name in TOOLS and str(t.get("status")) in {"1", "2", "3", "4", "5"}:
                    self.tools.add(name)
                if searched(t):
                    self.search = True
            if self.count:
                items = _creations(raw)
                cards.append((raw, items))
                if str(ext.get("is_finish", "1")).lower() in ("1", "true"):
                    text = _card_text(raw)
                    execution = dispatch or (vid and any(video_id(item) == vid for item in items))
                    if denies_originals(text) or (execution and _execution_conflict(text, self.count)):
                        self.input_conflict = True

        bindings = list(_bindings(cards, vid, self.creation_owners, self.creation_details))
        if None in bindings:
            self.unreadable = True
            bindings = [group for group in bindings if group]
        expected = self.expected
        self.has_video |= bool(vid)
        # 原会话取回时用户上传消息也可能晚于成片。先按 VID 分开暂存各字段，
        # 等原图齐全后逐组核对，不能用新快照覆盖早先的外图或部分绑定。
        if vid and self.count:
            if len(expected) == self.count:
                bindings.extend(self.deferred_bindings.pop(vid, ()))
            elif bindings:
                self.deferred_bindings.setdefault(vid, set()).update(map(frozenset, bindings))
        matched = min((len(expected & group) for group in bindings), default=0)
        if self.count and len(expected) == self.count and any(group != expected for group in bindings):
            self.input_conflict = True
            self.conflict_matches = matched if self.conflict_matches is None else min(self.conflict_matches, matched)
        if self.conflict_matches is not None:
            matched = self.conflict_matches
        if not self.count:
            state = "none"
        elif self.search:
            state = "search"
        elif self.input_conflict or "text_to_video" in self.tools:
            state = "mismatch"
        elif not self.has_video:
            state = "pending"
        elif not bindings or len(expected) != self.count or self.unreadable:
            state = "unknown"
        else:
            state = "verified"
        self.report = {"agent": self.agent, "confirmed": self.confirmed, "tool": " / ".join(sorted(self.tools)),
                       "model": " / ".join(sorted(self.models)), "delegated": bool(delegated),
                       "binding": state, "matched": matched, "expected": self.count, "has_video": self.has_video,
                       "submitted_count": self.submitted_count, "unreadable": self.unreadable}
        if vid and self.count:
            self.report["video_identity"] = hashlib.sha256(vid.encode()).hexdigest()
        if self.trial:
            if vid and self.upload_order:
                orders = {_listed_order(item, self.upload_order) for _, items in cards
                          for item in items if video_id(item) == vid}
                previous = self.trial.get("listed_order")
                self.trial["listed_order"] = next((s for s in ("duplicate", "different", "reordered", "same")
                                                  if s in orders or s == previous), "unknown")
            doubao_plan.observe(self.trial, msgs, delegated, vid)
            self.report["trial"] = {**self.trial, "turns": list(self.trial["turns"])}
        return self.report

    def note_handoff(self, key, value):
        """两轮快照之间发现的交接结果，要同时保留在内存和供恢复落库的回执中。"""
        self.trial.setdefault(key, value)
        self.report = {**self.report, "trial": dict(self.trial)}

    def fast_error(self):
        if video.MINI in self.models:
            return "实际模型回执含 Mini，无法按 Fast 交付，未重提"
        if self.models != {video.FAST}:
            return "缺少 Fast 工具或用量回执，实际模型待核验，未重提"
        return ""

    def error(self):
        """只拦截明确的搜图或原图冲突。缺少逐图明细仅记录为 unknown。"""
        state = self.report.get("binding")
        if state == "search":
            return "检测到联网搜图（image_search），已拦截交付，未重提"
        if state == "mismatch":
            return f"实际参考图与全部原图不匹配（交集 {self.report['matched']}/{self.count}），已拦截交付"
        return ""


def _listed_order(item, originals):
    listed = _decode(_decode(item.get("gen_detail"), dict).get("ref_images"), list)
    if not all(isinstance(r, dict) and isinstance(r.get("uri"), str) for r in listed):
        return "unknown"
    return doubao_plan.reference_sequence([r["uri"].strip() for r in listed], originals)


def history(value):
    return [row for row in _decode(value, list) if isinstance(row, dict)]


def latest_attempt(row):
    """不得把上一个账号的回执显示给新尝试。"""
    attempts = history(row.get("attempt_history"))
    if not attempts:
        return {}
    last = attempts[-1]
    if any(row.get(k) and last.get(k) != row[k] for k in ("account", "conversation_id")):
        return {}
    return last


def latest(row):
    return _decode(latest_attempt(row).get("doubao_receipt"), dict)


def public_dplus(row):
    if not row.get("doubao_chat_plan") or row.get("execution_mode") != "chat":
        return {}
    attempt = latest_attempt(row)
    return attempt if attempt.get("doubao_strategy") == doubao_plan.DPLUS else {}


def may_have_submitted(row):
    """中断清空账号、记录不完整或版本变化时也不能重发。工作号保持原恢复逻辑。"""
    if not row.get("doubao_chat_plan") or row.get("execution_mode") == "work":
        return False
    attempt = public_dplus(row)
    return bool(row.get("conversation_id") or attempt.get("submit_intent_at")
                or attempt.get("conversation_id") or (row.get("attempt") and not attempt))


def observed_stage(receipt):
    """按已保存的最高证据解释一次对话。确认送达、文本提示和实际工具分开记录。"""
    trial = _decode(receipt.get("trial"), dict)
    if receipt.get("has_video") or trial.get("video_at"):
        return "video_received"
    if trial.get("execution_at"):
        return "executing"
    if receipt.get("tool") or trial.get("tool_at"):
        return "tool_seen"
    if receipt.get("delegated") or trial.get("delegated_at"):
        return "delegated"
    if trial.get("post_ack_execution_notice"):
        return "execution_notice"
    if trial.get("intent_at"):
        return "acknowledged" if receipt.get("confirmed") and trial.get("reply_ack_at") else "confirmation_pending"
    if _decode(trial.get("review"), dict).get("kind") == "generation":
        return "plan_verified"
    if trial.get("conversation_at"):
        return "conversation"
    return None


def execution_stage(row):
    attempt = public_dplus(row)
    if not attempt:
        return None
    if row.get("status") == "completed" and row.get("validation_status") == "passed":
        return "delivered"
    receipt = _decode(attempt.get("doubao_receipt"), dict)
    stage = observed_stage(receipt)
    trial = _decode(receipt.get("trial"), dict)
    if (stage == "acknowledged" and trial.get("clarification_blocked_at") and not trial.get("terminal_refusal")
            and row.get("recover_state") == "watching"):
        return "awaiting_confirmation"
    return stage


def clarification_hint(trial):
    if trial.get("followup_ack_at"):
        return "已补充确认一次，上游仍在追问，不再自动回复。"
    reason = {"disabled": "AI 代答未配置或未开启", "unavailable": "AI 代答暂不可用",
              "invalid": "AI 未返回有效判断", "mismatch": "AI 核对的参数或原图用途不一致",
              "declined": "AI 未确认是同一条视频的启动询问", "redacted": "追问无法完整脱敏核对",
              "confirm": "复核时会话状态已变化"}.get(trial.get("clarification_verdict"), "未通过会话或参数复核")
    return f"豆包等待补充确认，{reason}，未发送。请核对原会话，勿重复提交。"


def refusal_text(attempt):
    """只认明确、完整的首轮拒绝；通用错误、标记或短快照不能单独说明拒绝。"""
    receipt = _decode(attempt.get("doubao_receipt"), dict)
    trial = _decode(receipt.get("trial"), dict)
    review = _decode(trial.get("review"), dict)
    text = review.get("text")
    if (review.get("kind") == "refusal_or_error" and review.get("finished")
            and not trial.get("intent_at") and not receipt.get("tool") and not receipt.get("has_video")
            and isinstance(text, str) and doubao_plan.generation_declined(text)):
        return text
    return ""


def failure_hint(row, stage):
    """对外仅提供固定建议，不返回原分镜、回执原文、账号或历史任务标识。"""
    if stage == "recovering" and execution_stage(row) == "awaiting_confirmation":
        return clarification_hint(latest(row)["trial"])
    if stage == "quota_exhausted":
        return "豆包已明确返回可用生成额度耗尽，无法继续本次生成。"
    if stage == "upstream_refused":
        if latest_attempt(row).get("repeated_refusal"):
            return "相同分镜和参考图连续收到相同拒绝，请检查素材和分镜，避免原样重复提交。"
        return "豆包在视频工具启动前拒绝生成，请检查参考图和分镜。"
    if stage == "plan_blocked":
        verdict = _decode(latest(row).get("trial"), dict).get("first_verdict")
        if verdict in ("disabled", "unavailable", "ai_limited", "invalid"):
            from dola_pool.dialogue.dola_responder import FIRST_REASONS
            return FIRST_REASONS[verdict] + "，未发送生成确认。"
        return "本地未能核实生成方案，已停止确认，请核对原会话和生成参数。"
    return None


def _upstream_limited(row, error):
    # 本地额度也可能报 429，缺少上游证据时不能归因给该账号。
    return (str(row.get("failure_code")) in THROTTLE_CODES - {"429"}
            or any(tag in error for tag in ("【提交受限】", "【确认请求受限】", "豆包提交受限", "上游限流")))


def failure_stage(row):
    """只解释已有的 Fast 失败，取回中、非终态和证据不足时不推断上游已失败。"""
    if row.get("status") != "failed" or row.get("model") != FAST_ID or row.get("execution_mode") == "work":
        return None
    if row.get("recover_state") == "watching":
        return "recovering"
    receipt = latest(row)
    error = str(row.get("error") or "")
    if row.get("validation_status") == "failed":
        return "delivery_validation"
    tools = upstream_error.normalize(row.get("upstream_error")).get("ai_creation_tool_list", [])
    if not receipt.get("has_video") and tools and all(t.get("status") == "5" for t in tools):
        return "generation_failed"
    if _upstream_limited(row, error):
        return "rate_limited"
    if attempt := public_dplus(row):
        trial = receipt.get("trial") or {}
        if receipt.get("has_video") or row.get("doubao_download_vid"):
            return "delivery_incomplete"
        if receipt.get("tool") or trial.get("execution_at"):
            return "generation_unconfirmed"
        if (trial.get("terminal_refusal") == "quota" or
                (error.startswith(("【上游生成失败】", "【豆包额度不足】"))
                 and "今日视频生成免费额度已用完" in error)):
            return "quota_exhausted"
        if refusal_text(attempt):
            return "upstream_refused"
        # 旧版给本地敏感信息拦截误加了审核前缀。只纠正有同次阻断回执、未确认的记录。
        if (error.startswith("【上游·内容审核】【创作参数未确认】")
                and not trial.get("intent_at") and not trial.get("reply_ack_at") and not receipt.get("confirmed")
                and trial.get("confirmation_block") == "permission_or_payment"):
            review = _decode(trial.get("review"), dict)
            if review.get("blocked") is True and review.get("kind") == "sensitive":
                return "plan_blocked"
        if (trial.get("clarification_blocked_at") or
                (not trial.get("intent_at") and error.startswith(("【创作参数未确认】", "【创作未确认】")))):
            return "plan_blocked"
        if not attempt.get("submit_intent_at") and not row.get("conversation_id"):
            return "pre_submission"
        return "acceptance_unconfirmed"
    if row.get("doubao_chat_plan") and not row.get("attempt") and not row.get("conversation_id"):
        return "pre_submission"
    if (receipt.get("agent") == "普通助手" and not receipt.get("delegated")
            and not receipt.get("tool") and not receipt.get("has_video")
            and ("视频创作智能体未接管" in error or "确认回复被普通对话接走" in error)):
        return "acceptance_unconfirmed"
    return None


def dplus_stats(rows):
    """管理员观察值，每个终态任务只计末次匹配的正式尝试。各阶段按独立凭据计数。"""
    overall, by_account = {}, {}
    for row in rows:
        attempt = public_dplus(row)
        version = doubao_plan.PLAN_VERSIONS.get(row.get("doubao_chat_plan"))
        if not version or version != attempt.get("strategy_version") or not attempt.get("account"):
            continue
        receipt = _decode(attempt.get("doubao_receipt"), dict)
        trial = _decode(receipt.get("trial"), dict)
        creator = receipt.get("agent") == "Agent-Creation" or any(
            isinstance(turn, list) and len(turn) == 2 and turn[1] == "Agent-Creation"
            for turn in _decode(trial.get("turns"), list))
        observed = dict(
            samples=True, submitted=attempt.get("submit_intent_at"), conversations=attempt.get("conversation_id"),
            handoffs=creator or receipt.get("delegated") or trial.get("delegated_at"),
            confirmations=trial.get("intent_at"), acknowledged=trial.get("intent_at") and trial.get("reply_ack_at"),
            execution=receipt.get("tool") or trial.get("execution_at"), videos=receipt.get("has_video"),
            delivered=row.get("status") == "completed" and row.get("validation_status") == "passed",
        )
        failure = failure_stage(row) if row.get("status") == "failed" else None
        for group in (overall, by_account.setdefault(attempt["account"], {})):
            totals = group.setdefault(f"v{version}", {"failures": {}})
            for name, value in observed.items():
                totals[name] = totals.get(name, 0) + int(bool(value))
            if row.get("status") == "failed":
                key = failure or "unknown"
                totals["failures"][key] = totals["failures"].get(key, 0) + 1
    return overall, by_account


def _handoff_miss(attempt, receipt):
    """只识别未接管，不因本地拒绝确认、审核或工具报错而惩罚账号。"""
    trial = _decode(receipt.get("trial"), dict)
    error = str(attempt.get("error") or "")
    if trial:
        return (observed_stage(receipt) == "acknowledged" and not receipt.get("model")
                and not trial.get("confirmation_block") and not trial.get("terminal_refusal")
                and not trial.get("clarification_blocked_at")
                and _decode(trial.get("review"), dict).get("kind") == "generation"
                and (bool(trial.get("handoff_stalled_at"))
                     or "等待出片超时" in error or "未见视频工具受理" in error))
    return (not receipt.get("tool") and not receipt.get("has_video") and not receipt.get("delegated")
            and receipt.get("agent") == "普通助手"
            and any(tag in error for tag in ("视频技能未生效", "未接管", "被普通对话接走", "未取得创作回执")))


def route_stats(rows):
    """按时间倒序。首发受限也参与多图排序，但不伪造工具回执或未接管次数。"""
    result = {}
    for row in rows:
        attempts = history(row["attempt_history"])
        for attempt in reversed(attempts):
            receipt = attempt.get("doubao_receipt")
            name = attempt.get("account")
            last = attempt is attempts[-1]
            limited = (last and row["status"] == "failed"
                       and _upstream_limited(row, str(row.get("error") or ""))
                       and (row.get("reference_count") or 0) >= 2)
            valid = isinstance(receipt, dict) and receipt.get("expected")
            if not name or not (valid or limited):
                continue
            stats = result.setdefault(name, dict(samples=0, creator=0, image=0, general_video=0,
                                                 videos=0, verified_creator=0, delivered=0,
                                                 handoff_misses=0, recent_verified=0, recent_misses=0,
                                                 recent_outcomes=0, recent_limits=0, recent_delivered=0))
            if limited and stats["recent_outcomes"] < 3:
                stats["recent_outcomes"] += 1
                if not stats["recent_delivered"]:
                    stats["recent_limits"] += 1
            if not valid:
                continue
            stats["samples"] += 1
            creator = receipt.get("agent") == "Agent-Creation"
            image = receipt.get("tool") == "image_to_video"
            stats["creator"] += int(creator)
            stats["image"] += int(image)
            stats["general_video"] += int(receipt.get("tool") == "video_generation")
            stats["videos"] += int(bool(receipt.get("has_video")))
            # 取回可把任务由失败改成完成。只有最后一次尝试可以继承这条交付记录。
            delivered = attempt is attempts[-1] and row["status"] == "completed" and receipt.get("has_video")
            stats["delivered"] += int(bool(delivered))
            verified = bool(delivered and creator and image and receipt.get("model") == video.FAST
                            and receipt.get("binding") == "verified")
            stats["verified_creator"] += int(verified)
            if not isinstance(receipt["expected"], int) or receipt["expected"] < 2:
                continue
            miss = not delivered and _handoff_miss(attempt, receipt)
            stats["handoff_misses"] += int(miss)
            if not limited and stats["recent_outcomes"] < 3 and (delivered or miss or receipt.get("tool")):
                stats["recent_outcomes"] += 1
                stats["recent_delivered"] += int(bool(delivered and receipt.get("binding") == "verified"))
                stats["recent_verified"] += int(verified)
                stats["recent_misses"] += int(miss)
    return result


def route_preference(stats):
    """以两个中性样本平滑。核验通过的创作加分，未交付减分，其余成功和新账号中性。"""
    n = stats.get("samples", 0)
    good = stats.get("verified_creator", 0)
    missed = n - stats.get("delivered", good)
    return (good - missed) / (n + 2)


def route_rank(stats, used, *, multi):
    """多图先看近期实际交付、限流和接管表现，同档均衡用量。单图沿用原排序。"""
    if not multi:
        return used, 0, -route_preference(stats)
    verified, misses = stats.get("recent_verified", 0), stats.get("recent_misses", 0)
    delivered = stats.get("recent_delivered", verified)
    limits = stats.get("recent_limits", 0)
    if limits:
        priority = 2
    elif misses > delivered:
        priority = 1
    elif delivered:
        priority = -1
    else:
        priority = 0
    return priority, used, limits + misses - verified
