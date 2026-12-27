"""豆包扫码诊断。只追加白名单字段，绝不序列化任务、异常或上游原文。"""
import logging
import re
import time
import uuid
from datetime import datetime, timezone

from .diagnostic_log import append_diagnostic

logger = logging.getLogger(__name__)

_PHASES = ("pending", "initializing", "authorizing", "waiting_user", "verifying",
           "success", "duplicate", "failed", "cancelled", "timeout")


def _response(value):
    if not isinstance(value, dict):
        return None
    http = value.get("http")
    if type(http) is not int or not 100 <= http <= 599:
        return None
    result = {"http": http}
    code = str(value.get("code"))
    if re.fullmatch(r"-?[0-9]{1,10}", code):
        result["code"] = code
    return result


class QrDiagnostics:
    """每次加号独立编号。相同轮询只累计次数，人工报告和结束时立即落盘。"""

    def __init__(self):
        self.attempt = uuid.uuid4().hex
        self.previous = None
        self.polls = 0
        self.last_poll = None
        self.displays = 0
        self.warned = False

    def observe(self, job, changes):
        try:
            self._observe(job, changes)
            return True
        except Exception as exc:
            if not self.warned:
                logger.warning("扫码诊断未写入 (%s)", type(exc).__name__)
                self.warned = True
            return False

    def _observe(self, job, changes):
        now = time.time()
        if changes.get("qr_image"):
            self.displays += 1
        if changes.get("qr_check") is not None:
            self.polls += 1
            self.last_poll = now
        elif "qr_check" in changes:
            self.last_poll = None
        phase = job.get("phase")
        route = job.get("login_proxy_source")
        scan = job.get("qr_scan")
        state = {
            "phase": phase if phase in _PHASES else "unknown",
            "route": route if route in ("bound", "bound-unavailable", "direct", "default") else None,
            "qr_get": _response(job.get("qr_get")),
            "qr_check": _response(job.get("qr_check")),
            "qr_scan": scan if scan in ("1", "2", "3", "4", "5") else None,
            "image": bool(job.get("qr_image")),
            "display_count": self.displays,
            "refreshes": int(job.get("qr_refreshes", 0)),
            "verified": job.get("verified") if type(job.get("verified")) is bool else None,
        }
        failed = changes.get("qr_request_failed")
        if "qr_mobile_404" in changes:
            event = "mobile_404"
        elif failed in ("get", "check"):
            event = failed + "_request_failed"
        elif state == self.previous:
            return
        else:
            event = "state"
        issued = job.get("qr_updated_at")
        append_diagnostic("qr_diagnostics", {
            "at": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="milliseconds"),
            "attempt": self.attempt, "event": event, "source": "service",
            "elapsed_ms": round((now - job["started_at"]) * 1000),
            "qr_age_ms": round((now - issued) * 1000) if issued else None,
            "polls": self.polls,
            "last_poll_age_ms": round((now - self.last_poll) * 1000) if self.last_poll else None,
            **state,
        })
        self.previous = state
