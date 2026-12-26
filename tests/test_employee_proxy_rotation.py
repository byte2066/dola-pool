"""员工新增豆包账号时优先选占用最少的代理，同等占用时全员轮换。"""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import threading

import pytest

import config
from dola_pool.network import proxy_store as proxies


@pytest.fixture
def nodes(tmp_path, monkeypatch):
    monkeypatch.setattr(proxies, "DB_PATH", tmp_path / "pool.db")
    monkeypatch.setattr(config, "DOUBAO_PROXY_ACCOUNT_LIMIT", 3)

    def create(count):
        ids = []
        for i in range(count):
            node = proxies.create_proxy(f"节点{i + 1}", "http", "127.0.0.1", 9000 + i,
                                        site_scope="doubao")
            proxies.update_proxy(node["id"], auto_assign=True)
            ids.append(node["id"])
        return ids

    return create


def test_ten_nodes_rotate_across_employees_even_after_cancellation(nodes):
    ids = nodes(10)
    for i in range(22):
        name = f"add-{i}"
        node, token = proxies.reserve_employee_proxy(name, f"employee-{i % 3}")
        assert node == ids[i % 10]
        proxies.release_reservation(name, token)
    assert all(p["remaining_slots"] == 3 for p in proxies.list_proxies())


def test_new_empty_nodes_take_priority_then_ties_rotate_from_last_pick(nodes):
    a, b, c = nodes(3)
    proxies.set_account_proxy("existing-b", b, site="doubao")
    proxies.set_account_proxy("existing-c", c, site="doubao")
    assert proxies.reserve_employee_proxy("first", "alice")[0] == a

    # 轮到 B 时新增空节点，先用空节点。随后 A、B、C、D 各占一个名额。
    d = proxies.create_proxy("新节点", "http", "127.0.0.1", 9500, site_scope="doubao")["id"]
    proxies.update_proxy(d, auto_assign=True)
    assert proxies.reserve_employee_proxy("second", "bob")[0] == d
    assert proxies.reserve_employee_proxy("third", "alice")[0] == a

    # 释放 C 后，它先于 B。再次同等占用时从 C 后面继续。
    proxies.set_account_proxy("existing-c", None)
    assert proxies.reserve_employee_proxy("fourth", "bob")[0] == c
    assert proxies.reserve_employee_proxy("fifth", "alice")[0] == d


def test_rotation_skips_ineligible_nodes_and_survives_cursor_node_deletion(nodes):
    a, b, c, d, e = nodes(5)
    proxies.set_account_proxy("old", b, site="doubao")
    for i in range(3):
        proxies.set_account_proxy(f"full-{i}", c, site="doubao")
    proxies.update_proxy(d, enabled=False)
    proxies.update_proxy(e, auto_assign=False)
    assert proxies.reserve_employee_proxy("one", "alice")[0] == a
    # 两条记录当前占用相同，不能再选排在前面的 A。
    assert proxies.reserve_employee_proxy("two", "bob")[0] == b
    node, token = proxies.reserve_employee_proxy("three", "bob")
    assert node == a
    proxies.release_reservation("three", token)
    proxies.update_proxy(d, enabled=True)
    node, token = proxies.reserve_employee_proxy("four", "alice")
    assert node == d
    proxies.release_reservation("four", token)
    proxies.delete_proxy(d)
    proxies.set_account_proxy("existing-e", e, site="doubao")
    proxies.update_proxy(e, auto_assign=True)
    assert proxies.reserve_employee_proxy("five", "bob")[0] == e
    assert proxies.reserve_employee_proxy("six", "alice")[0] == a


def test_rotation_survives_restart_and_ignores_unsuccessful_requests(nodes, tmp_path):
    a, b, c = nodes(3)
    proxies.set_account_proxy("manual", a, site="doubao")
    # 首次优先空节点，重启回收未完成预留后从下一条继续。
    assert proxies.reserve_employee_proxy("one", "alice")[0] == b
    proxies._ready_paths.discard(str(proxies.DB_PATH))
    proxies.recover_reservations(tmp_path)
    assert proxies.get_account_proxy("one") is None
    with pytest.raises(ValueError, match="账号名不可用"):
        proxies.reserve_employee_proxy("manual", "bob")
    assert proxies.reserve_employee_proxy("two", "bob")[0] == c
    assert proxies.reserve_employee_proxy("three", "alice")[0] == b


def test_failed_cursor_update_rolls_back_reservation(nodes):
    a, b = nodes(2)
    assert proxies.reserve_employee_proxy("first", "alice")[0] == a
    with sqlite3.connect(proxies.DB_PATH) as db:
        db.execute("""CREATE TRIGGER fail_rotation BEFORE UPDATE ON employee_proxy_cursor
                      BEGIN SELECT RAISE(ABORT, 'cursor failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="cursor failure"):
        proxies.reserve_employee_proxy("second", "bob")
    assert proxies.get_account_proxy("second") is None
    with sqlite3.connect(proxies.DB_PATH) as db:
        db.execute("DROP TRIGGER fail_rotation")
    assert proxies.reserve_employee_proxy("second", "bob")[0] == b


def test_concurrent_reservations_balance_then_rotate_in_commit_order(nodes):
    ids = nodes(4)
    proxies.set_account_proxy("existing", ids[1], site="doubao")
    barrier = threading.Barrier(11)

    def reserve(i):
        barrier.wait(timeout=5)
        proxies.reserve_employee_proxy(f"add-{i}", f"employee-{i % 3}")

    with ThreadPoolExecutor(11) as executor:
        list(executor.map(reserve, range(11)))
    with sqlite3.connect(proxies.DB_PATH) as db:
        assigned = db.execute("SELECT proxy_id FROM account_proxy WHERE reservation IS NOT NULL "
                              "ORDER BY rowid").fetchall()
    assert [row[0] for row in assigned] == [ids[0], ids[2], ids[3]] + ids * 2
    with pytest.raises(ValueError, match="暂无可用"):
        proxies.reserve_employee_proxy("overflow", "alice")
