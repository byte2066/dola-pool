"""只读汇总管理员 Fast 对照任务。运行 python -m scripts.doubao_trial_report tasks.db。"""
import argparse
import json
import math
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
import sqlite3
from statistics import median

from dola_pool.dialogue.doubao_plan import GROUPS, PREFIX
from dola_pool.generation.doubao_receipts import failure_stage, history, latest


def summarize(path):
    stats = defaultdict(Counter)
    stages = defaultdict(Counter)
    elapsed = defaultdict(list)
    paired = defaultdict(dict)
    inputs = defaultdict(set)
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""
            SELECT id, model, account, conversation_id, status, execution_mode, created_at, finished_at,
                   validation_status, validation_error, recover_state, recovered_at, attempt_history,
                   failure_code, upstream_error, error, delivery_policy, require_unwatermarked,
                   source_strategy, allow_source_fallback
            FROM tasks WHERE id GLOB ? ORDER BY created_at, id
        """, (PREFIX+"*",))
        for record in rows:
            row = dict(record)
            attempt = (history(row["attempt_history"]) or [{}])[-1]
            receipt = latest(row)
            trial = receipt.get("trial", {})
            version = attempt.get("strategy_version")
            group = GROUPS.get(attempt.get("doubao_strategy"))
            label = f"v{version}/{group}" if group and version else "未记录组别"
            counts = stats[label]
            pending = row["status"] in ("queued", "processing") or row["recover_state"] == "watching"
            passed = row["status"] == "completed" and row["validation_status"] == "passed"
            recovered = bool(row["recovered_at"] or row["recover_state"] == "recovered")
            direct = passed and not recovered and attempt.get("outcome") == "completed"
            counts.update(total=1, pending=int(pending), conversation=int(bool(row["conversation_id"])),
                          intent=int(bool(trial.get("intent_at"))), ack=int(bool(trial.get("reply_ack_at"))),
                          tool=int(bool(receipt.get("tool"))), video=int(bool(receipt.get("has_video"))),
                          first_pass=int(direct), recovered=int(passed and recovered), delivered=int(passed),
                          verified=int(passed and receipt.get("binding") == "verified"))
            if not pending and not passed:
                stage = failure_stage(row) or ("video_seen" if receipt.get("has_video") else
                    "tool_seen" if receipt.get("tool") else "no_tool" if row["conversation_id"] else "no_conversation")
                stages[label][stage] += 1
            if passed and row["finished_at"]:
                elapsed[label].append(max(0, row["finished_at"] - row["created_at"]))
            if key := attempt.get("input_group"):
                inputs[label].add(key)
                # 重复样本只取每组首次，不能让后一次成功覆盖首次失败。
                match = (version, key, row["account"], row["delivery_policy"], row["require_unwatermarked"],
                         row["source_strategy"], row["allow_source_fallback"])
                if group:
                    paired[match].setdefault(group, None if pending else bool(direct))
    groups = {}
    for label, counts in sorted(stats.items()):
        durations = sorted(elapsed[label])
        groups[label] = dict(counts, unique_inputs=len(inputs[label]), failures=dict(stages[label]),
                             first_pass_rate=round(counts["first_pass"] / counts["total"], 4),
                             delivery_p50_s=round(median(durations), 1) if durations else None,
                             delivery_p90_s=round(durations[math.ceil(len(durations)*.9)-1], 1) if durations else None)
    pairs = defaultdict(Counter)
    for (version, *_), outcomes in paired.items():
        for left, right in [("A", "B"), ("B", "C"), ("C", "D"), ("D", "D+"), ("A", "D+")]:
            if outcomes.get(left) is None or outcomes.get(right) is None:
                continue
            a, b = outcomes[left], outcomes[right]
            key = "both" if a and b else "left_only" if a else "right_only" if b else "neither"
            pairs[f"v{version}/{left} vs {right}"][key] += 1
    return {"groups": groups, "first_pass_pairs": dict(pairs)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    print(json.dumps(summarize(parser.parse_args().database), ensure_ascii=False, indent=2))
