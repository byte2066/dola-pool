"""账号维度的生成记录。和任务共用写事务，独立于原任务及其媒体的保留期。"""
import json
import math
import sqlite3

from dola_pool.generation import request_audit


_COLUMNS = """id, account, status, task_type, model, duration, error, created_at, started_at,
              attempt_started_at, attempt, attempted_accounts, attempt_history, recover_state,
              work_pair_state"""
_TERMINAL = ("completed", "failed")


def _decode(value, kind):
    try:
        result = json.loads(value or "null")
    except (ValueError, TypeError, RecursionError):
        return kind()
    return result if isinstance(result, kind) else kind()


def _time(*values):
    for value in values:
        if isinstance(value, (float, int)) and 0 < value < 253402300800 and math.isfinite(value):
            return value
    return 0


def _attempts(row):
    history = [a for a in _decode(row["attempt_history"], list)
               if isinstance(a, dict) and isinstance(a.get("account"), str) and a["account"]]
    # 老记录只有最终账号，尝试名单本身不能证明其他账号失败。
    if not history and row["account"]:
        history = [{"account": row["account"], "started_at": row["attempt_started_at"]}]
    if not history:
        return
    # Dola 会按字节数裁掉最老的回执。用完整派号顺序对齐，不能覆盖之前的账号。
    names = _decode(row["attempted_accounts"], list)
    offset = 0
    if len(names) > len(history) and names[-len(history):] == [a["account"] for a in history]:
        offset = len(names) - len(history)
    elif not names and isinstance(row["attempt"], int):
        offset = max(0, row["attempt"] - len(history))
    watching = row["recover_state"] == "watching"
    pair = _decode(row["work_pair_state"], dict)
    first = pair.get("first")
    pending = pair.get("pending")
    waiting = [p.get("account") for p in pending if isinstance(p, dict)] if isinstance(pending, list) else []
    for index, item in enumerate(history, 1):
        name = item["account"]
        last = index == len(history) and (not row["account"] or row["account"] == name)
        outcome = item.get("outcome")
        error = item.get("error")
        # 原会话迟到取回、交付校验失败都可能改变最后一次结果。分段/换号保留前次独立结果。
        if last and row["status"] in _TERMINAL:
            if row["status"] != outcome or not error:
                error = row["error"]
            outcome = row["status"]
        if watching and (name in waiting or (last and not waiting and row["status"] != "completed")):
            outcome = None
        if outcome not in _TERMINAL or (last and row["status"] not in _TERMINAL):
            outcome = "pending"
        # 第一段已落盘，取尾帧或给第二段派号失败时，任务的当前账号仍是第一段账号。
        if (last and isinstance(first, dict) and first.get("account") == name
                and (not first.get("conversation_id") or not item.get("conversation_id")
                     or item["conversation_id"] == first["conversation_id"])):
            outcome = "completed"
        when = _time(item.get("started_at"), row["started_at"], row["created_at"])
        recovered = outcome == "completed" and (item.get("recovered") or
                                                 (last and row["recover_state"] == "recovered"))
        reason = request_audit.message(error)[:240] if outcome == "failed" and error else ""
        yield offset + index, name, when, outcome, int(bool(recovered)), reason


def summary(completed=0, failed=0):
    total = completed + failed
    return {"total": total, "completed": completed, "failed": failed,
            "success_rate": round(100 * completed / total, 2) if total else None}


class AccountGenerations:
    """调用方持有 TaskStore 锁。只保存展示所需的字段，不复制提示词、回执、媒体或凭据。"""

    def __init__(self, conn: sqlite3.Connection, identity):
        self.conn = conn
        self.identity = identity

    def initialize(self):
        if self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_generations'").fetchone():
            return
        # 首次启用流式读取原单，在保留期清理前完成。建表与回填一起提交，失败可重试。
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute("""
            CREATE TABLE account_generations (
                task_id TEXT NOT NULL, attempt INTEGER NOT NULL, account_no INTEGER NOT NULL,
                started_at REAL NOT NULL, task_type TEXT, model TEXT, duration INTEGER,
                status TEXT NOT NULL, recovered INTEGER, error TEXT,
                PRIMARY KEY(task_id, attempt)
            )
        """)
        self.conn.execute("CREATE INDEX generation_time ON account_generations"
                          "(account_no, started_at DESC, task_id DESC, attempt DESC)")
        self.conn.execute("""
            CREATE TABLE generation_totals (
                account_no INTEGER PRIMARY KEY, completed INTEGER NOT NULL, failed INTEGER NOT NULL
            )
        """)
        for row in self.conn.execute(f"SELECT {_COLUMNS} FROM tasks"):
            self._record(row)

    def update(self, task_id, fields):
        if not {"account", "status", "recover_state", "attempt_history", "work_pair_state"}.intersection(fields):
            return
        row = self.conn.execute(f"SELECT {_COLUMNS} FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row:
            self._record(row)

    def _record(self, row):
        saved = {r["attempt"]: r for r in self.conn.execute(
            "SELECT attempt, account_no, status, recovered, error FROM account_generations WHERE task_id=?",
            (row["id"],))}
        for number, name, started, status, recovered, reason in _attempts(row):
            old = saved.get(number)
            if old:
                # 改名或原账号删除后仍按派号时的序号更新，取回只修正原记录。
                account_no = old["account_no"]
                if (old["status"], old["recovered"], old["error"]) == (status, recovered, reason):
                    continue
            else:
                identity = self.identity(name)
                if not identity or started < (identity["created_at"] or 0):
                    continue
                account_no = identity["account_no"]
            self.conn.execute("""
                INSERT INTO account_generations
                    (task_id, attempt, account_no, started_at, task_type, model, duration, status, recovered, error)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(task_id,attempt) DO UPDATE SET status=excluded.status,
                    recovered=excluded.recovered, error=excluded.error
            """, (row["id"], number, account_no, started, row["task_type"] or "video",
                  row["model"], row["duration"], status, recovered, reason))
            # 账号页定时刷新，只读每号一行的合计，不重复扫描多年回执。
            previous = old["status"] if old else "pending"
            if status != previous:
                self.conn.execute("""
                    INSERT INTO generation_totals(account_no, completed, failed) VALUES (?,?,?)
                    ON CONFLICT(account_no) DO UPDATE SET completed=completed+excluded.completed,
                        failed=failed+excluded.failed
                """, (account_no, (status == "completed") - (previous == "completed"),
                      (status == "failed") - (previous == "failed")))

    def totals(self):
        return {r["account_no"]: summary(r["completed"], r["failed"])
                for r in self.conn.execute("SELECT * FROM generation_totals")}

    def page(self, account_no, *, status, task_type, limit, offset):
        filters = ["account_no=?", "status IN ('completed','failed')"]
        params = [account_no]
        for field, value in (("status", status), ("task_type", task_type)):
            if value:
                filters.append(field + "=?")
                params.append(value)
        rows = self.conn.execute(
            "SELECT task_id AS id, attempt, started_at, task_type, model, duration, status, recovered, error "
            "FROM account_generations WHERE " + " AND ".join(filters) +
            " ORDER BY started_at DESC, task_id DESC, attempt DESC LIMIT ? OFFSET ?",
            (*params, limit + 1, offset)).fetchall()
        return {"records": [dict(r) for r in rows[:limit]], "has_more": len(rows) > limit}
