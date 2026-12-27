"""本地只读 Fast 复盘。python -m scripts.replay_upload_routes [--at UNIX秒]

按当前可核对的静态绑定估计同组信号，区分派单前已完结的订单和并发时已失败的上传。
只统计历史中本可提前发现的风险，不推算改派后成功率，不输出账号/代理/素材。
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

from dola_pool.generation import doubao_receipts as receipts
from dola_pool.scheduling import video_quality as quality


def replay(rows, bindings, now):
    counts = Counter()
    groups = defaultdict(Counter)
    accounts = defaultdict(Counter)
    for row in rows:
        at = row["created_at"]
        if not at or not now - 86400 < row["finished_at"] <= now:
            continue
        counts["tasks"] += 1
        earlier = [item for item in rows if item["id"] != row["id"] and item["created_at"] < at
                   and 0 < item["finished_at"] < at]
        routes = quality.upload_health(earlier, at, transport=True)
        # 并发中的上一单尚未结束，只有已经失败的上传尝试可以被当时的进程观察到。
        live = {}
        for item in rows:
            if not item["created_at"] < at <= item["finished_at"]:
                continue
            for prev in receipts.history(item["attempt_history"]):
                end, account = prev.get("finished_at") or 0, prev.get("account")
                if account and live.get(account, ("", 0))[1] < end < at and quality.transfer_eof(prev):
                    live[account] = ("last_transfer_eof", end)
        shared = quality.shared_upload_priority(routes, bindings, at)
        current = quality.shared_upload_priority(quality.with_live_transfers(routes, live, at), bindings, at)
        attempts = receipts.history(row["attempt_history"])
        delivered = row["status"] == "completed" and bool(receipts.latest_attempt(row))
        counts["delivered"] += delivered
        impacted = False
        previous = None
        for index, attempt in enumerate(attempts):
            name = attempt.get("account")
            eof = quality.transfer_eof(attempt)
            group, since = bindings.get(name, (None, 0))
            if since > at:
                group = None
            groups[group]["attempts"] += 1
            groups[group]["eof"] += eof
            accounts[group][name] += eof
            final = delivered and index == len(attempts) - 1
            groups[group]["delivered"] += final
            counts["attempts"] += 1
            if previous and group:
                prefix = "same_group" if group == previous else "different_group"
                counts[prefix + "_next"] += 1
                counts[prefix + "_next_eof"] += eof
            previous = group if eof else None
            impacted |= eof
            individual = quality.upload_priority(routes.get(name, {}), at)
            combined = max(individual, shared.get(name, 0))
            concurrent = max(individual, current.get(name, 0))
            counts["eof"] += eof
            counts["first_eof"] += eof and not index
            for label, priority in (
                    ("account", individual), ("combined", combined), ("concurrent", concurrent)):
                counts[label + "_eof"] += bool(priority and eof)
                counts[label + "_first_eof"] += bool(priority and eof and not index)
                counts[label + "_other"] += bool(priority and not eof)
                counts[label + "_delivered"] += bool(priority and final)
        counts["affected"] += impacted
        counts["affected_delivered"] += impacted and delivered
    incidents = [dict(groups[k], eof_by_account=sorted((n for n in accounts[k].values() if n), reverse=True))
                 for k in groups if k and groups[k]["eof"]]
    return dict(at=int(now), window_seconds=86400, sample_limit=200, at_sample_limit=len(rows) >= 200,
                counts=dict(counts),
                incidents=sorted(incidents, key=lambda row: -row["eof"]),
                unverified_group_attempts=groups[None]["attempts"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--at", type=int, default=int(time.time()))
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    with closing(sqlite3.connect((root / "pool_usage.db").as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("ATTACH DATABASE ? AS jobs", ((root / "tasks.db").as_uri() + "?mode=ro",))
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        bindings = quality.static_bindings(conn)
        rows = quality.select_upload_rows(conn, "jobs", through=args.at)
        print(json.dumps(replay(rows, bindings, args.at), indent=2))


if __name__ == "__main__":
    main()
