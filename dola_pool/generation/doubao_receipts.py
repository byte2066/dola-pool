"""豆包视频实际执行凭据。D+ v3 另存脱敏后的确认文本，不保存原始结构块。"""
from __future__ import annotations

import json
import re

from dola_pool.dialogue import doubao_plan, doubao_video as video, upstream_error
from dola_pool.dialogue.generation_errors import UpstreamReplyError, binding_review_only

FAST_ID = "doubao-seedance-2.0-fast"
THROTTLE_CODES = {"710022004", "710022002", "429"}
TOOLS = {"image_to_video", "video_generation", "text_to_video"}
AGENTS = {"Agent-Creation", "Agent-GeneralTask"}
BINDING_REASONS = {
    "conflicting_or_unreadable": "存在冲突或无法解析的回执",
    "missing_originals": "未取得完整上传清单",
    "missing_confirmation": "缺少对应的确认及提交数量",
    "missing_parent_ack": "缺少同线程的 Fast 用量和完整绑定声明",
    "missing_matching_child": "缺少匹配任务和原图张数的成功回执",
    "missing_image_card": "缺少匹配成片的图生视频成功回执",
    "missing_details": "未取得逐图明细",
    "recheck_failed": "末次复查未取得同一成片",
    "different_target": "复查会话或成片标识不符",
}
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


def _successful_image_card(raw, items, vid, fast_threads):
    """不把其他消息上的工具、请求参数或未成功的工具当成该视频的执行凭据。"""
    from dola_pool.generation.doubao_threads import model_vid, video_id
    if len(items) != 1 or video_id(items[0]) != vid:
        return False
    ext = _decode(raw.get("ext"), dict)
    return any(str(t.get("tool_name") or "").lower() == "image_to_video"
               and str(t.get("status")) == "4" and str(t.get("fail_code") or "") in ("", "0")
               and t.get("file_type") in (None, "", "video")
               and model_vid(t) in ("", vid)
               and (video.tool_model(t) == video.FAST or video.usage_model(ext) == video.FAST
                    or str(raw.get("thread_id") or "") in fast_threads)
               for t in records(ext))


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


def _reference_conflict(raw, count, duration, ratio):
    text = _card_text(raw)
    if duration and any(int(n) != duration for n in re.findall(r"(?<![\d.])(\d{1,3})秒", text)):
        return True
    if ratio and re.fullmatch(r"\d{1,2}:\d{1,2}", ratio):
        w, h = map(int, ratio.split(":"))
        if (any(r != ratio for r in re.findall(r"\d{1,2}:\d{1,2}", text.replace("：", ":")))
                or ("竖屏" in text and w >= h) or ("横屏" in text and w <= h)):
            return True
    try:
        guard_offer(text, count)
    except UpstreamReplyError:
        return True
    return bool(re.search(r"文生视频|text[_-]?to[_-]?video|仅用部分|替换(?:了)?(?:原图|参考图)"
                          r"|(?:未|没有|无法|不能)(?:按(?:照)?(?:上传)?顺序)?(?:全部)?绑定"
                          r"|(?:未|没有|无法|不能)按(?:照)?\d+张(?:原)?参考图",
                          video.offer_constraints(text), re.I))


def _parent_acknowledges(raw, count):
    # 只扩展明确表示已开始的同义措辞。不能把计划、否定、后置条件当成执行证明。
    return bool(re.fullmatch(
        rf"已开始(?:制作|生成)[：:]使用Seedance2\.0Fast[，,]按(?:照)?(?:上传)?顺序绑定全部{count}张(?:原)?参考图"
        r"[，,]生成\d+秒、\d+[:：]\d+的(?:短片|视频)[。！!]?(?:完成后会直接交付视频[。！!]?)?",
        _card_text(raw), re.I))


def _generic_reference_card(raw, items, vid, threads, count, conflicts, duration, ratio):
    """通用工具名不能证明图生视频。只认同一 Fast 委派中按原图张数交付的单条成功卡。"""
    from dola_pool.generation.doubao_threads import model_vid, video_id
    if len(items) != 1 or video_id(items[0]) != vid:
        return False
    ext = _decode(raw.get("ext"), dict)
    tools = [t for t in records(ext) if t.get("tool_name") == "video_generation"]
    if not tools or str(ext.get("is_finish", "1")).lower() not in ("1", "true"):
        return False
    thread = str(raw.get("thread_id") or "")
    creation = str(items[0].get("id") or "")
    for tool in tools:
        if str(tool.get("status")) != "4":
            continue
        task = str(tool.get("task_id") or "")
        if ((task and creation and task != creation) or model_vid(tool) not in ("", vid)
                or str(tool.get("fail_code") or "") not in ("", "0")
                or _reference_conflict(raw, count, duration, ratio)):
            conflicts.add(vid)
    return (thread in threads and ext.get("agent_name") == "Agent-GeneralTask" and bool(creation)
            and all(t.get("file_type") == "video" and str(t.get("status")) == "4"
                    and str(t.get("task_id") or "") == creation for t in tools)
            and bool(re.fullmatch(rf"已按(?:照)?{count}张(?:原)?参考图(?:和指定参数)?生成(?:了)?(?:\d+秒)?(?:竖屏|横屏)?视频[。！!]?",
                                  _card_text(raw))))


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
        self.fast_threads = set()
        self.reference_threads = set()
        self.confirmed = False
        self.submitted_count = 0
        self.image_card = False
        self.generic_card = False
        self.conflicting_threads = set()
        self.conflicting_vids = set()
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
            if (self.count and str(ext.get("is_finish", "1")).lower() in ("1", "true")
                    and denies_originals(_card_text(raw))):
                self.input_conflict = True
            for block in raw["content_block"]:
                content = block.get("content") if isinstance(block, dict) else None
                card = content.get("generic_tool_block") if isinstance(content, dict) else None
                if isinstance(card, dict) and searched(card):
                    self.search = True
                # 通用任务的实际用量有时只在父委派卡上，按它指向的线程隔离。
                task = content.get("complex_task_block") if isinstance(content, dict) else None
                if (isinstance(task, dict) and task.get("thread_id") and str(task.get("status")) in ("2", "4")
                        and ext.get("agent_name") == "Agent-GeneralTask"):
                    if self.count and _reference_conflict(raw, self.count, self.duration, self.ratio):
                        self.conflicting_threads.add(str(task["thread_id"]))
                    if video.usage_model(ext) != video.FAST:
                        continue
                    self.fast_threads.add(str(task["thread_id"]))
                    # 父卡可能在子任务出片前消失。只保留本次会话同一线程的完整声明，
                    # 不跨快照拼接用量和文本，也不从落库摘要恢复正向凭据。
                    if (self.count and str(raw.get("thread_id") or "") in ("", "0")
                            and _parent_acknowledges(raw, self.count)
                            and str(ext.get("is_finish", "1")).lower() in ("1", "true")
                            and block.get("is_finish") is not False):
                        self.reference_threads.add(str(task["thread_id"]))
            for t in records(ext):
                name = str(t.get("tool_name") or "").lower()
                if name in TOOLS and str(t.get("status")) in {"1", "2", "3", "4", "5"}:
                    self.tools.add(name)
                if searched(t):
                    self.search = True
            if self.count:
                cards.append((raw, _creations(raw)))

        self.image_card = bool(vid) and any(
            _successful_image_card(raw, items, vid, self.fast_threads) for raw, items in cards)
        self.generic_card = False
        if vid and "video_generation" in self.tools:
            # 必须检查每一张卡。相同 VID 在同轮或后续轮次出现冲突，不能由另一张成功卡掩盖。
            for raw, items in cards:
                matched = _generic_reference_card(raw, items, vid, self.reference_threads, self.count,
                                                  self.conflicting_vids, self.duration, self.ratio)
                if matched:
                    self.generic_card = True
                    if str(raw.get("thread_id")) in self.conflicting_threads:
                        self.conflicting_vids.add(vid)
            if vid in self.conflicting_vids:
                self.unreadable = True
        bindings = list(_bindings(cards, vid, self.creation_owners, self.creation_details))
        if self.generic_card and sum(vid in targets for targets in self.creation_owners.values()) > 1:
            # 即使每一轮任务与创作 ID 分别相符，同一成片的创作来源变化也不能免除逐图核验。
            self.unreadable = True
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
        if self.trial:
            if vid and self.upload_order:
                from dola_pool.generation.doubao_threads import video_id
                orders = {_listed_order(item, self.upload_order) for _, items in cards
                          for item in items if video_id(item) == vid}
                previous = self.trial.get("listed_order")
                self.trial["listed_order"] = next((s for s in ("duplicate", "different", "reordered", "same")
                                                  if s in orders or s == previous), "unknown")
            doubao_plan.observe(self.trial, msgs, delegated, vid)
            self.report["trial"] = {**self.trial, "turns": list(self.trial["turns"])}
        return self.report

    def note_missing_binding(self, reason=None):
        self.report = {**self.report, "binding_reason": reason or self._binding_reason()}

    def _binding_reason(self):
        if self.unreadable:
            return "conflicting_or_unreadable"
        if len(self.expected) != self.count:
            return "missing_originals"
        if self.tools == {"video_generation"}:
            if not self.confirmed or self.submitted_count != self.count:
                return "missing_confirmation"
            if not self.reference_threads:
                return "missing_parent_ack"
            if not self.generic_card:
                return "missing_matching_child"
        if self.tools == {"image_to_video"} and not self.image_card:
            return "missing_image_card"
        return "missing_details"

    def can_deliver_unlisted(self):
        """只允许已提交完整原图的委派图生视频带提示交付，不推断绑定成功。"""
        return (self.report.get("binding") == "unknown" and self.report.get("delegated")
                and self.count > 0 and len(self.expected) == self.count
                and (self.submitted_count == self.count or (not self.submitted_count and self.confirmed))
                and self.models == {video.FAST} and not self.unreadable
                and ((self.tools == {"image_to_video"} and self.image_card)
                     or (self.tools == {"video_generation"} and self.generic_card
                         and self.confirmed and self.submitted_count == self.count)))

    def fast_error(self):
        if video.MINI in self.models:
            return "实际模型回执含 Mini，无法按 Fast 交付，未重提"
        if self.models != {video.FAST}:
            return "缺少 Fast 工具或用量回执，实际模型待核验，未重提"
        return ""

    def error(self, strict=True):
        state = self.report.get("binding")
        if state == "search":
            return "检测到联网搜图（image_search），已拦截交付，未重提"
        if state == "mismatch":
            return f"实际参考图与全部原图不匹配（交集 {self.report['matched']}/{self.count}），已拦截交付"
        if state == "unknown" and strict:
            reason = BINDING_REASONS.get(self.report.get("binding_reason"), "未取得逐图明细")
            return f"参考图绑定待核验：缺少全部 {self.count} 张原图的绑定凭据（{reason}），已保留原片，未自动通过或重提"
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


def failure_stage(row):
    """只解释已有的 Fast 失败，取回中、非终态和证据不足时不推断上游已失败。"""
    if row.get("status") != "failed" or row.get("model") != FAST_ID or row.get("execution_mode") == "work":
        return None
    if row.get("recover_state") == "watching":
        return "recovering"
    receipt = latest(row)
    error = str(row.get("error") or "")
    if row.get("validation_status") == "failed":
        if (receipt.get("has_video") and receipt.get("binding") == "unknown"
                and binding_review_only(row.get("validation_error"))):
            return "binding_review"
        return "delivery_validation"
    tools = upstream_error.normalize(row.get("upstream_error")).get("ai_creation_tool_list", [])
    if not receipt.get("has_video") and tools and all(t.get("status") == "5" for t in tools):
        return "generation_failed"
    if (str(row.get("failure_code")) in THROTTLE_CODES - {"429"}
            or any(tag in error for tag in ("【提交受限】", "【确认请求受限】", "豆包提交受限", "上游限流"))):
        return "rate_limited"
    if attempt := public_dplus(row):
        trial = receipt.get("trial") or {}
        if receipt.get("has_video") or row.get("doubao_download_vid"):
            return "delivery_incomplete"
        if receipt.get("tool") or trial.get("execution_at"):
            return "generation_unconfirmed"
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


def route_stats(rows):
    """按真实会话累计，缺少回执的老记录不参与选路。"""
    result = {}
    for row in rows:
        attempts = history(row["attempt_history"])
        for attempt in attempts:
            receipt = attempt.get("doubao_receipt")
            name = attempt.get("account")
            if not name or not isinstance(receipt, dict) or not receipt.get("expected"):
                continue
            stats = result.setdefault(name, dict(samples=0, creator=0, image=0, general_video=0,
                                                 videos=0, verified_creator=0, delivered=0))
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
            if (delivered and creator and image and receipt.get("model") == video.FAST
                    and receipt.get("binding") == "verified"):
                stats["verified_creator"] += 1
    return result


def route_preference(stats):
    """以两个中性样本平滑。核验通过的创作加分，未交付减分，其余成功和新账号中性。"""
    n = stats.get("samples", 0)
    good = stats.get("verified_creator", 0)
    missed = n - stats.get("delivered", good)
    return (good - missed) / (n + 2)
