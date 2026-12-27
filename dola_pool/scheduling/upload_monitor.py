"""Fast 带图静态代理健康。所有状态更新在同一事件循环，网络检查在线程中执行。"""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
import logging
import time

from dola_pool.generation import doubao_receipts
from dola_pool.network import upload_probe
from dola_pool.scheduling import video_quality

log = logging.getLogger(__name__)
MAX_AGE = 86400
MIN_PROBE = 30
STORAGE_LABELS = tuple(host.split(".")[0] for host in upload_probe.STORAGE)


@dataclass
class Route:
    tag: str
    state: str = "idle"
    last_failure: float = 0
    last_success: float = 0
    reopened_at: float = 0
    next_check: float = 0
    failures: int = 0
    passes: int = 0
    target_index: int = 0
    running: bool = False
    _ticket: object | None = None
    history: list = field(default_factory=list)

    @property
    def trial(self):
        return self._ticket is not None

    def claim(self):
        if self.state not in ("watch", "trial"):
            return None
        if self._ticket is not None:
            raise RuntimeError("上传验证已被占用")
        self._ticket = object()
        return self._ticket

    def trial_reason(self):
        if self.state == "watch":
            return "watch"
        return "probed" if self.passes >= 2 else "expired"

    def release(self, ticket):
        if self._ticket is ticket:
            self._ticket = None

    def expire(self, now):
        if now - max(self.last_failure, self.last_success, self.reopened_at) < MAX_AGE:
            return
        # 不无限探测旧故障，也不在超时后全量放开。下一笔自然上传仍需单独验证。
        if self.state in ("watch", "cooldown", "trial"):
            self.state = "trial"
            self.next_check = self.passes = 0
        elif self.state == "healthy":
            self.state = "idle"

    def failed(self, at, target=None):
        if at <= max(self.last_success, self.last_failure):
            return
        self.expire(at)
        self.last_failure = at
        if target in STORAGE_LABELS:
            self.target_index = STORAGE_LABELS.index(target)
        self.passes = 0
        if self.state in ("watch", "trial", "cooldown"):
            self.cool(at)
        else:
            self.state, self.next_check = "watch", at + MIN_PROBE

    def cool(self, now):
        self.failures += 1
        self.state = "cooldown"
        self.next_check = now + min(300, MIN_PROBE * 2 ** min(self.failures - 1, 4))

    def uploaded(self, at, ticket=None):
        self.release(ticket)
        if at > max(self.last_failure, self.last_success):
            self.last_success = at
            self.state = "healthy"
            self.next_check = self.passes = self.failures = 0

    def record(self, item, now, version):
        self.history = [item, *self.history[:5]]
        # 检查期间可能收到更新的上传、断连或重绑。迟到的检查只供诊断。
        if version != (self.last_failure, self.last_success) or self.state not in ("watch", "cooldown", "trial"):
            return
        if not item["ok"]:
            if self.state == "trial":
                # 旧事故到期后，新的复查失败要有自己的冷却窗口。自动冷却重查不续期。
                self.reopened_at = now
            self.passes = 0
            self.cool(now)
        elif self.state != "trial":
            self.passes += 1
            if self.passes >= 2:
                self.state, self.next_check = "trial", 0
            else:
                self.next_check = now + MIN_PROBE

    def paused(self, now):
        self.expire(now)
        return self.state == "cooldown" or self.trial


def static_routes(conn, *, account=None):
    """与实际调度共用账号库。无表时不做初始化或迁移，不碰动态节点。"""
    bindings = video_quality.static_bindings(conn, account=account)
    if not bindings:
        return {}, {}
    keys = {group for group, _ in bindings.values()}
    rows = conn.execute("SELECT id,protocol,host,port FROM proxies WHERE enabled=1 AND mode='static'"
                        " AND site_scope='doubao' AND protocol='http'" + (" AND id=?" if account else ""),
                        (next(iter(keys)),) if account else ())
    tags = {key: upload_probe.transport_tag(f"{scheme}://{host}:{port}")
            for key, scheme, host, port in rows if key in keys}
    return bindings, {k: v for k, v in tags.items() if v}


def rebound_routes(conn):
    """只读统计已换绑的静态线路，不推断旧归属，也不改变登录环境、探测或派号资格。"""
    import sqlite3
    try:
        rows = conn.execute("""
            SELECT a.account,p.id,p.host,p.port,MAX(e.current_proxy_changed_at,COALESCE(p.created_at,0),m.created_at)
              FROM account_proxy a JOIN proxies p ON p.id=a.proxy_id
              JOIN account_login_environment e ON e.account=a.account
              JOIN accounts_meta m ON m.name=a.account
             WHERE e.site='doubao' AND e.login_proxy_mode='static' AND e.login_proxy_id<>p.id
               AND e.logged_in_at>0 AND e.current_proxy_changed_at>e.logged_in_at
               AND p.enabled=1 AND p.mode='static' AND p.site_scope='doubao' AND p.protocol='http'
        """)
        result = {}
        for name, key, host, port, since in rows:
            tag = upload_probe.transport_tag(f"http://{host}:{port}")
            if tag and since:
                result[name] = (key, since, tag)
        return result
    except sqlite3.OperationalError as exc:
        if str(exc).startswith("no such table:"):
            return {}
        raise


def _new_groups(tags):
    return {key: dict(attempts=0, eof=0, uploaded=0, inferred=0, latest_eof=0, previous_eof=0,
                      latest_ok=0, phases=Counter(), targets=Counter(), sizes=Counter(), last_target="",
                      validation={kind: Counter() for kind in ("watch", "probed", "expired")}) for key in tags}


def _audited(info, tag, start, end):
    return (isinstance(info, dict) and bool(tag) and info.get("tag") == tag
            and type(info.get("at")) in (int, float) and start <= info["at"] <= end)


def _upload_result(item, info, row, attempts):
    if video_quality.transfer_eof(item) and not (item is attempts[-1] and row["status"] == "completed"):
        return "eof"
    return "uploaded" if (info or {}).get("phase") == "uploaded" else "other"


def summarize(rows, bindings, tags, now, *, groups=None, rebound=None, moved=None):
    if groups is None:
        groups = _new_groups(tags)
    for row in rows:
        if not now - 86400 < (row.get("finished_at") or 0) <= now:
            continue
        attempts = doubao_receipts.history(row["attempt_history"])
        for item in attempts:
            name = item.get("account")
            if not isinstance(name, str):
                continue
            key, since = bindings.get(name, (None, 0))
            at = item.get("finished_at") or 0
            start = item.get("started_at")
            if (type(at) not in (int, float) or type(start) not in (int, float)
                    or not start <= at <= row["finished_at"]):
                continue
            if item is attempts[-1] and not doubao_receipts.latest_attempt(row):
                continue
            info = item.get("upload_transport")
            if rebound and name in rebound:
                _, changed_at, tag = rebound[name]
                if (changed_at <= start and _audited(info, tag, start, at)
                        and info.get("phase") in ("uploaded", "unknown", "tunnel", "handshake", "write", "response")):
                    moved[_upload_result(item, info, row, attempts)] += 1
                continue
            if key not in groups or start < since:
                continue
            if info is not None and (not isinstance(info, dict) or info.get("tag") != tags[key]):
                continue
            result = groups[key]
            result["inferred"] += info is None
            result["attempts"] += 1
            outcome = _upload_result(item, info, row, attempts)
            trial = item.get("upload_trial")
            # 两次 HEAD 通过、旧故障到期、首次预警都可能占用验证名额。按实传结果分开。
            if (isinstance(trial, dict) and _audited(info, trial.get("tag"), start, at)
                    and trial.get("reason") in ("watch", "probed", "expired")):
                result["validation"][trial["reason"]][outcome] += 1
            if outcome == "eof":
                result["eof"] += 1
                target = (info or {}).get("target")
                size = (info or {}).get("size")
                if target not in STORAGE_LABELS:
                    target = ""
                if target:
                    result["targets"][target] += 1
                if size in ("small", "medium", "large"):
                    result["sizes"][size] += 1
                if at > result["latest_eof"]:
                    result["last_target"] = target
                    result["previous_eof"], result["latest_eof"] = result["latest_eof"], at
                elif at < result["latest_eof"]:
                    result["previous_eof"] = max(result["previous_eof"], at)
                phase = (info or {}).get("phase")
                if phase not in ("tunnel", "handshake", "write", "response"):
                    phase = "unknown"
                result["phases"][phase] += 1
            elif item.get("conversation_id") or (info or {}).get("phase") == "uploaded":
                result["uploaded"] += 1
                result["latest_ok"] = max(result["latest_ok"], video_quality._uploaded_at(item, at))
    return groups


class UploadMonitor:
    def __init__(self):
        self.routes = {}
        self.slots = asyncio.Semaphore(2)

    def sync(self, conn):
        bindings, tags = static_routes(conn)
        for key, tag in tags.items():
            if key not in self.routes or self.routes[key].tag != tag:
                self.routes[key] = Route(tag)
        for key in set(self.routes) - tags.keys():
            del self.routes[key]
        return bindings, tags

    def for_account(self, conn, name):
        bindings, tags = static_routes(conn, account=name)
        key, _ = bindings.get(name, (None, 0))
        if key not in tags:
            return None
        if key not in self.routes or self.routes[key].tag != tags[key]:
            self.routes[key] = Route(tags[key])
        return self.routes[key]

    def restore(self, groups, now):
        for key, item in groups.items():
            state = self.routes[key]
            state.uploaded(item["latest_ok"])
            for at in (item["previous_eof"], item["latest_eof"]):
                if at > now - MAX_AGE:
                    state.failed(at)
            if item["last_target"]:
                state.target_index = STORAGE_LABELS.index(item["last_target"])
            state.expire(now)

    def priorities(self, bindings, now, stats):
        penalties = {}
        for name, (key, since) in bindings.items():
            route = self.routes.get(key)
            if route and max(route.last_failure, route.last_success) >= since:
                route.expire(now)
                if route.state in ("watch", "cooldown"):
                    penalties[name] = 3
                elif (route.state in ("trial", "healthy")
                      and stats.get(name, {}).get("last_upload_failure", 0)
                      <= max(route.last_failure, route.last_success)):
                    # 探测通过后允许一笔自然流量验证，原有额度、权重、限流等不变。
                    penalties[name] = 0
        return penalties

    async def check(self, conn, key):
        _, tags = self.sync(conn)
        if key not in tags:
            raise ValueError("此线路不支持静态上传诊断")
        route = self.routes[key]
        now = time.time()
        route.expire(now)
        if route.running or (route.history and now - route.history[0]["at"] < MIN_PROBE):
            raise RuntimeError("检查中或距上次检查不足 30 秒")
        route.running = True
        version = route.last_failure, route.last_success
        try:
            async with self.slots:
                _, tags = self.sync(conn)
                if self.routes.get(key) is not route:
                    raise ValueError("代理绑定已改变")
                row = conn.execute("SELECT protocol,host,port,username,password,enabled,mode,site_scope"
                                   " FROM proxies WHERE id=?", (key,)).fetchone()
                if not row or not upload_probe.supported(dict(row)):
                    raise ValueError("代理已停用或解绑")
                target = upload_probe.STORAGE[route.target_index]
                route.target_index = (route.target_index + 1) % len(upload_probe.STORAGE)
                result = await asyncio.to_thread(upload_probe.probe, dict(row), target)
                ok = result["status"] is not None and 200 <= result["status"] < 400
                now = time.time()
                item = dict(at=now, target=target.split(".")[0], ok=ok, **result)
                self.sync(conn)
                if self.routes.get(key) is not route:
                    raise ValueError("代理绑定已改变")
                previous = route.state
                route.record(item, now, version)
                if previous != route.state:
                    # 启动与复查日志只有汇总，不输出代理标识、出口或认证材料。
                    print(f"[upload-watch] {previous}->{route.state} passes={route.passes} "
                          f"stage={item['stage']} ok={int(ok)}", flush=True)
                return item
        finally:
            route.running = False

    async def run(self, conn):
        while True:
            await asyncio.sleep(10)
            now = time.time()
            due = []
            for key, route in self.routes.items():
                route.expire(now)
                if route.next_check and route.next_check <= now and not route.running:
                    due.append(key)
            for key in due:
                try:
                    await self.check(conn, key)
                except (ValueError, RuntimeError):
                    continue
                except Exception as exc:
                    log.warning("上传诊断异常 %s", type(exc).__name__)


def read_snapshot(path, now, bindings, tags, build=None, rebound=None):
    """独立只读快照。在工作线程统计，避免阻塞提交、回执和额度写入。"""
    from contextlib import closing
    from pathlib import Path
    import sqlite3
    from dola_pool.scheduling import delivery_metrics

    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        groups = _new_groups(tags)
        moved = Counter()
        orders = delivery_metrics.evaluate(db, now, build=build, on_recent=lambda row: summarize(
            (row,), bindings, tags, now, groups=groups, rebound=rebound, moved=moved))
        if rebound:
            orders["comparison"]["rebound"] = dict(accounts=len(rebound),
                routes=len({v[0] for v in rebound.values()}), outcomes=dict(moved))
        return dict(orders=orders, groups=groups, capped=False)


async def snapshot(pool, path, *, restore=False, build=None):
    monitor = pool.upload_monitor
    bindings, tags = monitor.sync(pool._conn)
    now = time.time()
    rebound = rebound_routes(pool._conn) if build else {}
    data = await asyncio.to_thread(read_snapshot, path, now, bindings, tags, build, rebound)
    current, keys = monitor.sync(pool._conn)
    if (bindings, tags) != (current, keys) or (build and rebound != rebound_routes(pool._conn)):
        raise RuntimeError("代理绑定已变化，请刷新")
    if restore:
        monitor.restore(data["groups"], now)
    for key, item in data["groups"].items():
        route = monitor.routes[key]
        route.expire(now)
        item.update(state=route.state, trial=route.trial, probing=route.running,
                    next_check=route.next_check, history=list(route.history),
                    latest_eof=max(route.last_failure, item["latest_eof"]),
                    latest_ok=max(route.last_success, item["latest_ok"]))
    return data
