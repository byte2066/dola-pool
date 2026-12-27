"""豆包号的纯 API 生图（Seedream）。

协议（2026-10-19 抓包）：
- 提交：/chat/completion，消息文字「生成图片：<提示词>，<比例>」，
  chat_ability = {"ability_type": 3, "ability_param": "{\"ability_param\":{\"model\":\"Seedream 5.0 Flash\",
  \"ratio\":\"16:9\",\"input_box_content\":{...}},\"ability_type\":1}"}；模型名就是网页显示名。
- 没有确认步骤：图片直接在这次请求的流式回复里回来（creation_block → creations[].image），
  或 rich_media_layout_block → media[].creation.image。流里没拿到再去会话里找。
- 下载：官方 /creativity/resource/get_without_watermark（{"uri": [图片 key]}）。号在豆包设置里关了
  「AI 生成水印」就是干净图（复用视频那套自动关水印）；接口失败时退回回复里的正式下载原图（带标识）。

dola 网页的生图同一套协议，但 dola 的下载图带「Dola AI」标识、且没有官方关闭开关，所以不接 dola 生图。
"""
from __future__ import annotations

import json
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any

import requests

import config
from dola_pool.dialogue import upstream_reply
from dola_pool.generation import request_audit, sites
from dola_pool.generation.pure_api_gen import PureApiError, PureLoginExpired, _load_state

log = logging.getLogger("dola.image")

# 无水印接口失败时退回的版本：平台给的正式下载原图（带标识）
FALLBACK_VARIANTS = ("image_ori",)
IMAGE_TIMEOUT = 180


class ImageReplyError(PureApiError):
    """原话单独交给管理面板，避免把长回复作为限流判据或写入日志。"""

    def __init__(self, message: str, reply: str = "", *, throttle_signal: str = ""):
        super().__init__(message)
        self.reply = reply
        self.throttle_signal = throttle_signal


class ImageTextOnlyError(ImageReplyError):
    """会话已结束且只有文字，确认没有生成图片。"""


class ImageThrottledError(ImageReplyError):
    """上游明确拒收，核实会话没有新增请求或作品。"""


class ImageRefusedError(ImageReplyError):
    """上游明确拒绝内容，不换号。"""


class ImageUnconfirmedError(ImageReplyError):
    """已有生成迹象但未拿到原图，不自动重复提交。"""


def _site_module(site: str):
    if site != sites.DOUBAO:
        raise PureApiError(f"生图只支持豆包号（收到站点 {site}）")
    from dola_pool.generation.doubao_gen import _site
    return _site()


def _session(dp, site: str, state_file, proxy: str):
    from protocol import doubao_site
    return dp.setup_session(region=doubao_site.REGION, pc_version=doubao_site.PC_VERSION, proxy=proxy or "",
                            login_pure=True, login_state_file=str(state_file))


def _image_text(prompt: str, ratio: str | None) -> str:
    return f"生成图片：{prompt}" + (f"，{ratio}" if ratio and ratio != "auto" else "")


def image_payload_hook(prompt: str, upstream_model: str, ratio: str | None):
    """把一条普通文字消息改成网页「图像生成」发的请求体。"""
    def hook(payload: dict) -> None:
        # 豆包的智能体从文字里读比例（只放在 ability_param 里它按 1:1 出，2026-10-19 实测），
        # 所以比例同时写进文字；「自动」不写
        text = _image_text(prompt, ratio)
        for message in payload.get("messages") or []:
            for block in message.get("content_block") or []:
                tb = (block.get("content") or {}).get("text_block")
                if isinstance(tb, dict):
                    tb["text"] = text
        param: dict[str, Any] = {"model": upstream_model}
        if ratio:
            param["ratio"] = ratio
        param["input_box_content"] = {"user_input_content": prompt, "reply_message_format": "生成图片：%s"}
        payload["chat_ability"] = {
            "ability_type": 3,
            "ability_param": json.dumps({"ability_param": param, "ability_type": 1},
                                        ensure_ascii=False, separators=(",", ":")),
        }
        ext = payload.setdefault("ext", {})
        ext.pop("use_deep_think", None)
        ext["answer_with_suggest"] = "0"
        ext["sub_conv_firstmet_type"] = "1"
    return hook


_GENERATING = re.compile(r"已生成|生成中|正在.{0,12}(?:生成|绘制|作图|出图)|(?:图片|图像)已开始生成")


def _walk(obj, out: list) -> bool:
    """收集作品，同时记录本次请求是否出现过生成卡或正在生成的提示。"""
    seen = False
    if isinstance(obj, str):
        s = obj.strip()
        if s[:1] in "[{" and ("creation" in s or "gen_image_block" in s):
            try:
                return _walk(json.loads(s), out)
            except ValueError:
                pass
        return False
    if isinstance(obj, dict):
        if str(obj.get("user_type")) == "1":
            return False
        text = obj.get("text_block")
        seen = (isinstance(obj.get("gen_image_block"), dict)
                or bool(obj.get("ai_creation_tool_list")) or str(obj.get("use_creation")) == "1"
                or (isinstance(text, dict) and bool(_GENERATING.search(str(text.get("text") or "")))))
        block = obj.get("creation_block")
        if isinstance(block, dict):
            seen = True
            out.extend(c for c in block.get("creations") or [] if isinstance(c, dict))
        layout = obj.get("rich_media_layout_block")
        if isinstance(layout, dict):
            # 同一张图的 gen_image_block.full_size_url 实际是缩略图，不能用作正式下载。
            for media in layout.get("media") or []:
                if isinstance(media, dict) and isinstance(media.get("creation"), dict):
                    seen = True
                    out.append(media["creation"])
        for field, value in obj.items():
            if field not in ("text_block", "text", "brief", "attachment_block"):
                seen |= _walk(value, out)
    elif isinstance(obj, list):
        for value in obj:
            seen |= _walk(value, out)
    return seen


def _image_state(obj) -> tuple[list[dict], bool]:
    """回复 / 会话里出好的图（按 key 去重、保持顺序）。占位（只有 status/placeholder）不算。"""
    creations: list[dict] = []
    seen = _walk(obj, creations)
    found: dict[str, dict] = {}
    for creation in creations:
        image = creation.get("image")
        if not isinstance(image, dict) or not image.get("key"):
            continue
        urls = {k: v.get("url") for k, v in image.items() if isinstance(v, dict) and v.get("url")}
        if not urls:
            continue
        key = str(image["key"])
        if key in found and "image_ori" in found[key]["urls"] and "image_ori" not in urls:
            continue
        ori = image["image_ori"] if "image_ori" in urls else {}
        found[key] = {"key": key, "urls": urls, "width": ori.get("width"), "height": ori.get("height")}
    return list(found.values()), seen


def find_images(obj) -> list[dict]:
    return _image_state(obj)[0]


def _reply_text(result) -> str:
    texts = [str(t) for t in (getattr(result, "reply_texts", None) or []) if str(t).strip()]
    return (getattr(result, "final_reply_text", "") or " ".join(texts)).strip()


def _content_refused(text: str, code: str = "") -> bool:
    # 普通回复有时会复述提示词中的「不要暴力」等负面约束，不能只按单个主题词拒绝。
    return (str(code) in upstream_reply.CONTENT_CODES or upstream_reply.reply_failure(text) == "内容拒绝"
            or any(marker in text.lower() for marker in (
                "涉及真实人物", "内容违规", "涉嫌违规", "审核未通过", "审核失败", "请更换输入内容",
                "不符合内容规范", "不合规", "涉嫌侵权", "拒绝生成", "政策限制", "policy violation",
                "人脸暂不支持", "未授权使用", "copyright restriction")))


def _check_text_reply(chain, account: str, reply: str, generation_seen: bool, *, has_images: bool) -> str:
    """保留助手正文。只有会话明确结束且只有文字时才提前换号。"""
    from dola_pool.generation.doubao_gen import _iter_raw_messages, throttle_signal
    messages = _iter_raw_messages(chain)
    if not messages or str(messages[-1].get("user_type")) != "2":
        return reply
    msg = messages[-1]
    ext = msg.get("ext") or {}
    texts = []
    plain = True
    for block in msg["content_block"]:
        if not isinstance(block, dict):
            plain = False
            continue
        if str(block.get("is_finish", True)).lower() not in ("1", "true"):
            plain = False
        content = block.get("content") or {}
        if not isinstance(content, dict) or not isinstance(content.get("text_block"), dict):
            plain = False
            continue
        texts.append(str(content["text_block"].get("text") or ""))
    text = "\n".join(texts).strip()
    latest = text or reply
    if has_images or str(ext.get("is_finish")).lower() not in ("1", "true"):
        return latest
    if limited := throttle_signal(ext.get("ai_creation_res_code"), ""):
        signal = "HTTP 429" if limited == "429" else limited
        raise ImageUnconfirmedError(f"{account} 生图会话受限（{signal}），未重复提交", latest,
                                    throttle_signal=signal)
    if str(ext.get("ai_creation_res_code")) in upstream_reply.CONTENT_CODES:
        raise ImageRefusedError(f"{account} 生图被拒绝：{reply[:300] or '内容审核未通过'}", latest)
    if not plain:
        return latest
    if _content_refused(text) or _content_refused(reply):
        raise ImageRefusedError(f"{account} 生图被拒绝：{latest[:300]}", latest)
    if text and not generation_seen:
        raise ImageTextOnlyError(f"{account} 仅收到文字回复，未返回图片", text)
    return latest


_DRAW_FOLLOWUP = "直接绘图，不要改写提示词"


def _check_image_turn(chain, prompt, ratio, first_reply, uploaded=()):
    """只接受本请求的用户消息，不把串线会话的正文或图片写回原任务。"""
    from dola_pool.generation.doubao_gen import _iter_raw_messages
    messages = _iter_raw_messages(chain)
    expected = [_image_text(prompt, ratio)]
    if first_reply:
        expected.append(_image_text(_DRAW_FOLLOWUP, ratio))
    users = [m for m in messages if str(m.get("user_type")) == "1"]
    for i, user in enumerate(users):
        blocks = user["content_block"]
        turn = i // 2 if uploaded else i
        if turn >= len(expected) or len(blocks) != 1 or not isinstance(blocks[0], dict):
            raise ImageUnconfirmedError("生图会话消息不匹配，未重复提交", first_reply)
        content = blocks[0].get("content") or {}
        if uploaded and i % 2 == 0:
            attachments = (content.get("attachment_block") or {}).get("attachments") or []
            uris = [(item.get("image") or {}).get("uri") for item in attachments]
            if not all(uris) or uris != [item.get("uri") for item in uploaded]:
                raise ImageUnconfirmedError("生图参考图不匹配，未重复提交", first_reply)
        elif (content.get("text_block") or {}).get("text") != expected[turn]:
            raise ImageUnconfirmedError("生图会话提示词不匹配，未重复提交", first_reply)
    return messages


def _followup_target(dp, chain, messages, reply, uploaded):
    """只续接完整匹配的首轮普通对话。创作卡、待确认和付费提示不能当成普通回复。"""
    if [str(m.get("user_type")) for m in messages] != (["1", "1", "2"] if uploaded else ["1", "2"]):
        return None
    last = messages[-1]
    ext = last.get("ext") or {}
    if (ext.get("agent_name") != "豆包" or ext.get("ai_creation_res_code")
            or ext.get("finish_reason_chat") not in (None, "succeed:completion")
            or re.search(r"付费|购买|会员|套餐|额度|授权|积分|充值|扣费|审核|违规|确认|敏感|限制|安全政策", reply)):
        return None
    section = dp.find_latest_section_id(chain)
    index = dp.find_latest_message_index(chain)
    if section and index and str(index) == str(last["index_in_conv"]):
        return section, index
    return None


def _request_drawing(dp, session, ctx, headers, conversation_id, target, model, ratio, remaining, uploaded):
    from dola_pool.generation.doubao_gen import _web_followup

    def hook(payload):
        collection = payload["ext"].get("collection_id")
        _web_followup(dp)(payload)
        if uploaded:
            # 附件和文字分为两条消息，必须保留同一轮的关联 ID。
            if not collection:
                raise ValueError("缺少参考图关联 ID")
            payload["ext"]["collection_id"] = payload["option"]["collect_id"] = collection
        image_payload_hook(_DRAW_FOLLOWUP, model, ratio)(payload)

    section, index = target
    return request_audit.submit("续绘提交", dp,
        session, ctx, headers, images=[dict(image, identifier=str(uuid.uuid4())) for image in uploaded],
        audios=[], prompt=_DRAW_FOLLOWUP, duration=5,
        model="", ratio=None, timeout_sec=remaining, video_ability=False,
        conversation_id=conversation_id, section_id=section, last_message_index=index, payload_hook=hook)


def _http_throttle(exc):
    """首发与续绘共用，HTTP 错误正文可能包含豆包业务码。"""
    from dola_pool.generation.doubao_gen import throttle_signal
    message = str(exc)
    if not message.startswith("chat/completion HTTP "):
        return ""
    code = throttle_signal(None, message)
    return "HTTP 429" if code == "429" else code or ""


def _has_submission_evidence(result):
    return (getattr(result, "question_id", "") or getattr(result, "query_question_ids", None)
            or getattr(result, "query_message_indexes", None) or getattr(result, "message_index", None) is not None
            or _reply_text(result) or _image_state([e.get("data") for e in getattr(result, "events", None) or []
                                                    if isinstance(e, dict)])[1])


def _rejected_followup(dp, session, ctx, conversation_id, follow, messages):
    """只有明确的限流错误且原会话未变化才允许调度器重试。"""
    from dola_pool.generation.doubao_gen import _iter_raw_messages
    if (str(follow.error_code) not in {"710022004", "710022002"}
            or follow.conversation_id != conversation_id or _has_submission_evidence(follow)):
        return False
    try:
        current = dp.fetch_single_chain(session, ctx, conversation_id)
        latest = _iter_raw_messages(current)
        return (not _image_state(current)[1] and [m["message_id"] for m in latest] ==
                [m["message_id"] for m in messages] and latest[-1] == messages[-1])
    except Exception:
        return False


def _join_replies(first: str, last: str) -> str:
    if not first:
        return last
    return first if last in ("", "[卡片]", first) else f"{first}\n{last}"


def _download(url: str, out_dir: Path, stem: str) -> Path:
    resp = requests.get(url, timeout=120, headers={"User-Agent": "Mozilla/5.0"},
                        proxies={"http": None, "https": None})
    if resp.status_code != 200 or not resp.content:
        raise PureApiError(f"图片下载失败 HTTP {resp.status_code}")
    ctype = (resp.headers.get("Content-Type") or "").lower()
    ext = "png" if "png" in ctype else "webp" if "webp" in ctype else "jpg"
    path = out_dir / f"{stem}.{ext}"
    path.write_bytes(resp.content)
    return path


def doubao_clean_urls(dp, session, ctx, keys: list[str]) -> tuple[dict[str, str], bool]:
    """豆包官方无水印地址（号关了 AI 水印时是干净图）。返回 ({key: url}, without_watermark)。"""
    data = dp.dola_api_post_json(session, ctx, "/creativity/resource/get_without_watermark",
                                 {"uri": keys}, label="get_without_watermark",
                                 referer=f"{dp.BASE}/chat/")
    body = data.get("data") or {}
    urls = {k: str((v or {}).get("url") or "") for k, v in (body.get("download_image") or {}).items()}
    return {k: u for k, u in urls.items() if u}, bool(body.get("without_watermark"))


def generate_image(*, account: str, prompt: str, model: str, cookie_state_path,
                   ratio: str | None = None, size: str | None = None, n: int | None = None,
                   reference_image_paths: list | None = None, proxy: str = "",
                   output_dir: str | Path = "", timeout: int | None = None) -> dict[str, Any]:
    spec = sites.image_spec(model)
    if spec is None:
        raise PureApiError(f"不是生图模型: {model}")
    site, upstream, ratios = spec
    ratio_value = sites.pick_image_ratio(ratio, size, ratios)
    state_file = Path(cookie_state_path)
    _load_state(state_file)
    dp = _site_module(site)
    session, ctx, headers = _session(dp, site, state_file, proxy)
    try:
        from dola_pool.generation.doubao_gen import _submission_throttle, ensure_no_watermark
        no_watermark = None
        if site == sites.DOUBAO:
            no_watermark = ensure_no_watermark(dp, session, ctx, account)
        uploaded = []
        for path in (dp.normalize_image_paths(reference_image_paths) if reference_image_paths else []):
            try:
                uploaded.append(dp.upload_image(session, ctx, headers, path))
            except Exception as exc:  # noqa: BLE001
                raise PureApiError(f"参考图上传失败（{path.name}）: {str(exc)[:200]}") from exc
        started = time.time()
        try:
            result = request_audit.submit("生图提交", dp,
                session, ctx, headers, images=uploaded, audios=[], prompt=prompt, duration=5, model="",
                ratio=None, timeout_sec=int(timeout or IMAGE_TIMEOUT), video_ability=False,
                payload_hook=image_payload_hook(prompt, upstream, ratio_value))
        except RuntimeError as exc:
            if signal := _http_throttle(exc):
                raise ImageThrottledError(f"{account} 生图提交被限流（{signal}）", throttle_signal=signal) from None
            raise
        if limited := _submission_throttle(result):
            signal = "HTTP 429" if limited == "429" else limited
            if getattr(result, "conversation_id", "") or _has_submission_evidence(result):
                raise ImageUnconfirmedError(f"{account} 生图提交受限（{signal}），受理未确认，未重复提交",
                                            throttle_signal=signal)
            raise ImageThrottledError(f"{account} 生图提交被限流（{signal}）", throttle_signal=signal)
        if result.error:
            msg = f"{result.error_code or 'upstream'}: {result.error}"
            if any(k in msg.lower() for k in ("login", "登录", "未登录", "anonymous", "710012001")):
                raise PureLoginExpired(f"{account} 会话失效: {msg[:200]}")
            if _content_refused(msg, result.error_code):
                raise ImageRefusedError(f"{account} 生图被拒绝：{msg[:300]}", msg)
            raise PureApiError(f"{account} 生图提交失败: {msg[:300]}")
        conversation_id = result.conversation_id
        reply = _reply_text(result)
        first_reply = ""
        previous_index = None
        images, generation_seen = _image_state([e.get("data") for e in result.events])
        generation_seen |= bool(_GENERATING.search(reply))
        if not images and conversation_id:
            # 流断了 / 图在流结束后才落地：去会话里找（最多再等一会儿）
            deadline = started + int(timeout or IMAGE_TIMEOUT)
            while time.time() < deadline:
                try:
                    chain = dp.fetch_single_chain(session, ctx, conversation_id)
                except Exception as exc:  # noqa: BLE001
                    log.info("image 会话轮询异常 %s: %s", account, str(exc)[:160])
                else:
                    # 续发后有短暂的读延迟，首轮旧消息不是本轮的失败回执。
                    if previous_index is not None and (dp.find_latest_message_index(chain) or 0) <= previous_index:
                        time.sleep(min(2, max(0, deadline - time.time())))
                        continue
                    messages = _check_image_turn(chain, prompt, ratio_value, first_reply, uploaded)
                    images, seen = _image_state(chain)
                    generation_seen |= seen
                    try:
                        reply = _check_text_reply(chain, account, reply, generation_seen, has_images=bool(images))
                    except ImageTextOnlyError as exc:
                        if previous_index is not None:
                            exc.reply = _join_replies(first_reply, exc.reply)
                            raise
                        target = _followup_target(dp, chain, messages, exc.reply, uploaded)
                        remaining = int(deadline - time.time())
                        if not target or remaining < 10:
                            raise
                        first_reply, previous_index = exc.reply, target[1]
                        try:
                            follow = _request_drawing(dp, session, ctx, headers, conversation_id,
                                                      target, upstream, ratio_value, remaining, uploaded)
                        except Exception as err:
                            raise ImageUnconfirmedError(f"{account} 续绘提交结果未确认", first_reply,
                                                        throttle_signal=_http_throttle(err)) from err
                        limited = _submission_throttle(follow)
                        signal = "HTTP 429" if limited == "429" else limited or ""
                        if limited and _rejected_followup(dp, session, ctx, conversation_id, follow, messages):
                            raise ImageThrottledError(f"{account} 续绘被限流（{follow.error_code}），确认未受理",
                                                      first_reply, throttle_signal=signal) from None
                        if limited or follow.error or follow.conversation_id != conversation_id:
                            raise ImageUnconfirmedError(f"{account} 续绘回执未确认（{follow.error_code}）",
                                                        _join_replies(first_reply, follow.error),
                                                        throttle_signal=signal) from None
                        reply = _reply_text(follow)
                        images, generation_seen = _image_state([e.get("data") for e in follow.events])
                        generation_seen |= bool(_GENERATING.search(reply))
                        if not images:
                            continue
                    except ImageRefusedError as exc:
                        exc.reply = _join_replies(first_reply, exc.reply)
                        raise
                    if images:
                        break
                time.sleep(min(5, max(0, deadline - time.time())))
        reply = _join_replies(first_reply, reply)
        if not images:
            if _content_refused(reply):
                raise ImageRefusedError(f"{account} 生图被拒绝：{reply[:300]}", reply)
            raise ImageUnconfirmedError(f"{account} 生图超时（{int(time.time() - started)} 秒内未确认原图）", reply)
        if n:
            images = images[:max(1, int(n))]

        clean: dict[str, str] = {}
        without_watermark = False
        if site == sites.DOUBAO:
            try:
                clean, without_watermark = doubao_clean_urls(dp, session, ctx, [img["key"] for img in images])
            except Exception as exc:  # noqa: BLE001
                log.warning("doubao 无水印图片地址获取失败 %s: %s", account, str(exc)[:160])
        out_dir = Path(output_dir or config.DOWNLOAD_DIR)
        saved = []
        for idx, img in enumerate(images):
            url = clean.get(img["key"]) or ""
            source = "get_without_watermark" if url else ""
            if not url:
                for variant in FALLBACK_VARIANTS:
                    if img["urls"].get(variant):
                        url, source = img["urls"][variant], variant
                        break
            if not url:
                continue
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
                path = _download(url, out_dir, f"img_{account}_{uuid.uuid4().hex[:10]}_{idx}")
            except Exception as exc:
                raise ImageUnconfirmedError(f"{account} 已出图但原图下载失败，未重复生成", reply) from exc
            saved.append({"local_path": str(path), "width": img.get("width"),
                          "height": img.get("height"), "source": source})
        if not saved:
            raise ImageUnconfirmedError(f"{account} 出图了但拿不到下载地址", reply)
        unwatermarked = bool(no_watermark) and bool(clean) and without_watermark
        return {"images": saved, "account": account, "conversation_id": conversation_id,
                "model": upstream, "site": site, "ratio": ratio_value, "reply": reply,
                "unwatermarked": unwatermarked, "elapsed": round(time.time() - started, 1)}
    finally:
        session.close()
