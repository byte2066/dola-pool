"""同一号池共用递增序号。员工新增记录按序号关联，独立于账号和员工的生命周期。"""
import sqlite3
from pathlib import Path


def initialize(conn: sqlite3.Connection, accounts_dir: Path) -> None:
    # 在号池连接交给工作线程前完成。与其他服务进程串行，避免重复补号。
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS account_numbers (
                account_no INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS employee_account_additions (
                account_no INTEGER PRIMARY KEY,
                employee_id TEXT NOT NULL,
                employee_name TEXT,
                original_name TEXT NOT NULL,
                created_at REAL,
                backfilled INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS employee_addition_time "
                     "ON employee_account_additions(created_at, account_no)")
        # 这里的连接也用于多线程自动提交。触发器让改名、删除与序号映射始终同事务。
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS rename_account_number AFTER UPDATE OF name ON accounts_meta
            BEGIN
                UPDATE account_numbers SET name=NEW.name WHERE name=OLD.name;
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS delete_account_number AFTER DELETE ON accounts_meta
            BEGIN
                DELETE FROM account_numbers WHERE name=OLD.name;
            END
        """)
        rows = conn.execute("""
            SELECT m.name, m.created_at, m.employee_id FROM accounts_meta m
            LEFT JOIN account_numbers n ON n.name=m.name WHERE n.account_no IS NULL
            ORDER BY m.created_at, m.rowid
        """).fetchall()
        for row in rows:
            if row["name"].startswith(".") or not (accounts_dir / row["name"]).is_dir():
                continue
            if row["employee_id"]:
                record_employee_addition(conn, row["name"], row["employee_id"], row["created_at"],
                                         backfilled=True)
            else:
                assign_number(conn, row["name"])


def assign_number(conn: sqlite3.Connection, name: str) -> None:
    # 在单条 SQL 内判重。INSERT OR IGNORE 也会推进 AUTOINCREMENT 计数器。
    conn.execute("""
        INSERT INTO account_numbers(name)
        SELECT name FROM accounts_meta WHERE name=?
        AND NOT EXISTS (SELECT 1 FROM account_numbers WHERE name=?)
    """, (name, name))


def record_employee_addition(conn: sqlite3.Connection, name: str, employee_id: str, created_at: float | None,
                             *, backfilled: bool = False) -> None:
    """在员工入池的写事务内调用。崩溃恢复时目录扫描可能已经分好了序号。"""
    assign_number(conn, name)
    user = None
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='employee_access'").fetchone():
        user = conn.execute("SELECT username FROM employee_access WHERE employee_id=?", (employee_id,)).fetchone()
    added = conn.execute("""
        INSERT INTO employee_account_additions
            (account_no, employee_id, employee_name, original_name, created_at, backfilled)
        SELECT account_no, ?, ?, name, ?, ? FROM account_numbers WHERE name=?
    """, (employee_id, user[0] if user else None, created_at, backfilled, name))
    if added.rowcount != 1:
        raise ValueError("未找到入池账号的序号")


def list_employee_additions(conn: sqlite3.Connection, *, search: str, limit: int, offset: int) -> list[dict]:
    rows = conn.execute("""
        SELECT a.account_no, a.employee_name, a.original_name, a.created_at, a.backfilled,
               n.name AS current_name, e.username AS current_employee
        FROM employee_account_additions a
        LEFT JOIN account_numbers n ON n.account_no=a.account_no
        LEFT JOIN employee_access e ON e.employee_id=a.employee_id
        WHERE :term='' OR '#' || a.account_no=:term
           OR instr(lower(a.employee_name), lower(:term)) OR instr(lower(e.username), lower(:term))
           OR instr(lower(a.original_name), lower(:term)) OR instr(lower(n.name), lower(:term))
        ORDER BY a.created_at DESC, a.account_no DESC LIMIT :limit OFFSET :offset
    """, {"term": search.strip(), "limit": limit, "offset": offset}).fetchall()
    return [dict(row) for row in rows]
