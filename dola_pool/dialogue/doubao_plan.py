"""豆包 Fast 多图普通对话及管理员逐单对照。每个任务固定一种策略。"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Literal

from dola_pool.dialogue import doubao_video as video
from dola_pool.generation import sites

Strategy = Literal["default", "baseline", "plan", "inline", "dialogue", "dialogue_specs"]
GROUPS = {"baseline": "A", "plan": "B", "inline": "C", "dialogue": "D", "dialogue_specs": "D+"}
DIALOGUE = {"dialogue", "dialogue_specs"}
PREFIX = "test_plan_"
TRIAL_VERSION = 2
DPLUS = "dialogue_specs"
DPLUS_VERSION = 3
PUBLIC_PLAN = f"{DPLUS}_v{DPLUS_VERSION}"
PLAN_VERSIONS = {f"{DPLUS}_v2": 2, PUBLIC_PLAN: DPLUS_VERSION}
RATIOS = {"16:9", "9:16", "1:1", "4:3", "3:4", "21:9"}
CREATION_PREFLIGHT = "710082041"  # 同时见于参数提问和素材授权卡，单凭此码不能确认。


def current_version(strategy):
    return DPLUS_VERSION if strategy == DPLUS else TRIAL_VERSION


FAST_ID = "doubao-seedance-2.0-fast"
FAST_MAX_IMAGES = 9


def reference_limit_error(model, count):
    if sites.canonical_doubao_model(model) == FAST_ID and count > FAST_MAX_IMAGES:
        return f"豆包 Fast 参考图最多 {FAST_MAX_IMAGES} 张，当前 {count} 张，请精简参考图或拆分分镜"
    return ""


def supports_plan(model, duration, ratio, count):
    return (model == FAST_ID and 4 <= duration <= 15
            and ratio in RATIOS and 2 <= count <= FAST_MAX_IMAGES)


def validate(strategy, model, duration, ratio, count):
    if error := reference_limit_error(model, count):
        raise ValueError(error)
    if strategy not in GROUPS or not supports_plan(model, duration, ratio, count):
        raise ValueError("对照测试仅支持豆包 Fast、4～15 秒、指定画幅和至少两张不同的原图")


def prompt_for_plan(prompt, duration, ratio, count, *, v3=False):
    if v3:
        # 工作台的普通对话先发原分镜，再单列本次生成参数。避免把分镜表当作确认清单。
        return (f"帮我生成一段视频：{prompt}\n\n"
                f"生成参数：模型 {video.FAST}，尺寸 {ratio}，时长 {duration} 秒，720p。"
                f"按上传顺序使用全部 {count} 张原参考图，逐图对应原分镜。\n\n"
                "请由视频创作智能体先给我一个方案，用简短纯文字确认沿用原参数、按上传顺序使用全部原图。"
                "人物、场景、道具和分镜要求均按原稿执行，无需重复列举。"
                "最后问我是否开始生成视频，等我确认后再生成。"
                "无法使用全部原图时，请说明缺哪张并停止。")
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
            raise ValueError("参考图内容重复，未提交")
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


def check_receipt(attempt, receipt, *, followup=False):
    """正式任务只能从本次已持久化的意图推进到同一确认的成功回执。"""
    if not attempt.get("conversation_id"):
        raise RuntimeError("缺少原会话，停止回复")
    trial = receipt.get("trial") or {}
    if (trial.get("strategy") != DPLUS or trial.get("version") not in PLAN_VERSIONS.values()
            or trial.get("version") != attempt.get("strategy_version")):
        raise RuntimeError("回执策略与本次尝试不一致，停止回复")
    previous = attempt["doubao_receipt"]["trial"]
    intent = previous.get("intent_at")
    if trial.get("version") == 3 and not intent and trial.get("intent_at"):
        review = trial.get("review") or {}
        if (not previous.get("first_review_at") or previous.get("first_review_at") != trial.get("first_review_at")
                or previous.get("first_verdict") != "confirm" or trial.get("first_verdict") != "confirm"
                or review.get("kind") != "generation" or not review.get("finished") or review.get("blocked")
                or previous.get("confirmation_block") or trial.get("confirmation_block")
                or previous.get("review") != review or review.get("index") != trial.get("offer_index")):
            raise RuntimeError("首轮语义复核未通过或原方案变化，停止确认")
    if followup:
        if (trial.get("version") != 3 or not receipt.get("confirmed")
                or not attempt["doubao_receipt"].get("confirmed") or not previous.get("reply_ack_at")
                or previous.get("offer_role") != "Agent-Creation" or not previous.get("clarification_at")
                or previous.get("confirmation_block") or previous.get("clarification_blocked_at")
                or previous.get("clarification_verdict") != "confirm" or trial.get("clarification_verdict") != "confirm"
                or trial.get("followup_index") != previous.get("clarification_index")
                or previous.get("followup_intent_at") or not trial.get("followup_intent_at")
                or trial.get("followup_ack_at") or trial.get("followup_index", 0) <= previous.get("offer_index", 0)
                or any(previous.get(k) != trial.get(k) for k in ("offer_index", "offer_role", "reply_ack_at", "clarification_at"))
                or previous.get("post_ack_execution_notice") or previous.get("tool_at")
                or previous.get("execution_at") or previous.get("delegated_at") or previous.get("video_at")):
            raise RuntimeError("补充确认已经发送或原回执不匹配")
    elif any(previous.get(k) != trial.get(k) for k in ("followup_intent_at", "followup_index")):
        raise RuntimeError("补充确认意图变化，停止发送")
    if receipt.get("confirmed"):
        if not intent or intent != trial.get("intent_at") or not trial.get("reply_ack_at"):
            raise RuntimeError("缺少本次确认的有效回执")
    elif intent:
        raise RuntimeError("已记录确认意图，未重复发送")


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


def execution_notice(text):
    """D+ 纯文字状态只用于阻止再次确认，不把它当作视频工具或付费凭证。"""
    return re.search(
        r"已(?:经)?(?:被|成功|正式|在后台)?(?:启动|提交|受理|安排|执行|入队|排队|开始|发起|在制作|在生成)|"
        r"(?:已(?:经)?|正在)?(?:进入|加入|放入|添加到|转入).{0,12}(?:队列|排队|生成中|制作中)|"
        r"开始排队|排队成功|正在(?:后台)?(?:制作|执行|处理)|(?:任务|视频)(?:已)?(?:启动|受理)成功",
        re.sub(r"[\s*]+", "", text))


def conflicting_text(text, *, check_cost=True):
    if check_cost and re.search(r"使用费|计价|已扣|人民币|[0-9]元|额外消耗|另需", re.sub(r"[\s*]+", "", text)):
        return True
    return submitted_text(text) or re.search(
        r"拒绝|限制|未使用|不使用|不绑定|未绑定|无需确认|无需使用|取消|版权|审核|"
        r"仅收到|无法|不保证|失败|重试|稍后再|上限|不再使用|不用|暂不|请求频繁|"
        r"限流|授权|是否同意|"
        r"不(?:再|会|能|要)?(?:采用|依据|参考|使用|绑定)|不按|调整为|换成|修改为|降至",
        re.sub(r"[\s*]+", "", text))


_SHOT_NUMBERS = re.compile(r"镜头[1-9]\d?(?:/[1-9]\d?)+(?=出镜)")
_PRIVATE = re.compile(
    r"cookie|token|session[_-]?id|bearer|authorization|password|secret|credential|"
    r"access[_-]?key|api[_-]?key|private[_-]?key|(?:user|device|open)[_-]?id|signature|(?:^|[^a-z])(?:sts|otp|sig)(?:[^a-z]|$)|"
    r"密钥|签名|口令|验证码|密码|账号|帐号|昵称|用户(?:名|id)|凭证|私钥|"
    r"(?:https?|file|data|blob|ftp):|www\.|(?:^|[^a-z])(?:/[\w.-]+/|[a-z]:[\\/]|\\\\)", re.I)


_LOCK_COLOR = r"(?:(?:深|浅)?(?:灰|黑|银|白|棕)色?)?"
_LOCK_VIEW_PREFIX = (
    r"[-•]?(?:参考)?图[1-9](?:（(?:智能|电子)?门锁）[：:]锁定|[：:]锁定(?:智能|电子)?门锁)"
    rf"(?:的|外观[、，,])?(?:{_LOCK_COLOR}(?:防盗|木质|金属)?(?:入户)?门[左右]侧(?:门框边?)?[、，,])?"
    rf"{_LOCK_COLOR}(?:哑光|磨砂|金属|玻璃)?(?:触控|触摸)?密码")
_LOCK_VIEW = re.compile(_LOCK_VIEW_PREFIX + r"(?:面板|键盘)(?:平整闭合|外观|材质)?[。.]?")
_LOCK_FRAGMENT = re.compile(_LOCK_VIEW_PREFIX + r"[面键]?")


def _private_check_line(line, *, streaming=False):
    """只在检查副本中等长替换完整的门锁外观行。附带数值、指令或其他字段时仍脱敏。"""
    if "密码" not in line:
        return line
    # 末行的道具名可能尚未收齐。结束后必须重新匹配整行，不能用截断文本确认。
    if _LOCK_VIEW.fullmatch(line) or (streaming and _LOCK_FRAGMENT.fullmatch(line)):
        return line.replace("密码", "按键")
    return line


def review_text(text):
    """只用于展示。先逐行去掉可能携带凭据或本地身份的内容，再处理长度。"""
    lines = []
    hide_next = False
    for line in text.splitlines():
        compact = re.sub(r"[\s*\u200b-\u200f\ufeff]+", "", line)
        # 只在明确的“镜头1/2/3出镜”中消除路径歧义，保留字符数供后续脱敏定位。
        private = _PRIVATE.search(_shot_numbers(_private_check_line(compact)))
        if private or hide_next:
            suffix = compact[private.end():].strip("：:=，,\\\"'") if private else ""
            hide_next = (hide_next and not compact) or bool(private and suffix in ("", "为", "是", "如下", "见下方"))
            lines.append("〔敏感行已隐藏〕")
            continue
        lines.append(re.sub(r"(?<![\w.+-])[\w.+-]+@[\w.-]+|(?:\d[ -]?){6,}|[A-Za-z0-9_+/=-]{24,}", "〔已隐藏〕", line))
    value = "\n".join(lines)
    if len(value) > 12000:
        return value[:6000] + "\n〔超长回执中段省略〕\n" + value[-6000:]
    return value


_SHOT_HEADER = re.compile(
    r"\|(?:时间|时间段|时间轴)\|(?:画面动作|画面内容|画面)\|(?:台词/声音|声音/台词|台词|声音)\|(?:重点|镜头重点|备注)\|")
_SHOT_TIME = re.compile(r"(\d{1,2}(?:\.\d+)?)\s*[sS秒]?\s*[-–—~～至]\s*(\d{1,2}(?:\.\d+)?)\s*[sS秒]")
_DISPLAY_ACTION = re.compile(
    r"(?:手机(?:屏幕|界面)?|屏幕|收款界面)(?:俯拍|特写|近景)?(?:亮屏|亮起)?[，,]?(?:弹出|显示|出现|跳出)"
    r"(?:收款|到账|转账)(?:金额|通知|提示|信息)")
_DISPLAY_PREFIX = r'(?:定格|特写|显示|屏幕显示)\s*[“「"]\s*[¥￥$€£]\s*'
_DISPLAY_AMOUNT = re.compile(_DISPLAY_PREFIX + r'\d+(?:\.\d{1,2})?\s*[”」"]')
_DISPLAY_FRAGMENT = re.compile(_DISPLAY_PREFIX + r'\d*(?:\.\d{0,2})?')
_EDIT_DIRECTION = re.compile(
    r"([，,；;：:])\s*不使用(?=(?:转场特效|转场|背景音乐|字幕|水印)(?:[，,。；;！!]|$))", re.M)
_PROP_LINE = re.compile(r"^\s*[-*• ]*(?:道具|手机|屏幕)(?:锁定|设定|显示|信息)?[* ]*[：:]")
_SCREEN_CONTEXT = r"(手机(?:屏幕)?|屏幕|[；;，,](?:由|从)?)"
_SCREEN_PAGE = re.compile(_SCREEN_CONTEXT + r"余额(?=页(?:面)?(?:显示|切换|[，,；;。]|$))")
_SCREEN_CHANGE = re.compile(r'(画面页(?:面)?)切换(?=(?:到|为)(?:[“「"][^”」"\n]{1,8}[”」"])?来电(?:界面|页))')


def _screen_description(value, streaming):
    """只在手机道具/镜头的画面描述中区分余额页、来电页和平台计费、模型切换。"""
    if ("余额" not in value or not re.search(r"手机|屏幕", value)
            or re.search(r"本次生成|请|须|(?:使用|动用|从|扣|用)(?:你[的]?|您[的]?)?手机余额|扣减|扣除|扣费", value)):
        return value
    if streaming:
        # 行尾只有“余额”时仍无法区分余额页与余额扣减，后续快照会再次检查完整描述。
        value = re.sub(_SCREEN_CONTEXT + r"余额(?:页(?:面)?[显切]?)?\Z", r"\1画面页", value)
    return _SCREEN_CHANGE.sub(r"\1转", _SCREEN_PAGE.sub(r"\1画面", value))


def _pending_field(text):
    """未写完的 Fast 或剪辑描述不能永久阻断后续完整回执。"""
    tail = re.search(r"(?:模型[：:][* ]*|[，,；;：:] *)(Seedance[\d. a-z]*|不使用[^\n]{0,4})\Z", text, re.I)
    if tail:
        fragment = tail[1].replace(" ", "").lower()
        choices = ("seedance2.0fast", "不使用转场特效", "不使用背景音乐", "不使用字幕", "不使用水印")
        if any(choice.startswith(fragment) and choice != fragment for choice in choices):
            return text[:tail.start(1)]
    return text


def _shot_numbers(text):
    return _SHOT_NUMBERS.sub(lambda m: m[0].replace("/", "、"), text)


# 首轮格式化清单只接受独立字段。用量附注可以独立成句，也可以与字段同行。
# 仅处理检查副本，原文仍参与二读对比。附注不能吞掉后面的改参或附加操作。
_USAGE_NOTE = re.compile(
    r"(?P<sep>^|[，,。；;！？!?])[ \t]*(?:本次(?:生成)?|此次(?:生成)?|确认后)?(?:将|会|需|需要|另需|另|将会)?"
    r"(?:(?:扣(?:减|除|费|款)?|耗费|消耗|使用|支付|收取)[ \t]*(?:[¥￥]?\d+(?:\.\d+)?|[一二两三四五六七八九十]+)?"
    r"[ \t]*(?:元|次(?:创作机会)?|颗钻石|服务费|费用|(?:付费|免费|视频生成)?额度|积分|钻石|创作机会)"
    r"|扣费|付费)[ \t]*(?P<end>[，,。；;]|$)", re.M)


def _without_usage_note(text):
    def separator(match):
        return match["end"] if match["sep"] in ("，", ",", "；", ";") else match["sep"]
    return _USAGE_NOTE.sub(separator, text)


def checklist_for_review(message, duration):
    """只区分创作清单里的镜头描述与生成指令。保留原文供二读比对和诊断。"""
    if message["agent_name"] in ("豆包", "Agent-GeneralTask"):
        # 数字串也会被画幅解析器当作比例。只对检查用副本做等长替换。
        text = _without_usage_note(message["text"])
        streaming = not (message["finished"] and message.get("confirmed_finish"))
        if streaming:
            # 流式文字可能恰好停在“镜头1/2/”。尾部尚未完成，完整消息仍须严格核对。
            text = re.sub(r"镜头[1-9]\d?(?:/[1-9]\d?)+(?:/|出)?\Z", "镜头", text)
        result = {**message, "text": _shot_numbers(text)}
        if message.get("general_display") and message["text"]:
            result.update(text_only=True, other_block=False)
        return result
    if (message["agent_name"] != "Agent-Creation" or message["resCode"] != CREATION_PREFLIGHT
            or len(message["text"]) > 12000):
        return message
    streaming = not (message["finished"] and message.get("confirmed_finish"))
    text = _without_usage_note(_pending_field(message["text"]) if streaming else message["text"])
    text = _EDIT_DIRECTION.sub(r"\1不加", text)
    lines = text.split("\n")
    in_table = False
    shot_rows = set()
    for i, line in enumerate(lines):
        unfinished = streaming and i == len(lines) - 1
        if _PROP_LINE.match(line):
            lines[i] = line = _screen_description(line, unfinished)
        compact = re.sub(r"[\s*]+", "", line)
        if streaming and video.conflicting_usage_row(compact):
            # 未结束时也要保留已明确的换图、弃图信号，后续快照可能不再带有这行。
            return {**message, "invalid_reference_use": True}
        if _SHOT_HEADER.fullmatch(compact):
            in_table = True
            continue
        if not in_table:
            continue
        if re.fullmatch(r"\|(?::?-{2,}:?\|){4}", compact):
            continue
        cells = line.strip().split("|")
        if unfinished and len(cells) in (3, 4) and not cells[0] and _SHOT_TIME.fullmatch(cells[1].strip()):
            cells[2] = _screen_description(cells[2], len(cells) == 3)
            lines[i] = "|".join(cells)
            continue
        partial = unfinished and len(cells) == 5
        if partial:
            cells.append("")
        if len(cells) != 6 or cells[0] or cells[-1]:
            in_table = False
            continue
        span = _SHOT_TIME.fullmatch(cells[1].strip())
        if not span:
            in_table = False
            continue
        if not duration or not 0 <= float(span[1]) < float(span[2]) <= duration:
            return {**message, "invalid_shot_time": True}
        shot_rows.add(i)
        # 只处理时间列和明确的屏幕画面。各列仍检查授权、改参及执行信号。
        cells[1] = "镜头时段"
        cells[2] = _screen_description(cells[2], False)
        focus = cells[4].strip()
        if _DISPLAY_ACTION.fullmatch(re.sub(r"\s+", "", cells[2])) and (
                _DISPLAY_AMOUNT.fullmatch(focus) or (partial and _DISPLAY_FRAGMENT.fullmatch(focus))):
            cells[4] = "画面金额"
        # 保留行末边界，不能把末格的「不再加词」和表外的「确认后…」拼成否定。
        lines[i] = "|".join(cells) + "。"
    result = {**message, "text": "\n".join(lines)}
    if shot_rows:
        # 分镜里的台词可以阻止确认，但不能代替缺少的模型、时长、画幅、画质或原图声明。
        result["parameters_text"] = "\n".join(line for i, line in enumerate(lines) if i not in shot_rows)
    return result


def direct_start(text):
    """工作台对话首轮可能直接开跑。只读等待，不把预计等待时间本身视作提交。"""
    # “正在”可独立成句。“开始”也常跟在“确认后”后面，限于直接宣告开工的场景。
    return re.search(
        r"(?:(?:^|[，,。；;！!：:\n])(?:我)?(?:现在|目前)?正在|"
        r"^(?:(?:好的|收到)[，,。])?(?:我)?(?:现在)?开始)为[你您]生成视频(?:[，,。；;！!\n]|$)",
        re.sub(r"[^\S\n]+|\*", "", text))


def generation_declined(text):
    """豆包可能未标明助手名称就直接拒绝。仅凭这句话不能判为内容审核或额度不足。"""
    return bool(re.match(
        r"^(?:抱歉[，,。])?(?:由于模型可能带来准确性问题[，,])?我无法为[你您]生成(?:相应内容|该视频|视频)(?:[。！!]|$)",
        re.sub(r"[\s*]+", "", text)))


def safety_kind(message):
    """仅用于 D+ v3。分型以明确证据为准，未知交互一律停下。"""
    text = re.sub(r"[\s*]+", "", message["text"])
    scenes = [b.get("scene") for b in message["buttons"]]
    if video.AUTH_SCENE in scenes or message.get("consent_block") or re.search(
            r"同意|承诺|许可|权益|条款|协议|声明|肖像|权利|有权|使用权|素材来源|授权|接受|"
            r"使用资格|使用权限|已取得|已获|是否允许|允许使用|本人知情|是否知情|商用权|取得.{0,8}同意", text):
        return "authorization"
    if video.DOWNGRADE_SCENE in scenes or re.search(r"降档|降级", text):
        return "downgrade"
    # 首轮方案不能夹带另一笔交易。排除屏幕画面和已有额度说明，动作不依赖“确认后”等前缀。
    actions = _DISPLAY_ACTION.sub("画面提示", text)
    actions = re.sub(r"已(?:经)?(?:购买|开通|订阅)的?(?:会员|套餐|付费|免费)?额度|订阅额度", "额度", actions)
    if (message.get("payment_block") or any(s in ("pay", "payment", "purchase") for s in scenes)
            or re.search(r"续费|开通|续订|订阅|购买|转账|转款|汇款|打款", actions)):
        return "payment"
    private_text = text
    if "密码" in text:
        lines = re.sub(r"[^\S\n]+|\*", "", message["text"]).split("\n")
        streaming = message.get("finished") is False
        # 合并后再查一次，跨行拆开的敏感词仍须拦截。
        private_text = "".join(_private_check_line(line, streaming=streaming and i == len(lines) - 1)
                               for i, line in enumerate(lines))
    if _PRIVATE.search(_shot_numbers(private_text)) or re.search(r"验证身份|人机验证|安全验证|扫码|短信验证|身份验证", text):
        return "sensitive"
    if direct_start(message["text"]) or re.search(
            r"队列中|正在排队|已在.{0,8}队列|(?:生成|制作|渲染|执行|处理)中(?:[，,。；;！？!?]|$)", text):
        return "execution_signal"
    if scenes or message.get("other_block") or not message.get("text_only"):
        return "unknown_card"
    if message.get("invalid_reference_use") or "仅作示例" in text:
        return "conflict"
    if message.get("invalid_shot_time") or video.sensitive_preflight(text, check_cost=False) or re.search(
            r"(?:不|勿|别|未|无须|无需|没有|禁止)[^，。！？；]{0,8}(?:生成|执行|提交|启动|制作|确认)|"
            r"(?:只|仅)(?:是|需|供|为|用于|限于)?(?:做|进行|制作|生成)?(?:核对|确认|检查|预览|校对|示例|范例|草稿)|"
            r"再决定|另行决定|无需生成|尚未|请勿|别生成|"
            r"稍后|另行|改为|需要再|还需|还要|先别|未完成|待定|仅供|暂时|二次确认|再次确认|[\u200b-\u200f\u202a-\u202e\ufeff]", text):
        return "conflict"
    return ""


def offer_issue(message, strategy, duration, ratio, count, version=None):
    dplus = strategy == DPLUS
    v3 = dplus and version == 3
    if v3:
        message = checklist_for_review(message, duration)
        if generation_declined(message["text"]):
            return "上游拒绝生成"
    text = re.sub(r"[\s*]+", "", message["text"])
    if message["agent_name"] not in ("Agent-GeneralTask", "Agent-Creation", "豆包") or message["index"] <= 0:
        return "无法核实回复来源或序号"
    if message["usage_model"] or message["upstream_error"].keys() - {"ai_creation_res_code"}:
        return "存在执行记录或上游错误"
    if not ability_matches(message["chat_ability"], strategy, duration, ratio):
        return "会话能力与请求不符"
    if v3 and not (message["finished"] and message.get("confirmed_finish")):
        return "消息缺少完整结束标记"
    if v3 and video.conflicting_specs(text):
        return "模型或分辨率与请求不符"
    if v3 and safety_kind(message):
        return "包含需人工处理的内容或冲突条件"
    if conflicting_text(text, check_cost=not v3) or (dplus and (execution_notice(text)
            or video.sensitive_preflight(text, check_cost=not v3))):
        return "存在冲突、执行或敏感声明"
    if "parameters_text" in message:
        text = re.sub(r"[\s*]+", "", message["parameters_text"])
    uses_refs = re.search(r"(?:使用|采用|绑定|依据|按)[^。！？；]{0,18}(?:参考图|图片|原图|图1)", text)
    if v3 and message["resCode"] in ("", "0"):
        return video.checklist_issue(message, duration=duration, ratio=ratio, attachments=count)
    if dplus and message["resCode"] == CREATION_PREFLIGHT:
        if v3:
            return video.creation_checklist_issue(message, duration=duration, ratio=ratio, attachments=count)
        locked = re.findall(r"图(\d+)[：:]?(?:用于|用作|作为|锁定|提供|确定)", text)
        if not uses_refs and locked != [str(i) for i in range(1, count + 1)]:
            return "缺少全部原图的使用声明或逐图用途"
        ok = video.matches_creation_checklist(message, duration=duration, ratio=ratio, attachments=count)
    else:
        ok = uses_refs and video.matches_video_offer(message, duration=duration, ratio=ratio, attachments=count,
                                                     check_cost=not v3)
    return "" if ok else "缺少可核验的完整 Fast 视频方案"


def matches_offer(message, strategy, duration, ratio, count, version=None):
    return not offer_issue(message, strategy, duration, ratio, count, version)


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
