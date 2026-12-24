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
_DURATION = re.compile(r"(?:时长\s*(?:[：:]|为|是)?\s*|生成\s*(?:一(?:条|段))?\s*)(\d{1,2})\s*(?:秒|s\b)", re.I)
_RATIO = re.compile(r"(?<!\d)(\d{1,2})\s*[:：]\s*(\d{1,2})(?!\d)")
_RATIOS = {"16:9", "9:16", "1:1", "4:3", "3:4", "21:9", "9:21", "3:2", "2:3"}
_CONFIRM = re.compile(
    r"确认后(?:我再|将按.{0,18}?)开始|请先确认|参数确认|请确认|"
    r"是否继续(?:生成(?:视频)?)?(?:[？?]|$)|(?:要开始|开始生成|确认生成)(?:吗|么|[？?])|"
    r"(?:是否|请问)按(?:以上|上述|这些|当前|此)(?:参数|方案|设置|配置)(?:直接)?(?:开始)?(?:后台)?生成视频(?!提示词|脚本)|"
    r"按(?:以上|上述|这些|当前|此)(?:参数|方案|设置|配置)(?:直接)?(?:开始)?(?:后台)?生成视频(?:吗|么|[？?])")


def is_confirmation(text: str) -> bool:
    return bool(_CONFIRM.search(re.sub(r"[\s*]+", "", text or "")))


def is_paid_request(text: str, buttons: list[dict] | None = None) -> bool:
    if any(b.get("scene") == DOWNGRADE_SCENE for b in buttons or []):
        return True
    value = re.sub(r"[\s*]+", "", text or "")
    return "付费额度" in value and ("是否" in value or is_confirmation(value)
                                  or bool(re.search(r"确认|继续.{0,6}[？?]", value)))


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
    if ratio in _RATIOS:
        candidates = {f"{int(left)}:{int(right)}" for left, right in _RATIO.findall(clean)}
        if candidates.intersection(_RATIOS) - {ratio}:
            return f"豆包确认的画幅与请求 {ratio} 不符"
    return ""


_USAGE_HEADER = re.compile(r"\|(?:参考图|图片|图号)\|(?:用途|对应内容|作用)\|(?:锁定内容|锁定要素|说明)\|")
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
        return _references_match("".join(lines), count)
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
    return _references_match(table, count) and _references_match(body, count, has_table=True)


def _references_match(text: str, count: int, *, has_table=False) -> bool:
    """通用任务会写「4 张参考图」，也会按上传顺序逐图列举。"""
    # 收到全部图片不等于全部使用。拒绝另选子集、排除素材和相互矛盾的张数。
    if (re.search(r"(?:其中|部分|选取|挑选|任选|舍弃|排除|跳过|去掉|(?:仅|只)(?:使|采)?用(?:前|后|第))"
                  r".{0,10}(?:张|图|素材)", text)
            or any(int(n) != count for n in re.findall(r"(\d+)张", text))):
        return False
    indices = [int(n) for n in re.findall(r"(?:参考)?图(\d+)", text)]
    if indices:
        return indices == list(range(1, count + 1))
    if count:
        return has_table or bool(re.search(r"\d+张(?:原始?)?(?:参考图|图片|上传图|图像|素材|图)", text))
    return not re.search(r"参考图|上传图|上传的图片", text)


def _offer_ratio_matches(text: str, ratio: str) -> bool:
    normalized = re.sub(r"(?<=\d)\s*[比∶/：:]\s*(?=\d)", ":", text)
    ratios = {f"{int(a)}:{int(b)}" for a, b in _RATIO.findall(normalized)}
    if ratios != {ratio}:
        return False
    width, height = map(int, ratio.split(":"))
    if width <= height and re.search(r"横(?:屏|幅(?!\s*(?:通知|提示|消息))|版|向|构图)|landscape|horizontal", text, re.I):
        return False
    if width >= height and re.search(r"竖(?:屏|幅|版|向|构图)|portrait|vertical", text, re.I):
        return False
    return True


def offer_requires_payment(text: str) -> bool:
    # 「视频生成消耗较高」是普通确认提示，不能由此授权支付或使用付费额度。
    return bool(re.search(
        r"付费|支付|收费|扣费|费用|充值|会员|订阅|积分|额度|余额|扣款|扣除|扣点|付钱|"
        r"加收|另收|收取|需付|付款|付出|价款|价格|计费|服务费|开通|购买|"
        r"[零〇一二两三四五六七八九十百千万亿半]+(?:元|块钱|点数|金币|代币)|"
        r"[¥￥$€£]|人民币|RMB|CNY|USD|(?:消耗|需扣|扣减|花费|扣取|扣).{0,12}(?:元|币|点|块)|"
        r"\d(?:元|块钱|点数|个?\w{0,4}币)", text, re.I))


_IMAGE_CHANGE = r"(?:增删|更换|替换|联网搜图)"
_NEGATION = r"(?:不(?:会|再|要)?|未(?:曾)?|并未|没有|禁止|严禁)"
_NO_CHANGE = re.compile(
    rf"(^|[（(，,、。；;：:]){_NEGATION}"
    rf"(?:更换其他模型|{_IMAGE_CHANGE}(?:[、或和及/／]{_IMAGE_CHANGE})*"
    r"(?:任何|全部)?(?:原始?|上传的?)?(?:参考图(?:片)?|素材|图片|图)?"
    r"(?:或改(?:用|成|为)(?:纯)?文字生成)?)"
    r"(?=$|[）)，,、。；;！!✅])"
)
_NO_TEXT_SWITCH = re.compile(
    rf"(^|[（(，,、。；;：:])(?:{_NEGATION}|避免)(?:改为|改成|改用|切换(?:为|成|到)?|转[为成]?)"
    r"(?:(?:纯?文字|纯?文本|文字设定|文字描述)生成|文生视频|text[_-]?to[_-]?video)"
    r"(?=$|[）)，,、。；;！!✅])", re.I
)


def offer_constraints(text: str) -> str:
    """先保留清单的分句边界，避免去除空白时把否定承诺和下一行粘在一起。"""
    clauses = []
    for line in re.split(r"\r?\n|[ \t]+[-•][ \t]+(?=严格|保持|锁定|参数|时长|比例|画幅|模型)", text):
        line = re.sub(r"^\s*(?:[-*+>•✅]|\d+[.、](?!\d))\s*", "", line)
        compact = re.sub(r"[\s*]+", "", line)
        if compact:
            # 软换行可能拆开“不得不”。双重否定的后半句不能单独当成否定承诺。
            if clauses and clauses[-1].endswith(("不得", "不能", "并非", "不是", "无法", "没有办法")):
                compact = clauses.pop() + compact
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
    if (ratio not in _RATIOS or offer_requires_payment(clean)
            or re.search(r"text[_-]?to[_-]?video|文生视频|文字生成视频|改为文字|改成文字", constraints, re.I)
            or re.search(r"授权|降档|降级|补充|重新上传|"
                         r"更换|替换|增删|切换|改用|其他模型|备选|无法|不能|不支持|生成视频(?:提示词|脚本)", constraints)
            or _MINI.search(text) or set(stated_models(text)) != {FAST}
            or {int(n) for n in _DURATION.findall(text.replace("*", ""))} != {duration}):
        return False
    if (any(int(n) != duration for n in re.findall(r"(\d+)\s*(?:秒|[sS]\b)", text))
            or any(n != "720" for n in re.findall(r"(\d+)\s*[pP]", text))
            or re.search(r"\d{3,}[xX×]\d{3,}|[248][kK]\b", clean)):
        return False
    return _offer_ratio_matches(text, ratio) and (
        _reference_sections_match(text, attachments) if checklist else _references_match(clean, attachments))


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


def matching_general_offer(message, *, duration, ratio, attachments):
    """仅通用任务助手明确询问启动视频且完整列出 Fast 参数时才可确认。"""
    return (message["agent_name"] == "Agent-GeneralTask"
            and fast_ability_matches(message["chat_ability"], duration, ratio)
            and matches_video_offer(message, duration=duration, ratio=ratio, attachments=attachments))


def sensitive_preflight(text: str) -> bool:
    """授权声明和额外费用也可能只以文字出现，跨快照保留这类信号。"""
    return bool(re.search(
        r"同意|承诺|许可|权益|条款|协议|规范|声明|肖像|侵权|权利|合规|保证|知悉|承担|"
        r"确认.{0,10}(?:有权|拥有|合法|素材来源|使用权)|授权|接受|"
        r"扣减|扣取|扣除|余额|消耗.{0,8}(?:次|秒)|开通|购买|续费|续订|缴费|付费|自动扣|验证码|验证身份|"
        r"不(?:要|再|能|可|予|会)?(?:确认|生成|启动|提交|执行)|请勿|禁止|暂停|放弃|停止|"
        r"暂缓|未确认|待处理",
        re.sub(r"[\s*]+", "", text)))


_WAIT_ESTIMATE = re.compile(
    r"(?:[，,。！!？?；;]|\n)\s*预计(?:需要)?等待\s*\d{1,4}\s*(?:秒|分钟)[。！!]?\s*$")
_GENERATE_END = re.compile(
    r"(?:是否按(?:以上|上述|这些|此)(?:参数|方案|设置)(?:直接)?(?:开始)?(?:后台)?生成视频"
    r"|是否(?:确认|开始|确认开始)生成视频"
    r"|确认(?:无误)?后[，,]?(?:我)?(?:会|将|再|就|就会)?(?:按(?:以上|上述|此)(?:参数|方案|设置))?"
    r"(?:立即|马上)?(?:为你|为您)?(?:(?:开始|启动|提交)(?:后台)?(?:视频生成|生成视频|生成)|生成视频)"
    r"|请(?:你|您)?(?:确认是否(?:开始)?生成视频|回复[「“\"]确认生成[」”\"]))[？?。！!]*")
_REVIEW_END = re.compile(r"请(?:你|您)?确认(?:以上|上述|这些)(?:视频生成|生成)?参数是否无误[？?。！!]*")


def conflicting_specs(text):
    """非终态文字只处理已明确的冲突，不从尚未到齐的字段推断缺失。"""
    clean = re.sub(r"[\s*]+", "", text)
    # 中文和 K 都是 Unicode 单词字符。“4K超清”不能用 \b 判断结尾。
    return bool(_MINI.search(text) or any(n != "720" for n in re.findall(r"(\d+)[pP]", clean))
                or re.search(r"\d{3,}[xX×]\d{3,}|[248][kK](?![a-zA-Z0-9])|(?:降|升)至|(?:横屏|竖屏)改成", clean))


def creation_checklist_issue(message, *, duration, ratio, attachments):
    """D+ v3 只解析完整的创作助手清单。等待预估必须是独立的末尾附注。"""
    if message["agent_name"] != "Agent-Creation":
        return "来源或线程不匹配"
    return _checklist_issue(message, duration=duration, ratio=ratio, attachments=attachments)


_NAMED_USE_CONFLICT = re.compile(
    r"互换|倒序|逆序|反序|对调|颠倒|调序|重排|换序|反转顺序|顺序|倒着|反着|省略|不参与|不纳入|"
    r"弃图|仅作|仅供|只用|改成|改作|改做|改用|减至|增加至|绑定|首图|尾图|参考图|原图|素材|"
    r"纯文本|纯文字|文生|确认|提交|创建|启动|发起|执行|生成|任务|后台|排队|受理|渲染|模型|"
    r"分辨率|清晰度|时长|比例|画幅|另需|额外|扣费|支付|购买|开通|授权|同意|许可|请先|"
    r"待定|待选|可选|占位|预览|示例|具体用途|如果|需要|新增|另|仅|舍去|"
    r"视频|影片|短片|成片|本片|作品|制作|创作|输出|[二两三四五六七八九十多\d]+(?:部|条|份)|"
    r"不(?!锈钢)|未|无(?!袖)|并非|非用于|没|勿|别用|拒绝|禁止")

_SPEC_TITLE = re.compile(r"✅?(?:视频)?(?:生成)?(?:方案|参数)[：:]?")
_USAGE_TITLE = re.compile(r"(?:全部)?(?:原图|参考图)用途(?:（按上传顺序）)?[：:]?")
_USAGE_LINE = re.compile(
    r"图([1-9]\d?)(?:（[^（）()：:。！？?!；;]{1,40}）|\([^（）()：:。！？?!；;]{1,40}\))?[：:]"
    r"([^。！？?!；;：:]{1,160})(?:[；;]用于([^。！？?!；;：:]{1,160}))?。?")
_USAGE_DESCRIPTION = re.compile(
    r"锁定.+|.+(?:造型|衣着|服饰|环境|场景|外观|材质|形态|效果)(?:锁定|参考)")
_VISUAL_USES = ("特效参考", "外观参考", "造型参考", "材质参考", "形态参考", "环境参考")
# 补充用途只接受镜头说明或并列的动作短语，不能跟随其他请求或独立分句。
_SHOT_USE = re.compile(
    r"[\u4e00-\u9fff0-9、·]{1,80}(?:外观参考|造型参考|环境参考|出镜|镜头|动作|姿态|特写|画面|表演)"
    r"|(?:[\u4e00-\u9fff]{2,12}、){1,6}[\u4e00-\u9fff]{2,12}")


def visual_use_for_review(line, *, partial=False):
    """仅在独立图号已锁定具体对象时，区分该对象的视觉用途和弃图条件。"""
    compact = re.sub(r"[\s*]+", "", line).lstrip("-•").removeprefix("参考")
    row = _USAGE_LINE.fullmatch(compact)
    if not row or row[3] or compact.count("仅") != 1:
        return line
    use = re.fullmatch(r"锁定(.+)[，,]仅作([\u4e00-\u9fff]{0,20})", row[2])
    if not use or _USAGE_CONFLICT.search(compact) or _NAMED_USE_CONFLICT.search(compact.replace("仅", "")):
        return line
    locked, tail = use.groups()
    # 对象可省略或复述已锁定的特征。未完成的行只允许这类短语的前缀。
    partial = partial and not compact.endswith("。")
    if tail.startswith("为"):
        description = tail[1:]
        for i in range(min(12, len(description)) + 1):
            if description[:i] not in locked:
                continue
            suffix = description[i:]
            if suffix in _VISUAL_USES or (partial and any(u.startswith(suffix) for u in _VISUAL_USES)):
                return line.replace("仅", " ")
    elif partial and not tail:
        return line.replace("仅", " ")
    return line


def _ordered_use(line, number):
    """图号必须独立且有可识别的用途。名称、句号和补充用途可选，整行仍须检查冲突。"""
    line = line.removeprefix("参考")
    row = _USAGE_LINE.fullmatch(line)
    return (row is not None and row[1] == str(number) and _USAGE_DESCRIPTION.fullmatch(row[2]) is not None
            and (row[3] is None or _SHOT_USE.fullmatch(row[3]) is not None)
            and not _USAGE_CONFLICT.search(line) and not _NAMED_USE_CONFLICT.search(line))


def named_checklist_issue(message, *, duration, ratio, attachments):
    """通用或普通助手的逐图清单。参数、用途和最后的启动询问各自独立核对。"""
    lines = [re.sub(r"[\s*]+", "", line).lstrip("-•") for line in message["text"].splitlines() if line.strip()]
    if lines and lines[0] == f"已核对，{attachments}张参考图均可用。":
        lines.pop(0)
    if lines and _SPEC_TITLE.fullmatch(lines[0]):
        lines.pop(0)
    fields = (r"模型[：:]Seedance2\.0Fast", rf"时长[：:]{duration}秒",
              rf"(?:比例|画幅)[：:]{ratio}(?:竖屏|横屏)?", r"(?:清晰度|输出规格)[：:]720p")
    if not all(any(re.fullmatch(field, line, re.I) for line in lines[:4]) for field in fields):
        return "缺少本次视频的独立参数声明"
    lines = lines[4:]
    if lines and _USAGE_TITLE.fullmatch(lines[0]):
        lines.pop(0)
    if not attachments or len(lines) <= attachments:
        return "逐图用途或确认请求缺失"
    for i, line in enumerate(lines[:attachments], 1):
        if not _ordered_use(line, i):
            return "逐图用途缺失、顺序错误或存在附加条件"
    # 不允许在图号清单前后夹入另一个任务、换图或改参指令。
    if not re.fullmatch(
            rf"(?:(?:全部)?{attachments}张(?:原图|参考图)均已收到(?:，可按(?:上传)?顺序(?:绑定|使用)|并可使用)。)?"
            r"(?:视频生成消耗较高(?:[，,。]|，确认后将按上述方案开始后台生成。))?"
            r"是否(?:按(?:以上|上述)参数)?开始生成视频[？?]", "".join(lines[attachments:])):
        return "末句未明确请求本次生成，或存在额外条件"
    return _checklist_issue(message, duration=duration, ratio=ratio, attachments=attachments)


def _checklist_issue(message, *, duration, ratio, attachments):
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
    if not re.search(r"seedance[_-]?v?2\.0[_-]?fast(?![a-z0-9])", clean, re.I):
        return "缺少 Fast 模型声明"
    if not re.search(r"(?<!\d)720p", clean, re.I):
        return "缺少 720p 输出规格"
    if not _reference_sections_match(params, attachments):
        return "方案文字中的图号、张数或逐图用途表与原图不符"
    if re.search(r"(?:改|变|调整|缩短|延长)(?:至|到|成|为)|(?:移除|删掉|忽略|放弃|不含|漏掉|排除).{0,8}(?:图|素材)|"
                 r"(?:重新排序|颠倒顺序|顺序颠倒|调换顺序|交换顺序|倒序使用|仅作示例)|"
                 r"(?:改|调|切|换)(?:用|成|为)?(?:其他|另一个|新的)?模型", offer_constraints(text)):
        return "存在变更请求参数或原图的条件"
    if not all(_consistent_offer(value, duration=duration, ratio=ratio, attachments=attachments, checklist=True)
               for value in {text, params}):
        return "模型、画幅、时长或执行条件不符"
    # 只接受独立的末句。单靠标题、开头的“请先确认”或含糊的“是否无误”不能启动。
    last = re.split(r"[。！？!?；;\n]+", text.rstrip("。！？!? \r\n"))[-1]
    last = re.sub(r"\s+", "", last).lstrip("-•")
    if message["agent_name"] in ("Agent-GeneralTask", "豆包"):
        # 清单末段已完整校验，普通消耗提示可能和启动询问在同一句中。
        last = re.sub(r"^视频生成消耗较高[，,]", "", last)
    if _GENERATE_END.fullmatch(last):
        return ""
    if (_REVIEW_END.fullmatch(last)
            and re.search(r"(?:^|[。！？；])我(?:将|会)按[^。！？；]{1,28}参考图(?:制作|生成)"
                          r"(?:一条|一段)?[^。！？；，,]{0,24}视频(?=[，,。；！])", clean)):
        return ""
    return "末句未明确请求确认本次视频生成"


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
        ratios = {f"{int(a)}:{int(b)}" for a, b in _RATIO.findall(clean)}
        # 纠偏之后，不允许普通助手、模糊的追问或第二次改参进入通用代答。
        if (not message["creation"] or general or model not in models or mismatch
                or duration not in lengths or (ratio in _RATIOS and ratio not in ratios)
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


def _ability_params(ability) -> dict | None:
    if not ability:
        return {}
    try:
        if isinstance(ability, str):
            ability = json.loads(ability)
        params = ability.get("ability_param", {}) if isinstance(ability, dict) else None
        if isinstance(params, str):
            params = json.loads(params)
    except (ValueError, RecursionError):
        return None
    return params if isinstance(params, dict) else None


def ability_model(ability) -> str:
    """chat_ability 只证明输入参数，不能作为出片使用 Fast 的证据。"""
    return str((_ability_params(ability) or {}).get("model") or "")


def fast_ability_matches(ability, duration, ratio) -> bool:
    """普通跟进可以没有技能参数，但已有的回显不能与首发规格冲突。"""
    params = _ability_params(ability)
    expected = {"model": FAST_ABILITY, "ratio": ratio, "duration": duration, "resolution": "720p"}
    return params is not None and all(str(params[k]) == str(v) for k, v in expected.items() if k in params)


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
                       usage_models: set[str] | None = None) -> str:
    """按目标成片核对工具、用量和受理回执。用户要求和确认方案均不能证明实际模型。"""
    if requested != FAST:
        return ""
    actual = set(usage_models or ())
    for message in messages:
        if not message["vids"] or vid in message["vids"]:
            actual.update(receipt_models(message))
    if actual == {FAST}:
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
