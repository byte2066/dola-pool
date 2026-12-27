"""号池内的代理编号。编号只关联代理 ID，不参与账号绑定、调度或出口选择。"""
import re
import sqlite3


_LABEL = re.compile(r"([^·\r\n]+?) ([0-9]{2,9}) · (.+)")


def display_name(name: str, number: int | None) -> str:
    if not number:
        return name
    # 兼容已有的「奔富 03 · 广州」，不把展示用的编号重复拼进自定义名称。
    match = _LABEL.fullmatch(name)
    if match:
        return f"{match[1]} {number:02d} · {match[3]}"
    prefix, sep, title = name.partition(" · ")
    if sep and prefix and title:
        return f"{prefix} {number:02d} · {title}"
    return f"代理 {number:02d} · {name}"


def initialize(conn: sqlite3.Connection) -> None:
    """首次保留在用线路的原号，其余按创建顺序补号。之后由数据库在同一事务中分配。"""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='proxy_numbers'").fetchone():
            return
        conn.execute("""
            CREATE TABLE proxy_numbers (
                proxy_no INTEGER PRIMARY KEY AUTOINCREMENT,
                proxy_id TEXT NOT NULL UNIQUE
            )
        """)
        used = set()
        pending = []
        for key, name, enabled in conn.execute(
                "SELECT id, name, enabled FROM proxies ORDER BY enabled DESC, created_at, rowid"):
            if not enabled and name.startswith("已换出 · "):
                continue
            match = _LABEL.fullmatch(name)
            number = int(match[2]) if match else 0
            if not number or number in used:
                pending.append((key,))
                continue
            conn.execute("INSERT INTO proxy_numbers(proxy_no, proxy_id) VALUES (?, ?)", (number, key))
            used.add(number)
        conn.executemany("INSERT INTO proxy_numbers(proxy_id) VALUES (?)", pending)
        conn.execute("""
            CREATE TRIGGER assign_proxy_number AFTER INSERT ON proxies
            BEGIN
                INSERT INTO proxy_numbers(proxy_id) VALUES (NEW.id);
            END
        """)
        conn.execute("""
            CREATE TRIGGER restore_proxy_number AFTER UPDATE OF enabled ON proxies
            WHEN NEW.enabled=1 AND NOT EXISTS (SELECT 1 FROM proxy_numbers WHERE proxy_id=NEW.id)
            BEGIN
                INSERT INTO proxy_numbers(proxy_id) VALUES (NEW.id);
            END
        """)
        conn.execute("""
            CREATE TRIGGER delete_proxy_number AFTER DELETE ON proxies
            BEGIN
                DELETE FROM proxy_numbers WHERE proxy_id=OLD.id;
            END
        """)
