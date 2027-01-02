"""Bounded, allowlisted video diagnostics; never infer a task state from a code."""
import json
import re


def _json(value, default):
    if isinstance(value, str):
        if len(value) > 16384:
            return default
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return default
    return value


def _number(value):
    if type(value) not in (str, int):
        return None
    value = str(value)
    return value if re.fullmatch(r"[0-9]{1,32}", value) else None


def normalize(value):
    """Keep numeric codes/status and symbolic reasons, never raw ext/URLs/IDs."""
    value = _json(value, {})
    if not isinstance(value, dict):
        return {}
    out = {}
    # 只保存明确的标记，不推测触发内容或把它当作工具错误码。
    if _number(value.get("risk_fake_item")) == "1":
        out["risk_fake_item"] = "1"
    reply_code = _number(value.get("reply_error_code"))
    if reply_code and int(reply_code):
        out["reply_error_code"] = reply_code
    code = _number(value.get("ai_creation_res_code"))
    if code is not None:
        out["ai_creation_res_code"] = code
    tools = _json(value.get("ai_creation_tool_list"), [])
    if isinstance(tools, list):
        records = []
        for tool in tools[:16]:
            if not isinstance(tool, dict):
                continue
            if tool.get("file_type") not in (None, "video"):
                continue
            if tool.get("tool_name") and "video" not in str(tool["tool_name"]).lower():
                continue
            item = {}
            for key in ("status", "fail_code"):
                number = _number(tool.get(key))
                if number is not None:
                    item[key] = number
            reason = tool.get("failure_reason")
            # Keep protocol enums such as cta_limit, not free-form text that
            # may embed credentials, signed URLs or personal information.
            if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason):
                item["failure_reason"] = reason
            if item:
                records.append(item)
        if records:
            out["ai_creation_tool_list"] = records
    return out


def from_message(message):
    return normalize(message.get("ext")) if isinstance(message, dict) else {}


def attach(error, diagnostic):
    """Enrich an existing exception without changing type or retry semantics."""
    diagnostic = normalize(diagnostic)
    if diagnostic:
        error.upstream_error = {**diagnostic, **normalize(getattr(error, "upstream_error", None))}
    return error


def _failure(source):
    """(code, diagnostic) of one exception/result; a nonzero preflight code is not a failed tool."""
    get = source.get if isinstance(source, dict) else lambda key: getattr(source, key, None)
    diagnostic = normalize(get("upstream_error"))
    records = diagnostic.get("ai_creation_tool_list", [])
    last = records[-1] if records else {}
    # A typed final failure (UpstreamGenerationFailed) carries its own confirmed code.
    code = _number(get("failure_code")) or (last.get("fail_code") if last.get("status") == "5" else None)
    return (code if code is not None and int(code) else None), diagnostic


def failure_fields(source):
    """DB/test-result fields. Follows `raise ... from` so the scheduler's summary keeps the code."""
    code, diagnostic = _failure(source)
    depth = 0
    while not code and not diagnostic and isinstance(source, BaseException) and source.__cause__ and depth < 8:
        source, depth = source.__cause__, depth + 1
        code, diagnostic = _failure(source)
    return {"failure_code": code,
            "upstream_error": json.dumps(diagnostic, ensure_ascii=False) if diagnostic else None}


def known_fields(source, row):
    """For later read-backs: never erase or weaken a failure that is already recorded."""
    fields = failure_fields(source)
    if fields["failure_code"]:
        return {key: value for key, value in fields.items() if value is not None}
    if fields["upstream_error"] and not row.get("failure_code"):
        return {"upstream_error": fields["upstream_error"]}
    return {}


COPYRIGHT_CODE = "content_copyright"
COPYRIGHT_MESSAGE = "视频可能涉及版权或第三方权利限制，请调整参考素材或分镜后重试。"
REJECTED_CODE = "content_rejected"
REJECTED_MESSAGE = "生成内容未通过审核，请检查是否涉及侵权或违规，并调整参考素材或提示词。"
INPUT_CODE = "content_input_rejected"
INPUT_MESSAGE = "参考图片未通过审核，请检查图片授权或更换参考图片。"
DUPLICATE_CODE = "content_duplicate"
DUPLICATE_MESSAGE = "相同的生成请求在近 2 小时内未通过审核，本次未提交生成。请调整素材或提示词。"
CONTENT_CODES = {"710092006": COPYRIGHT_CODE, "710082022": REJECTED_CODE,
                 "710092002": INPUT_CODE, "710082031": INPUT_CODE}
# The general assistant sometimes returns a failed video tool without a code.
# Match its entire refusal, never a fragment of an echoed prompt or a diagnostic.
_TOOL_REFUSAL = "【上游生成失败】我无法协助创作这类内容。你可以尝试其他主题，我会尽力为你提供帮助。本次未扣除额度。"

# These already terminate Relay polling. Do not promote ambiguous receipts to failures.
TERMINAL_STAGES = frozenset({"upstream_refused", "plan_blocked", "pre_submission",
                             "generation_failed", "quota_exhausted", "rate_limited"})


def _content_failure(row):
    code, diagnostic = _failure(row)
    if code:
        return CONTENT_CODES.get(code)
    tools = diagnostic.get("ai_creation_tool_list", [])
    if (row.get("error") == _TOOL_REFUSAL and tools
            and all(t.get("status") == "5" and t.get("failure_reason") == "tool_failed" for t in tools)):
        return REJECTED_CODE
    # Some final callbacks carry only tool_failed. Use the classified upstream
    # rejection, never a keyword search through echoed prompts or diagnostics.
    first_line = str(row.get("error") or "").partition("\n")[0]
    if re.match(r"^【上游·版权/侵权】(?:【输入审核未通过】)?(?:输入图片可能涉及版权限制，请更换(?:输入内容)?后重试|该参考图涉嫌侵权，未授权使用)", first_line):
        return INPUT_CODE
    if re.match(
        r"^【上游·版权/侵权】(?:【(?:生成结果审核未通过|输入审核未通过|内容拒绝)】)?(?:"
        r"(?:当前生成内容因为)?视频画面涉及到版权或第三方权利限制，暂无法提供|"
        r"(?:生成的视频|生成的音频)可能涉及版权限制，请更换输入内容后重试)",
        first_line,
    ):
        return COPYRIGHT_CODE
    return None


def public_fields(row, stage=None):
    """Keep raw failure codes, risk flags and diagnostics on the admin side."""
    fields = {"failure_code": None, "upstream_error": None}
    if row.get("status") not in ("failed", "风控"):
        return fields
    if row.get("recover_state") == "watching":
        return {**fields, "error": "视频仍在处理中，请稍后查看"}
    if stage in ("generation_failed", "upstream_refused"):
        if row.get("failure_code") == DUPLICATE_CODE:
            return {**fields, "error": DUPLICATE_MESSAGE, "failure_code": DUPLICATE_CODE}
        code = _content_failure(row)
        if code == INPUT_CODE:
            return {**fields, "error": INPUT_MESSAGE, "failure_code": code}
        if code == COPYRIGHT_CODE:
            return {**fields, "error": COPYRIGHT_MESSAGE, "failure_code": code}
        if code == REJECTED_CODE:
            return {**fields, "error": REJECTED_MESSAGE, "failure_code": code}
    return {**fields, "error": "视频生成失败"}
