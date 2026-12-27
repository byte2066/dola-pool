"""豆包普通视频会话中 GeneralTask 委派的后台线程。仅从当前会话发现，只读。"""
from __future__ import annotations

import json
import logging
import re
import uuid

from dola_pool.dialogue.work_reply import chain_messages
from dola_pool.generation.doubao_receipts import Receipt

log = logging.getLogger("dola.doubao")


def creation_items(content):
    """创作代理和通用任务助手使用不同的成片卡。忽略用户上传、封面和任意文本中的 URL。"""
    for item in (content.get("creation_block") or {}).get("creations") or []:
        if isinstance(item, dict):
            yield item
    layout = content.get("rich_media_layout_block") or {}
    for media in layout.get("media") or []:
        if isinstance(media, dict) and isinstance(media.get("creation"), dict):
            yield media["creation"]


def model_vid(model):
    if not isinstance(model, dict):
        return ""
    value = model.get("vid") or model.get("video_id") or model.get("VideoID") or model.get("videoId")
    return value.strip() if isinstance(value, str) else ""


def video_id(item):
    video = item.get("video") or {}
    if not isinstance(video, dict):
        return ""
    vid = model_vid(video)
    model = video.get("video_model")
    if isinstance(model, str):
        try:
            model = json.loads(model)
        except (ValueError, RecursionError):
            model = None
    inner = model_vid(model) if isinstance(model, dict) else ""
    if vid and inner and vid != inner:
        return ""
    return vid or inner


def _read_thread(dp, session, ctx, conversation_id, thread_id):
    # 与工作模式 THREAD_JS 相同的查询协议。后台消息的 conversation_id 可不同于主会话。
    body = {"cmd": 3102, "uplink_body": {"pull_thread_message_chain_uplink_body": {
        "thread_id": thread_id, "limit": 20, "direction": 3, "anchor_index": 0, "ext": {}}},
        "sequence_id": str(uuid.uuid4()), "channel": 2, "version": "1"}
    data = dp.dola_api_post_json(session, ctx, "/im/chain/thread_message", body,
                                 label="im/chain/thread_message", referer=f"{dp.BASE}/chat/{conversation_id}",
                                 content_type="application/json; encoding=utf-8")
    if not isinstance(data, dict) or data.get("status_code") not in (None, 0, "0", 2000, "2000"):
        return []
    return [dict(m, thread_id=thread_id) for m in chain_messages(data) if str(m.get("user_type")) == "2"
            and str(m.get("thread_id") or thread_id) == thread_id]


class Delegation:
    """同一会话只要观察到一次委派就保持只读。轮询快照可能截断或被普通回复覆盖。"""

    def __init__(self):
        self.active = False
        self.confirmed = False
        self.execution_seen = False  # 发送前的最后一次读链可能是唯一的执行快照，不等同于委派
        self.ids: dict[str, None] = {}
        self.conversation_id = None
        self.usage_models: set[str] = set()
        self.receipt = Receipt()

    @property
    def read_only(self):
        # 确认已送出与上游实际受理是两个事件。中间可能还会读到旧方案。
        return self.confirmed or self.active or self.execution_seen

    def observe(self, chain):
        for message in chain_messages(chain):
            if str(message.get("user_type")) != "2":
                continue
            for block in message["content_block"]:
                if not isinstance(block, dict):
                    continue
                content = block.get("content") or {}
                task = content.get("complex_task_block")
                ext = message.get("ext")
                if isinstance(ext, dict) and ext.get("agent_name") == "Agent-GeneralTask":
                    # 委派状态和线程标记有时分批返回。普通的「确认后将提交」仍是提案。
                    text = re.sub(r"[\s*]+", "", (content.get("text_block") or {}).get("text") or "")
                    if re.search(r"已按确认方案提交生成|视频正在后台制作|已委派.{0,12}视频生成|"
                                 r"已(?:经)?(?:提交|委派|交给)(?:给|至|到)?后台.{0,12}(?:生成|制作)|"
                                 r"已(?:经)?将视频(?:生成)?任务(?:提交|委派)(?:给|至|到)?后台|"
                                 r"视频(?:生成)?任务已(?:经)?(?:提交|委派)", text):
                        self.active = True
                if not isinstance(task, dict):
                    continue
                thread = task.get("thread_id")
                if isinstance(thread, (str, int)) and thread:
                    self.ids[str(thread)] = None
                    self.active = True
                elif str(task.get("status")) in {"4", "2"}:
                    # 尚未下发线程 ID 也不能再次确认；后续轮询仍可拿到 ID 或主会话成片。
                    self.active = True
        return self.active

    def read(self, dp, session, ctx, conversation_id, chain):
        if self.conversation_id is not None and self.conversation_id != conversation_id:
            raise ValueError("委派线程与原会话不一致")
        self.conversation_id = conversation_id
        self.observe(chain)
        children = []
        for thread in self.ids:
            try:
                messages = _read_thread(dp, session, ctx, conversation_id, thread)
            except Exception as exc:  # 临时失败不允许重提或丢弃主会话已给出的结果
                log.info("豆包后台线程查询暂不可用（%s），继续查原会话", type(exc).__name__)
                continue
            if messages:
                children.append(messages)
        return children
