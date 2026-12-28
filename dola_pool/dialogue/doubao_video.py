"""豆包普通视频会话：按回执核对参数，区分创作代理与通用助手。"""
from __future__ import annotations

import json
import re

from dola_pool.dialogue.generation_errors import UpstreamReplyError

FAST = "Seedance 2.0 Fast"
MINI = "Seedance 2.0 Mini"
FAST_ABILITY = "seedance_v2.0"
DOWNGRADE_SCENE = "gen_video_by_downgraded_model"
AUTH_SCENE = "creation_portrait_video_auth_confirm"
_MINI = re.compile(r"(?<![a-z])mini(?![a-z])", re.I)
_MODEL = re.compile(
    r"(?:(?=Seedance[\s_-]*v?\d+(?:\.\d+)?[\s_-]*(?:mini|fast|std))|模型\s*(?:[：:]|为|是)?|改用|使用|选用|用|切换到|切换为|改为)\s*"
    r"(?:Seedance[\s_-]*v?(\d+(?:\.\d+)?)(?:[\s_-]*(mini|fast|std))?|"
    r"(mini|fast)(?![a-z]))", re.I)
_SET_VALUE = (r"(?:将|统一|实际|最终|默认)?(?:调整|更改|修改|设定|设置|切换|保持|固定|锁定|选择|"
              r"采用|使用|缩短|延长|增加|减少|压缩|缩减|减|降|升|改|换|变|设)?(?:为|成|至|到|是|用)?了?")
_DURATION = re.compile(
    rf"(?:(?:时长|片长|视频长度)\s*[：:]?\s*{_SET_VALUE}|生成\s*(?:一(?:条|段))?)\s*"
    r"(\d{1,3})\s*(?:秒|s(?![a-z]))", re.I)
_RATIOS = {"16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "9:21", "3:2", "2:3"}
_FORMAT_VALUE = re.compile(
    r"(?<![\d.])(\d{1,4})[比∶/／：:](\d{1,4})(?!\d)|"
    r"([横竖])(?:屏版?|版|向|幅|构图)|(?<![a-z])(landscape|horizontal|portrait|vertical)(?![a-z])", re.I)
_FORMAT_FIELD = re.compile(
    rf"(?:比例|画幅|宽高比|长宽比|尺寸|视频方向|构图|格式|参数|规格|成片|视频|输出|生成|制作)"
    rf"[：:=|]?{_SET_VALUE}[：:=|]?[“「『【（(\"']?$")
_FORMAT_ACTION = re.compile(
    r"(?:调整|切换|修改|设定|设置|改|换|变|设|采用|使用|按|保持|锁定|固定)"
    r"(?:为|成|至|到|是|用)?了?[：:=|]?[“「『【（(\"']?$")
_FORMAT_TAIL = re.compile(
    r"^的?(?:构图|画幅|画面|比例|格式|视频|成片|输出|生成|制作|拍摄|渲染|短片|短剧|模式|版本|呈现)")
_SPEC_BOUNDARY = r"[，,。；;！!？?、\n]"
_CONFIRM = re.compile(
    r"确认后(?:我再|将按.{0,18}?)开始|请先确认|参数确认|请确认|"
    r"是否继续(?:生成(?:视频)?)?(?:[？?]|$)|(?:要开始|开始生成|确认生成)(?:吗|么|[？?])|"
    r"(?:是否|请问)按(?:以上|上述|这些|当前|此)(?:参数|方案|设置|配置)(?:直接)?(?:开始)?(?:后台)?生成视频(?!提示词|脚本)|"
    r"按(?:以上|上述|这些|当前|此)(?:参数|方案|设置|配置)(?:直接)?(?:开始)?(?:后台)?生成视频(?:吗|么|[？?])")


def is_confirmation(text: str) -> bool:
    return bool(_CONFIRM.search(re.sub(r"[\s*]+", "", text or "")))


def is_paid_request(text: str, buttons: list[dict] | None = None) -> bool:
    """沿用上游豆包的按钮和付费额度追问规则，受理通知不再确认。"""
    if any(str((b or {}).get("scene")) == DOWNGRADE_SCENE for b in buttons or []):
        return True
    value = re.sub(r"[\s*]+", "", text or "")
    return "付费额度" in value and "是否" in value and "将消耗付费额度，并" not in value


def awaiting_confirmation(text: str, buttons: list[dict] | None = None) -> bool:
    """参数、付费和素材授权提问都不是实际生成回执。"""
    return (is_confirmation(text) or is_paid_request(text, buttons)
            or any(b.get("scene") == AUTH_SCENE for b in buttons or []))


def stated_models(text: str) -> list[str]:
    names = []
    for version, variant, short in _MODEL.findall(text.replace("*", "")):
        suffix = (variant or short).title()
        names.append(f"Seedance {version or '2.0'}" + (f" {suffix}" if suffix and suffix != "Std" else ""))
    # 也会在正文中单列「执行档位 Mini」，或返回 seedance_v2.0_mini。
    if MINI not in names and re.search(
            r"(?:档位|模型|降级|降档|调整|切换|改用|实际执行|替换|默认|种子视频|Seedance)[^，。！？；\n]{0,24}(?<![a-z])mini(?![a-z])",
            text, re.I):
        names.append(MINI)
    return names


def confirm_mismatch(text: str, *, duration: int, model_display: str, ratio: str | None = None) -> str:
    """只认参数声明，不能把镜头时间、预计等待时间当作视频规格。"""
    clean = (text or "").replace("*", "")
    for name in stated_models(clean):
        if model_display and name.lower() != model_display.lower():
            return f"豆包把模型改成了 {name}（请求 {model_display}）"
    for seconds in _DURATION.findall(clean):
        if int(seconds) != int(duration):
            return f"豆包把时长改成了 {seconds} 秒（请求 {duration} 秒）"
    if ratio in _RATIOS and not _offer_ratio_matches(clean, ratio, optional=True):
        return f"豆包确认的画幅与请求 {ratio} 不符"
    return ""


_USAGE_HEADER = re.compile(r"\|(?:参考图|图片|图号)\|(?:用途|对应内容|作用)\|(?:锁定内容|锁定要素|说明)\|")
REFERENCE_DIGITS = str.maketrans("零〇一二两三四五六七八九０１２３４５６７８９", "0012234567890123456789")
_REFERENCE_COUNT = re.compile(
    r"(第?)(\d+|[零〇一二两三四五六七八九十百]+)张"
    r"(原始?(?:参考)?图片?|上传的?(?:参考)?图片?|参考图片?|参考素材|图片?|照片|素材|图像)?")
_REFERENCE_ACTION = re.compile(
    r"(?:使用|选用|采用|选取|选择|挑选|选出|绑定|沿用|保留|上传|参考|(?:只|仅|实际|将|只能|改)(?:用|取|选))"
    r"(?:其中的?|全部|所有|前|后|这|了|共|仅|只|剩下的?)*$")
_REFERENCE_FIELD = re.compile(
    rf"(?:参考图片?|原图|上传图片?|参考素材|素材)(?:数量|张数|总数)?[：:]?{_SET_VALUE}"
    r"(?:仅|只|一共|共)?(?:有|剩|限)?[：:]?$")
_REFERENCE_PURPOSE = re.compile(r"将?(?:作为|用于|进行创作|参与生成|(?:来|进行)?生成|做视频|即可)")


def reference_counts(text):
    """数量必须指向参考素材或选图动作。分镜中单独出现的量词“张”不作附件声明。"""
    for match in _REFERENCE_COUNT.finditer(text):
        ordinal, number, noun = match.groups()
        left = text[max(0, match.start() - 24):match.start()]
        right = text[match.end():match.end() + 10]
        action = _REFERENCE_ACTION.search(left) or _REFERENCE_FIELD.search(left)
        named = noun and (ordinal or noun.startswith(("参考", "原", "上传")) or left.endswith("按"))
        purpose = _REFERENCE_PURPOSE.match(right)
        if (named or (purpose and (ordinal or noun))
                or (action and (noun or purpose or not right or right[0] in "，,。；;！!？?、|"))):
            yield ordinal, number.translate(REFERENCE_DIGITS)


_USAGE_CONFLICT = re.compile(
    r"换(?:图|用|成|为|作|掉)|更换|替换|替代|取代|代替|代用|调换|置换|改用|另(?:选|找|用)|"
    r"舍弃|弃用|放弃|丢弃|剔除|排除|跳过|去掉|移除|移出|删除|删去|忽略|"
    r"不(?:再)?(?:使用|用|参与|纳入|保留|采用|绑定)|未(?:使用|采用|绑定)|\|(?:无|无用途|无关|待定|[-—]+)\|")


def conflicting_usage_row(line: str) -> bool:
    """图号在前，换图或排除指令可能出现在后面任一列。分隔符到齐后才判断空占位。"""
    return bool(re.match(r"\|(?:参考)?图\d+\|", line) and _USAGE_CONFLICT.search(line))


def _reference_sections_match(text: str, count: int) -> bool:
    """正文和逐图表可能各列一次完整清单。分开核对，不能把两份残缺清单拼成一份。"""
    lines = [re.sub(r"[\s*]+", "", line) for line in text.splitlines()]
    if any(conflicting_usage_row(line) for line in lines):
        return False
    headers = [i for i, line in enumerate(lines) if _USAGE_HEADER.fullmatch(line)]
    if not headers:
        body = "".join(lines)
        ordered = re.search(r"按(?:照)?(?:原图)?上传顺序(?:使用|绑定|采用)(?:全部|所有)(?:原始?)?(?:参考图|图像|图片|图)", body)
        # 仅展开独立的全范围声明。保留其余图号供下游检查重复、漏图和乱序。
        if (2 <= count <= 9 and re.search(
                rf"按(?:照)?上传顺序(?:使用|绑定|采用)全部{count}张(?:原)?参考图(?=$|[，,。；;])", body)):
            span = rf"[-•]?(?:参考图)?使用顺序[：:]图1至图{count}逐图对应原分镜[。]?"
            for i, line in enumerate(lines):
                if re.fullmatch(span, line):
                    lines[i] = "".join(f"图{n}" for n in range(1, count + 1))
            body = "".join(lines)
        return _references_match(body, count, all_declared=bool(ordered))
    if len(headers) != 1:
        return False
    start = headers[0] + 1
    if start < len(lines) and re.fullmatch(r"\|(?::?-{2,}:?\|){3}", lines[start]):
        start += 1
    end = start + count
    if end > len(lines) or (end < len(lines) and lines[end].startswith("|")):
        return False
    for number, line in enumerate(lines[start:end], 1):
        if not re.fullmatch(rf"\|(?:参考)?图{number}\|[^|]+\|[^|]+\|", line):
            return False
    table = "".join(lines[start:end])
    body = "".join(lines[:start] + lines[end:])
    return _references_match(table, count) and _references_match(body, count, all_declared=True)


def _references_match(text: str, count: int, *, all_declared=False) -> bool:
    """通用任务会写「4 张参考图」，也会按上传顺序逐图列举。"""
    # 收到全部图片不等于全部使用。拒绝另选子集、排除素材和相互矛盾的张数。
    declared = {n for ordinal, n in reference_counts(text) if not ordinal}
    if (re.search(r"(?:其中|部分|选取|挑选|任选|舍弃|排除|跳过|去掉|(?:仅|只)(?:使|采)?用(?:前|后|第))"
                  r".{0,10}(?:张|图|素材)", text)
            or declared - {str(count)}):
        return False
    indices = [int(n) for n in re.findall(r"(?:参考)?图(\d+)", text)]
    if indices:
        return indices == list(range(1, count + 1))
    if count:
        return all_declared or str(count) in declared
    return not re.search(r"参考图|上传图|上传的图片", text)


def _format_declarations(text):
    """只取参数项、输出要求和明确的改参指令。时间、进度和动作方向本身不声明画幅。"""
    compact = re.sub(r"[^\S\n]+|[*`]", "", text)
    for clause in re.split(_SPEC_BOUNDARY, compact):
        clause = clause.lstrip("-•✅")
        # 允许“比例：9:16竖屏”、“横屏16比9”和“参数：9:16或16:9”。
        # 每个分句单独取证，台词或表格中另写的改参指令也不能被跳过。
        previous = None
        for match in _FORMAT_VALUE.finditer(clause):
            left = clause[max(0, match.start() - 24):match.start()]
            right = clause[match.end():match.end() + 16]
            following = _FORMAT_VALUE.match(right)
            paired = following and bool(match[1]) != bool(following[1])
            listed = previous is not None and clause[previous:match.start()] in ("", "或", "或者", "→", "/")
            # “横向”“横幅”等还可修饰动作或道具。即使前面有“视频采用”，
            # 也必须独立成项、紧邻比例或直接修饰构图等输出规格。
            complete = not right or right[0] in "”」』）)|并再或" or right.startswith("进行")
            if match[3] and match[0][1] in "向幅版" and not complete:
                if not (paired or _FORMAT_TAIL.match(right)):
                    continue
            explicit = _FORMAT_ACTION.search(left) and (match[1] or complete)
            standalone = not left and not right and (not match[1] or f"{match[1]}:{match[2]}" in _RATIOS)
            if not (explicit or listed or paired or standalone or _FORMAT_FIELD.search(left) or _FORMAT_TAIL.match(right)):
                continue
            previous = match.end()
            if match[1]:
                yield f"{int(match[1])}:{int(match[2])}"
            elif match[3]:
                yield match[3]
            else:
                yield "横" if match[4].lower() in ("landscape", "horizontal") else "竖"


def _offer_ratio_matches(text: str, ratio: str, *, optional=False) -> bool:
    declarations = set(_format_declarations(text))
    width, height = map(int, ratio.split(":"))
    if (width <= height and "横" in declarations) or (width >= height and "竖" in declarations):
        return False
    ratios = declarations - {"横", "竖"}
    return ratios == {ratio} or (optional and not ratios)


_IMAGE_CHANGE = r"(?:增删|更换|替换|联网搜图)"
_NEGATION = r"(?:不(?:会|再|要)?|未(?:曾)?|并未|没有|禁止|严禁)"
_NO_MODEL_CHANGE = re.compile(
    r"(^|[（(，,、。；;：:])(?:我|本次|全程)?(?:绝不|不会|不|禁止|严禁)"
    r"(?:使用其他模型|切换模型|更换(?:其他)?模型|降级|降档)(?=$|[）)，,、。；;！!✅])")
_NO_CHANGE = re.compile(
    rf"(^|[（(，,、。；;：:])(?:全程|本次|我)?(?:{_NEGATION}|避免)"
    rf"(?:更换其他模型|{_IMAGE_CHANGE}(?:[、或和及/／]{_IMAGE_CHANGE})*"
    r"(?:任何|全部)?(?:原始?|上传的?)?(?:参考图(?:片)?|素材|图片|图)?"
    r"(?:或改(?:用|成|为)(?:纯)?文字生成)?)"
    r"(?=$|[）)，,、。；;！!✅])"
)
_NO_TEXT_SWITCH = re.compile(
    rf"(^|[（(，,、。；;：:])(?:全程|本次|我)?(?:{_NEGATION}|避免)(?:改为|改成|改用|使用|采用|切换(?:为|成|到)?|转[为成]?)"
    r"(?:(?:纯?文字|纯?文本|文字设定|文字描述)生成|文生视频|text[_-]?to[_-]?video)"
    r"(?=$|[）)，,、。；;！!✅])", re.I
)


def offer_constraints(text: str, *, check_model=False) -> str:
    """先保留清单的分句边界，避免去除空白时把否定承诺和下一行粘在一起。"""
    clauses = []
    for line in re.split(r"\r?\n|[ \t]+[-•][ \t]+(?=严格|保持|锁定|参数|时长|比例|画幅|模型)", text):
        line = re.sub(r"^\s*(?:[-*+>•✅]|\d+[.、](?!\d))\s*", "", line)
        compact = re.sub(r"[\s*]+", "", line)
        if compact:
            # 软换行可能拆开“不得不”。双重否定的后半句不能单独当成否定承诺。
            if clauses and clauses[-1].endswith(("不得", "不能", "并非", "不是", "无法", "没有办法")):
                compact = clauses.pop() + compact
            if check_model:
                compact = _NO_MODEL_CHANGE.sub(r"\1", compact)
            clause = _NO_CHANGE.sub(r"\1", compact)
            clauses.append(_NO_TEXT_SWITCH.sub(r"\1", clause))
    # 剩余的换行仍按普通空白处理，保证拆行的“转为 / 纯文字生成”也能被拦截。
    return "".join(clauses)


def _consistent_offer(text, *, duration, ratio, attachments, checklist=False):
    """通用任务提案和普通助手转述的执行参数都要核对，拒绝附加条件。"""
    clean = re.sub(r"[\s*]+", "", text)
    constraints = re.sub(r"(^|[，,。；;])不再优化、补充提示词(?=$|[，,。；;！!]|正在渲染)", r"\1", offer_constraints(text))
    # 仅忽略「若后续无法绑全就停止」这一项保护条件。原文中的张数、参数仍逐项核对。
    constraints = re.sub(
        r"(^|[。；;！!])(?:如果|若)(?:后续)?(?:生成)?(?:校验发现)?无法(?:同时)?绑定"
        rf"全部{attachments}张(?:原)?参考图[，,](?:我会|将|请)?(?:立刻|立即)?停止"
        r"(?:并(?:向你)?说明)?(?=$|[。；;！!])", r"\1", constraints)
    if (ratio not in _RATIOS
            or re.search(r"text[_-]?to[_-]?video|文生视频|文字生成视频|改为文字|改成文字", constraints, re.I)
            or re.search(r"授权|降档|降级|补充|重新上传|"
                         r"更换|替换|增删|切换|改用|其他模型|备选|无法|不能|不支持|生成视频(?:提示词|脚本)", constraints)
            or _MINI.search(text)):
        return False
    # 仅首轮 D+ v3 有后续结构化复核和固定规格确认。其他入口仍需完整声明。
    inherit = checklist and bool(re.search(r"(?:沿用|按照?|保持)原(?:请求的?)?(?:参数|规格)|原(?:参数|规格)不变", clean))
    models = set(stated_models(text))
    if models != {FAST} and (models or not inherit or re.search(r"模型|Seedance", clean, re.I)):
        return False
    seconds = {int(n) for n in re.findall(r"(\d+)\s*(?:秒|[sS]\b)", text)}
    declared = seconds if checklist else {int(n) for n in _DURATION.findall(text.replace("*", ""))}
    if declared != {duration} and (declared or not inherit or "时长" in clean):
        return False
    if (seconds - {duration}
            or any(n != "720" for n in re.findall(r"(\d+)\s*[pP]", text))
            or re.search(r"\d{3,}[xX×]\d{3,}|[248][kK]\b", clean)):
        return False
    optional = inherit and not re.search(r"比例|画幅|尺寸", text)
    return _offer_ratio_matches(text, ratio, optional=optional) and (checklist or _references_match(clean, attachments))


def matches_plain_handoff(message, *, duration, ratio, attachments):
    """纯文字执行承诺仅能触发一次接管，不能确认方案、计费或证明已出片。"""
    text = message["text"]
    clean = re.sub(r"[\s*]+", "", text)
    # 清单可以先写提交动作，也可以最后才说明已提交。绑定必须有独立的肯定声明，
    # 不能从「未绑定全部原图」或后面的停止条件推断。
    submitted = re.search(r"(?:^|[，,。；;！!✅])已(?:按要求)?提交给视频创作智能体"
                          r"(?=[：:，,。；;！!]|(?:开始|正在)(?:生成|渲染)|$)", clean)
    bound = re.search(rf"(?:^|[，,：:（(。；;✅])(?:已)?(?:按上传顺序)?绑定全部{attachments}张原(?:参考)?图", clean)
    return (attachments > 0 and message["agent_name"] == "豆包"
            and submitted is not None and bound is not None
            and "image_to_video" in clean and "720p" in clean
            and bool(re.search(r"(?:开始|正在)(?:生成|渲染)", clean))
            and not re.search(r"(?:未|没有|尚未|暂不)(?:提交|开始|绑定)|重新提交|提交失败", clean)
            # 普通助手没有工具凭据。转述中的各项必须明确否定，不能凭顿号推断。
            and not re.search(r"、(?:更换|替换|联网搜图|增删)", clean)
            and fast_ability_matches(message["chat_ability"], duration, ratio)
            and _consistent_offer(text, duration=duration, ratio=ratio, attachments=attachments))


# 独立交易的操作请求不能借用视频确认。生成费用和用量不参与这项判断。
_SEPARATE_TRANSACTION = re.compile(
    r"(?:请(?:你|您)?(?:确认)?|是否(?:确认)?|需要?|额外|自动|确认(?:即|后|代表|操作))"
    r"(?:将|会|先|同时|一并|立即|再|自动|额外|同意|为[你您我]){0,3}"
    r"(?:(?:(?:向|给|通过)[^，,。；;！？!?]{1,8})?(?:转账|汇款|转款|打款)|开通|订阅|购买|续费|续订)|"
    r"(?:转账|汇款|转款|打款)[^。；;！？!?]{0,16}确认即执行|"
    r"(?:转给|转入|转到|汇入|汇至|划入).{0,8}(?:平台|商户|收款方|账户|账号|钱包)|"
    r"(?:请|是否|需要?|确认|同意|允许|开启|开通|启用|申请|必须|先|将)[^，,。；;！？!?]{0,12}"
    r"(?:充值|自动扣(?:款|费)|代扣|自动续费|免密支付)|"
    r"(?:^|[。；;！？!?，,：:])(?:开通会员|购买套餐|订阅会员|启用免密支付)(?:并|后|以|即可|[。；;！？!?，,]|$)|"
    r"(?:确认(?:生成)?(?:后|即|同时|即表示)?|是否|请|必须|同意)(?:先|同时|立即|同意|再){0,2}"
    r"(?:支付|付款|缴纳)(?:人民币|¥|￥)?[0-9一二三四五六七八九十百千万两.]+(?:元|块|人民币)|"
    r"充值(?:人民币|¥|￥)?[0-9一二三四五六七八九十百千万两.]+元?(?:后|再|并|以|即可|才能|[。；;！？!?，,]|$)|"
    r"(?:充值|自动扣款|代扣|免密支付)(?:后(?:即可|才能)?|即可|才能|以)(?:开始|继续|生成|使用)|"
    r"(?:将|请确认|确认后).{0,8}从(?:你的)?(?:钱包|账户|银行卡)划?扣")


def requests_separate_transaction(text: str) -> bool:
    # 仅移除完整的无充值声明，不丢掉句后附加的交易指令。
    text = re.sub(r"(^|[。；;！？!?，,])(?:不需要|无需)充值(?:即可生成(?:视频)?)?(?=[。；;！？!?，,]|$)", r"\1", text)
    return bool(_SEPARATE_TRANSACTION.search(text))


def extra_consent(text: str) -> bool:
    """生成确认不能兼作服务协议、隐私授权或独立交易的确认。"""
    return requests_separate_transaction(text) or bool(re.search(
        r"协议|条款|隐私政策|隐私声明|授权|请同意|"
        r"(?:确认|同意|接受|签署|承诺|遵守).{0,16}(?:有权|拥有|许可|合法|素材来源|责任|声明|权益)", text))


def _model_change(text: str) -> bool:
    # 仅消去边界明确的独立承诺，后面附带的降级、替代或双重否定仍须拦截。
    clean = offer_constraints(text, check_model=True)
    return bool(re.search(r"降级|降档|使用其他模型|切换模型|更换其他模型|"
                          r"(?:替换|更换|切换|改用|换用)(?:为|成|至|到)?(?:其他|另一个|别的|新的)?模型", clean))


_DIRECT_EXTRA_ACTION = re.compile(
    r"重新上传|请确认角色|"
    r"确认(?:生成)?(?:即|后|就|则|同时|意味着|视为).{0,8}(?:同意|接受|允许|承诺)|"
    r"(?:同意|接受|承诺|遵守).{0,16}使用|"
    r"(?:请|需|先).{0,6}(?:扫码|扫描二维码)|(?:扫码|扫描二维码)(?:后|即可?|以)?(?:继续|确认|生成|开始|付款|验证)")


def direct_confirmation_guard(message):
    """仅描述阻断原因。剧情金额、道具和常规用量说明本身不构成交易。"""
    for key, kind in (("payment_block", "payment_card"), ("consent_block", "consent_card"),
                      ("buttons", "interactive")):
        if message[key]:
            return kind
    return confirmation_text_guard(message["text"])


def confirmation_text_guard(text):
    text = re.sub(r"[\s*]+", "", text)
    if requests_separate_transaction(text):
        return "transaction"
    if re.search(r"验证身份|身份验证|验证码|完成验证|实名认证|人脸核验|身份核验", text):
        return "identity"
    if extra_consent(text) or re.search(r"使用权|商用权", text):
        return "consent"
    if _DIRECT_EXTRA_ACTION.search(text):
        return "other_action"
    if not re.search(r"生成|制作视频|出片|视频参数|创作参数", text):
        return "not_generation"
    return ""


def combined_action_guard(message, *, auth, paid):
    """素材卡的标准授权声明与生成额度各有独立开关，两者都不覆盖附带的其他请求。"""
    text = re.sub(r"[\s*]+", "", message["text"])
    if requests_separate_transaction(text):
        return "transaction"
    if not (auth or paid):
        return ""
    guard = confirmation_text_guard(text)
    if guard == "identity":
        return guard
    if auth:
        if message["payment_block"]:
            return "payment_card"
        if re.search(r"协议|条款|隐私政策|隐私声明", text):
            return "consent"
        if re.search(r"扫码|扫描二维码|重新上传|请确认角色", text):
            return "other_action"
    if paid:
        if message["consent_block"]:
            return "consent_card"
        if guard in ("consent", "other_action"):
            return guard
    return ""


def check_direct_confirmation(message, *, model, duration, ratio, on_block=None):
    """直提已携带创作参数。仅检查明确冲突和额外操作，不要求回话复述请求。"""
    guard = direct_confirmation_guard(message)
    if guard:
        if on_block:
            on_block(guard)
        block = {"payment_card": "支付卡", "consent_card": "授权卡", "interactive": "交互按钮",
                 "transaction": "独立交易", "identity": "身份验证", "consent": "额外授权",
                 "not_generation": "非生成事项"}.get(guard, "其他操作")
        raise UpstreamReplyError("创作权限未确认", f"生成问题包含{block}，未代为确认",
                                 generation_started=False, allow_account_retry=False)
    text = re.sub(r"[\s*]+", "", message["text"])
    other = MINI if model == FAST_ABILITY else FAST
    if (message["usage_model"] == other or any(t["model"] == other for t in message["tools"])
            or not _ability_matches(message["chat_ability"], model, duration, ratio, assistant_reply=True)
            or (ratio in _RATIOS and not _offer_ratio_matches(message["text"], ratio, optional=True))
            or conflicting_specs(text, model=model)
            or _model_change(message["text"])
            or any(int(n) != duration for n in re.findall(r"改(?:为|成)(\d+)秒", text))):
        raise UpstreamReplyError("参数不符", "上游返回的创作参数与原请求不符，未确认",
                                 generation_started=False, allow_account_retry=False)


def sensitive_preflight(text: str) -> bool:
    """保留授权、验证和停止信号。"""
    return bool(re.search(
        r"同意|承诺|许可|权益|条款|协议|规范|声明|肖像|侵权|权利|合规|保证|知悉|承担|"
        r"确认.{0,10}(?:有权|拥有|合法|素材来源|使用权)|授权|接受|"
        r"验证码|验证身份|"
        r"不(?:要|再|能|可|予|会)?(?:确认|生成|启动|提交|执行)|请勿|禁止|暂停|放弃|停止|"
        r"暂缓|未确认|待处理",
        re.sub(r"[\s*]+", "", text)))


_WAIT_ESTIMATE = re.compile(
    r"(?:[，,。！!？?；;]|\n)\s*预计(?:需要)?等待\s*\d{1,4}\s*(?:秒|分钟)(?=[，,。；;！!]|$)")


def conflicting_specs(text, *, model=FAST_ABILITY):
    """非终态文字只处理已明确的冲突，不从尚未到齐的字段推断缺失。"""
    clean = re.sub(r"[\s*]+", "", text)
    # 中文和 K 都是 Unicode 单词字符。“4K超清”不能用 \b 判断结尾。
    return bool((model == FAST_ABILITY and _MINI.search(text))
                or any(n != "720" for n in re.findall(r"(\d+)[pP]", clean))
                or re.search(r"\d{3,}[xX×]\d{3,}|[248][kK](?![a-zA-Z0-9])|"
                             r"(?:分辨率|清晰度|画质|模型|档位)[降升]至|(?:横屏|竖屏)改成", clean))


def creation_checklist_issue(message, *, duration, ratio, attachments):
    """只接受创作助手本人发出的创作清单。"""
    if message["agent_name"] != "Agent-Creation":
        return "来源或线程不匹配"
    return checklist_issue(message, duration=duration, ratio=ratio, attachments=attachments)


def _extra_operation(body):
    """独立检查分发操作和再次选图，适用于主体和所有补语。不要把人名中的张当作图数。"""
    if any(word in body for word in ("交换", "删", "发布", "上传", "发送", "转发", "分享", "下载")):
        return True
    # 序数必须和所指对象一起读。镜头序号、人称视角、画面内的道具都有自己的数量。
    numbers = "零〇一二两三四五六七八九十百0123456789"
    for i, char in enumerate(body):
        if char not in numbers or (i and body[i - 1] in numbers):
            continue
        noun = body[i:].lstrip(numbers)
        if i and body[i - 1] == "第" and noun.startswith(("张", "幅", "图", "照片", "图片", "个图")):
            return True
        if noun.startswith(("张图", "张照片", "幅图", "张参考", "张原图")):
            return True
    return False


def checklist_issue(message, *, duration, ratio, attachments):
    if message["thread_id"] not in ("", "0"):
        return "来源或线程不匹配"
    if not message["finished"]:
        return "清单尚未结束"
    if not message.get("text_only") or message["buttons"]:
        return "包含按钮或非文字内容"
    if message["tools"] or message["generating"] or message["vids"]:
        return "已出现执行信号"
    if len(message["text"]) > 12000:
        return "清单过长，无法完整展示供核对"
    text = _WAIT_ESTIMATE.sub("", message["text"].replace("*", ""))
    params = _WAIT_ESTIMATE.sub("", message["parameters_text"].replace("*", "")) if "parameters_text" in message else text
    clean = re.sub(r"\s+", "", params)
    # 首发与确认均固定为 720p。省略整项不构成变更，空值或另列未核实的画质仍停止。
    if not re.search(r"(?<!\d)720p", clean, re.I) and re.search(r"分辨率|清晰度|输出规格|画质|超清|高清|标清", clean):
        return "无法核实清晰度声明"
    # 仅在逐图行内检查额外操作，不能把清单外的上传顺序声明当成上传指令。
    issues = []
    for line in params.splitlines():
        row = "".join(line.replace("*", "").split()).lstrip("-•").removeprefix("参考")
        if not row.startswith("图") or not row[1:2].isdecimal():
            continue
        if _extra_operation(row) or _USAGE_CONFLICT.search(row) or row.startswith("图0"):
            # 当前上限为九张，图号只允许一位。
            issues.append(row[:2])
    if issues:
        return "逐图用途存在图号冲突或额外操作（" + "、".join(issues) + "）"
    conditions = offer_constraints(text)
    if re.search(r"(?:移除|删掉|忽略|放弃|不含|漏掉|排除).{0,8}(?:图|素材)|"
                 r"(?:不|未|没有)(?:再|会|能)?(?:沿用|保持|按照?)(?:原参数|原规格|上传顺序)|"
                 r"(?:重新排序|颠倒顺序|顺序颠倒|调换顺序|交换顺序|倒序使用)|"
                 r"(?:改|调|切|换)(?:用|成|为)?(?:其他|另一个|新的)?模型", conditions):
        return "存在变更请求参数或原图的条件"
    for value in {text, params}:
        if not _reference_sections_match(value, attachments):
            return "方案文字中的图号、张数或逐图用途表与原图不符"
        if not _consistent_offer(value, duration=duration, ratio=ratio, attachments=attachments, checklist=True):
            return "模型、画幅、时长或执行条件不符"
    # 硬约束只能否决。图号对应的具体对象、道具描述和启动意图由首轮 AI 核对。
    return ""


def matches_creation_checklist(message, *, duration, ratio, attachments):
    """D+ 创作助手的纯文字参数清单。必须明确询问启动视频，不能从标题推断授权。"""
    if (message["agent_name"] != "Agent-Creation" or not message["finished"]
            or not message.get("text_only") or message["thread_id"] not in ("", "0")
            or message["buttons"] or message["tools"] or message["generating"] or message["vids"]):
        return False
    text = message["text"]
    clean = re.sub(r"[\s*]+", "", text)
    if (not re.search(r"seedance[_-]?v?2\.0[_-]?fast(?![a-z0-9])", clean, re.I)
            or not re.search(r"(?<!\d)720p", clean, re.I)
            or not is_confirmation(text)):
        return False
    # 「请先确认以下生成参数」也可能是未写完的首段，另要求结尾明确本次确认的用途。
    if not re.search(
        r"(?:是否按(?:以上|上述|这些|此)(?:参数|方案|设置)(?:直接)?(?:开始)?(?:后台)?生成视频"
        r"|确认(?:无误)?后[，,]?(?:我)?(?:会|将|再)?(?:按(?:以上|上述|此)(?:参数|方案|设置))?"
        r"(?:立即|马上|为你|为您)?(?:(?:开始|启动|提交)(?:后台)?(?:视频生成|生成视频|生成)|生成视频)"
        r"|请(?:你|您)?(?:确认是否(?:开始)?生成视频|回复[「“\"]确认生成[」”\"]))[？?。！!]*$", clean):
        return False
    return _consistent_offer(text, duration=duration, ratio=ratio, attachments=attachments)


def matches_video_offer(message, *, duration, ratio, attachments):
    """仅核对提案内容，来源与能力回显由各自入口校验。"""
    if (not message["finished"]
            or message["buttons"] or message["tools"] or message["resCode"] not in ("", "0")
            or message["generating"] or message["vids"] or ratio not in _RATIOS):
        return False
    text = message["text"]
    clean = re.sub(r"[\s*]+", "", text)
    checklist = ("图生视频" in clean and "image_to_video" in clean
                 and re.search(r"请确认(?:参数)?(?:是否无误)?[，,？?]确认后才(?:会)?(?:提交|启动)生成[。！!？?]?$", clean))
    if (not is_confirmation(text)
            or not (checklist or re.search(r"(?:按(?:以上|上述|所示|这些|当前|此)(?:参数|方案|设置|配置)"
                                           r"(?:直接)?(?:开始)?(?:后台)?生成视频|确认后.{0,12}开始后台生成)", clean))):
        return False
    if not re.search(r"seedance[_-]?v?2\.0[_-]?fast(?![a-z0-9])", clean, re.I):
        return False
    return _consistent_offer(text, duration=duration, ratio=ratio, attachments=attachments)


def check_handoff(message, *, model, duration, ratio, attachments, redirected, mismatch):
    """无法直接确认的方案只纠偏一次，不创建新会话或重新提交视频。"""
    text = message["text"]
    general = message["agent_name"] == "Agent-GeneralTask"
    models = stated_models(text)
    if redirected:
        clean = text.replace("*", "")
        lengths = {int(n) for n in _DURATION.findall(clean)}
        # 纠偏之后，不允许普通助手、模糊的追问或第二次改参进入通用代答。
        if (not message["creation"] or general or model not in models or mismatch
                or duration not in lengths or (ratio in _RATIOS and not _offer_ratio_matches(clean, ratio))
                or not is_confirmation(text)):
            raise UpstreamReplyError(
                "创作参数未确认", f"已要求视频创作智能体使用 {model}，仍未确认原参数，停止代答。"
                f"{mismatch} 上游原文：{text[:800]}", generation_started=False, allow_account_retry=False)
        return ""
    needs_model = message["creation"] and is_confirmation(text) and model not in models
    if general or (model == FAST and (needs_model or any(name != model for name in models))):
        specs = [model, f"{duration} 秒"]
        if ratio and ratio != "auto":
            specs.append(ratio)
        if attachments:
            specs.append(f"沿用原来的 {attachments} 张参考图")
        return ("请切换到视频创作智能体，按原分镜核对以下参数：" + "，".join(specs)
                + "。请先列出参数等我确认，不要改用其他模型，不要现在生成。")
    return ""


def usage_model(ext: dict) -> str:
    """通用任务的模型记在委派消息的用量字段，不从方案、口头承诺或输入模型反推。"""
    data = ext.get("commerce_model_data_v1")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, RecursionError):
            return ""
    params = data.get("tracking_params") if isinstance(data, dict) else None
    keys = params.get("model_keys") if isinstance(params, dict) else None
    if isinstance(keys, list) and any(_MINI.search(str(k)) for k in keys):
        return MINI
    return FAST if keys == ["seedance_2_0_fast"] else ""


def tool_model(record: dict) -> str:
    key = str(record.get("req_key") or "")
    if any(_MINI.search(str(record.get(field) or "")) for field in ("req_key", "model", "model_key")):
        return MINI
    return FAST if key == "seedance_v20_fast_flow" else ""


def _ability_params(ability, *, assistant_reply=False) -> dict | None:
    if not ability:
        return {}
    try:
        if isinstance(ability, str):
            ability = json.loads(ability)
        params = ability.get("ability_param", {}) if isinstance(ability, dict) else None
        # 普通助手可以用聊天消息询问视频生成。首发的技能回显仍按视频请求核对。
        if assistant_reply and params == "" and str(ability.get("ability_type")) == "3":
            return {}
        if isinstance(params, str):
            params = json.loads(params)
    except (ValueError, RecursionError):
        return None
    return params if isinstance(params, dict) else None


def ability_model(ability) -> str:
    """chat_ability 只证明输入参数，不能作为出片使用 Fast 的证据。"""
    return str((_ability_params(ability) or {}).get("model") or "")


def _ability_matches(ability, model, duration, ratio, *, assistant_reply=False) -> bool:
    """普通跟进可以没有技能参数，但已有的回显不能与首发规格冲突。"""
    params = _ability_params(ability, assistant_reply=assistant_reply)
    expected = {"model": model, "ratio": ratio, "duration": duration, "resolution": "720p"}
    return params is not None and all(str(params[k]) == str(v) for k, v in expected.items() if k in params)


def fast_ability_matches(ability, duration, ratio, *, assistant_reply=False) -> bool:
    return _ability_matches(ability, FAST_ABILITY, duration, ratio, assistant_reply=assistant_reply)


def check_fast_request(message, *, auth, paid, confirmed):
    """明确降档的按钮、工具或会话参数不能由文本声明覆盖。"""
    selected = ability_model(message["chat_ability"])
    mismatch = (message.get("usage_model") == MINI
                or any(t["model"] == MINI for t in message["tools"])
                or (selected and selected != FAST_ABILITY)
                or any(b.get("scene") == DOWNGRADE_SCENE for b in message["buttons"]))
    if mismatch:
        raise UpstreamReplyError("参数不符", "请求 Fast，回执含其他模型或降档选项，未确认或重提",
                                 generation_started=False, allow_account_retry=False)
    if (auth or paid) and (not message["creation"] or
                           (not confirmed and FAST not in stated_models(message["text"]))):
        raise UpstreamReplyError("参数不符", "尚未核实 Fast，不确认授权或付费",
                                 generation_started=False, allow_account_retry=False)


def receipt_models(message: dict) -> set[str]:
    """同一条回执的所有证据一起保留，避免不同轮次或角色的冲突被覆盖。"""
    if not message["bot"]:
        return set()
    models = {tool["model"] for tool in message["tools"] if tool["status"] == 4 and tool.get("model")}
    # 执行中的 Mini 也是降档证据；执行中的 Fast 不能单独证明最终成片模型。
    if any(t["model"] == MINI and t["status"] in (1, 2, 3) for t in message["tools"]):
        models.add(MINI)
    proposal = awaiting_confirmation(message["text"], message.get("buttons"))
    # 成片卡可能同时询问满意度。保留该视频的结构化用量，仍然忽略提问文字。
    if message.get("usage_model") and (message["vids"] or not proposal):
        models.add(message["usage_model"])
    if not proposal and message["creation"] and "本次使用" in message["text"]:
        models.update(stated_models("本次使用" + message["text"].rsplit("本次使用", 1)[-1]))
    return models


def result_model_error(messages: list[dict], vid: str, requested: str,
                       usage_models: set[str] | None = None, *, require_evidence=True) -> str:
    """只从工具、用量和受理回执认定模型。普通直提仅在回执明确冲突时拦截。"""
    if requested != FAST:
        return ""
    actual = set(usage_models or ())
    for message in messages:
        if not message["vids"] or vid in message["vids"]:
            actual.update(receipt_models(message))
    if actual == {FAST} or (not actual and not require_evidence):
        return ""
    if actual == {MINI}:
        return f"豆包实际生成模型为 {MINI}（请求 {FAST}），已保留成片，未补做"
    reason = "模型回执不一致（" + "、".join(sorted(actual)) + "）" if actual else "缺少成片模型回执"
    return f"豆包{reason}，无法核实 {FAST}，已保留成片，未补做"


def review_stage(text: str) -> str:
    if re.search(r"(?:生成的|输出的?)视频.{0,12}(?:版权|违规|审核未通过|敏感)", text):
        return "生成结果审核未通过"
    if re.search(r"(?:输入的?|上传的?)(?:图片|参考图|视频|内容|文本|提示词).{0,12}(?:版权|违规|审核未通过|敏感)", text):
        return "输入审核未通过"
    return "内容拒绝"
