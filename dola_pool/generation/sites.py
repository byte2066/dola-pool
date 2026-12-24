"""站点识别：账号属于 dola.com 还是 doubao.com，以及对外模型名该派给哪个站点的号。

- 账号站点看 cookie 的域名（导入时就定了，不用另存字段）；
- 豆包模型只认下面这几个精确名字。new-api 的 Doubao 任务插件用的官方名
  （doubao-seedance-2-0-260128 等）**不在其中**，照旧按 dola 处理，老接法不受影响。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from pathlib import Path
from urllib.parse import unquote

DOLA = "dola"
DOUBAO = "doubao"
SITE_LABELS = {DOLA: "dola", DOUBAO: "豆包"}

# 对外模型名 → (上游模型, 最长秒数, 是否只有会员能用, 面板显示名)
DOUBAO_MODELS: dict[str, tuple[str, int, bool, str]] = {
    "doubao-seedance-2.0-mini": ("seedance_v2.0_mini", 15, False, "Seedance 2.0 Mini"),
    "doubao-seedance-2.0-fast": ("seedance_v2.0", 15, False, "Seedance 2.0 Fast"),
    "doubao-seedance-2.0": ("seedance_v2.0_std", 15, True, "Seedance 2.0"),
    "doubao-seedance-2.5": ("seedance_v2.5", 30, True, "Seedance 2.5"),
}
DOUBAO_MIN_DURATION = 4


def _norm_model(model) -> str:
    return str(model or "").strip().lower().replace("_", "-")


def is_doubao_model(model) -> bool:
    return _norm_model(model) in DOUBAO_MODELS


def doubao_spec(model) -> tuple[str, int, bool, str] | None:
    return DOUBAO_MODELS.get(_norm_model(model))


def canonical_doubao_model(model) -> str:
    return _norm_model(model)


def site_for_model(model) -> str:
    return DOUBAO if is_doubao_model(model) else DOLA


def doubao_member_only(model) -> bool:
    spec = doubao_spec(model)
    return bool(spec and spec[2])


def site_of_cookies(cookies) -> str:
    """cookie 列表（dict 带 domain）里有 doubao.com 的会话 cookie → 豆包号，否则 dola。"""
    for c in cookies or []:
        if isinstance(c, dict) and "doubao.com" in str(c.get("domain") or ""):
            return DOUBAO
    return DOLA


_CACHE: dict[str, tuple[tuple[int, int, int], str, tuple[str, str] | None]] = {}
_CACHE_LOCK = threading.Lock()


def _doubao_identity(cookies) -> tuple[str, str] | None:
    """只用当前登录对应的用户标识。不同登录的 sessionid 和 uid_tt 都可能不同。"""
    fields = {}
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        domain = str(cookie.get("domain") or "").lower().lstrip(".")
        if domain != "doubao.com" and not domain.endswith(".doubao.com"):
            continue
        key = cookie.get("name")
        if key in ("sessionid", "multi_sids", "flow_cur_user_sec_id") and cookie.get("value"):
            fields.setdefault(key, set()).add(unquote(str(cookie["value"])))
    sessions = fields.get("sessionid", set())
    if len(sessions) != 1:
        return None
    # multi_sids 形如 <用户 ID>:<会话 ID>。不能直接取首项或信任与当前会话不符的旧映射。
    users = set()
    for raw in fields.get("multi_sids", ()):
        for item in raw.split(","):
            uid, _, sid = item.strip().partition(":")
            if sid in sessions and re.fullmatch(r"[1-9][0-9]{7,21}", uid):
                users.add(uid)
    if fields.get("multi_sids") and len(users) != 1:
        return None
    uid = hashlib.sha256(("uid:" + users.pop()).encode()).hexdigest() if users else ""
    secondary = fields.get("flow_cur_user_sec_id", set())
    sec = secondary.pop() if len(secondary) == 1 else ""
    if not re.fullmatch(r"[a-zA-Z0-9_+/-]{32,}={0,2}", sec):
        return (uid, "") if uid else None
    return uid, hashlib.sha256(("sec:" + sec).encode()).hexdigest()


def _state_info(path) -> tuple[str, tuple[str, str] | None]:
    """缓存站点和仅供进程内比较的身份摘要。替换登录文件后自动失效。"""
    if not path:
        return DOLA, None
    p = Path(path)
    try:
        stat = p.stat()
    except OSError:
        return DOLA, None
    signature = stat.st_ino, stat.st_mtime_ns, stat.st_size
    key = str(p)
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] == signature:
            return hit[1], hit[2]
    try:
        state = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DOLA, None
    if not isinstance(state, dict):
        return DOLA, None
    cookies = state.get("cookies_list")
    if not isinstance(cookies, list):
        raw = state.get("cookies")
        cookies = ([dict(v, name=k) for k, v in raw.items() if isinstance(v, dict)]
                   if isinstance(raw, dict) else [])
    site = site_of_cookies(cookies)
    identity = _doubao_identity(cookies) if site == DOUBAO else None
    with _CACHE_LOCK:
        _CACHE[key] = (signature, site, identity)
    return site, identity


def site_of_state_file(path) -> str:
    return _state_info(path)[0]


def doubao_login_keys(path) -> tuple[str, str]:
    return _state_info(path)[1] or ("", "")


# ---------------------------------------------------------------- 生图模型（2.4.0，只接豆包）
# 对外模型名 → (站点, 上游模型名（网页显示名，原样下发）, 支持的比例)。2026-10-19 豆包网页配置：
# 5.0 Flash / 5.0 Pro / 4.5 / 4.0，比例「自动」+ 7 档，一次出 1 张。
# dola 的下载图带「Dola AI」标识且没有官方关闭开关，所以不接 dola 生图。
DOUBAO_IMAGE_RATIOS = ("auto", "9:16", "2:3", "3:4", "1:1", "4:3", "3:2", "16:9")
IMAGE_MODELS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "doubao-seedream-5.0-flash": (DOUBAO, "Seedream 5.0 Flash", DOUBAO_IMAGE_RATIOS),
    "doubao-seedream-5.0-pro": (DOUBAO, "Seedream 5.0 Pro", DOUBAO_IMAGE_RATIOS),
    "doubao-seedream-4.5": (DOUBAO, "Seedream 4.5", DOUBAO_IMAGE_RATIOS),
    "doubao-seedream-4.0": (DOUBAO, "Seedream 4.0", DOUBAO_IMAGE_RATIOS),
}


def image_spec(model) -> tuple[str, str, tuple[str, ...]] | None:
    return IMAGE_MODELS.get(_norm_model(model))


def is_image_model(model) -> bool:
    return _norm_model(model) in IMAGE_MODELS


def _ratio_value(text: str) -> float | None:
    parts = str(text).replace("x", ":").replace("X", ":").replace("×", ":").split(":")
    try:
        w, h = float(parts[0]), float(parts[1])
        return w / h if w > 0 and h > 0 else None
    except (ValueError, IndexError):
        return None


def pick_image_ratio(ratio=None, size=None, allowed: tuple[str, ...] = DOUBAO_IMAGE_RATIOS) -> str | None:
    """请求里的 ratio（如 16:9）或 OpenAI 的 size（如 1536x1024）→ 支持的最接近比例；都没给用「自动」。"""
    raw = str(ratio or "").strip().lower()
    if raw in ("auto", "自动") and "auto" in allowed:
        return "auto"
    want = _ratio_value(raw) if raw else None
    if want is None and size and str(size).lower() != "auto":
        want = _ratio_value(str(size).lower())
    if want is None:
        return "auto" if "auto" in allowed else None
    fixed = [r for r in allowed if r != "auto"]
    return min(fixed, key=lambda r: abs(_ratio_value(r) - want))
