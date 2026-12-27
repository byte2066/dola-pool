"""代理编号的迁移、并发写入、管理接口与面板回归。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import sqlite3
import subprocess

import httpx
import pytest

from dola_pool.network import proxy_numbers, proxy_store as store


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "numbering.db"
    monkeypatch.setattr(store, "DB_PATH", path)
    return path


def add(name):
    return store.create_proxy(name, "http", "example.invalid", 9000, site_scope="doubao")


def test_migrate_names_and_archives_in_one_transaction(db):
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE proxies (id TEXT PRIMARY KEY,name TEXT,enabled INTEGER,created_at REAL)")
        conn.executemany("INSERT INTO proxies VALUES (?,?,?,?)", [
            ("a", "已换出 · 奔富原03 · 广州", 0, 1), ("b", "奔富 20 · 广州", 1, 2),
            ("c", "豆包 03 · 杭州", 1, 4), ("d", "另一个 03 · 杭州", 0, 3),
            ("e", "不含序号", 1, 5),
        ])
        conn.commit()
        proxy_numbers.initialize(conn)
        proxy_numbers.initialize(conn)
        assert dict(conn.execute("SELECT proxy_id,proxy_no FROM proxy_numbers")) == {
            "b": 20, "c": 3, "e": 21, "d": 22}
        conn.execute("UPDATE proxies SET enabled=1")
        assert dict(conn.execute("SELECT proxy_id,proxy_no FROM proxy_numbers")) == {
            "a": 23, "b": 20, "c": 3, "e": 21, "d": 22}
        conn.execute("INSERT INTO proxies VALUES ('x','样例',1,6)")
        conn.rollback()
        assert not conn.execute("SELECT 1 FROM proxy_numbers WHERE proxy_id='x'").fetchone()


def test_number_is_not_derived_from_the_latest_name_or_recycled(db):
    row = add("奔富 99 · 广州")
    assert (row["proxy_no"], row["display_name"]) == (1, "奔富 01 · 广州")
    store.set_account_proxy("account", row["id"], site="doubao")
    assert store.get_account_proxy("account")["proxy_no"] == 1
    renamed = store.update_proxy(row["id"], name="新名称", enabled=False)
    assert renamed["proxy_no"] == 1 and renamed["display_name"] == "代理 01 · 新名称"
    assert store.update_proxy(row["id"], enabled=True)["proxy_no"] == 1
    with pytest.raises(ValueError, match="已存在"):
        add("新名称")
    other = add("另一条")
    assert other["proxy_no"] == 2
    store.delete_proxy(other["id"])
    store._ready_paths.discard(str(db))
    assert add("另一条")["proxy_no"] == 3
    assert store.get_proxy(row["id"])["name"] == "新名称"
    assert store.get_account_proxy("account")["id"] == row["id"]


def test_parallel_writers_share_numbers_across_platforms_and_modes(db):
    assert store.create_proxy("节点池", "http", "", 0, mode="extract",
                              nodes_text="192.0.2.1:1234\n192.0.2.2:1234")["proxy_no"] == 1
    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(add, [f"线路 {n}" for n in range(100)]))
    assert sorted(row["proxy_no"] for row in rows) == list(range(2, 102))
    assert {p["display_name"].split(" · ")[0] for p in store.list_proxies()} == {
        f"代理 {i:02}" for i in range(1, 102)}


def test_admin_proxy_number_is_read_only(db, monkeypatch):
    import server
    monkeypatch.setattr(server, "_admin_auth", lambda _: None)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as c:
            path = "/api/admin/proxies"
            r = await c.post(path, json={"name": "奔富 · 杭州", "host": "test.invalid", "port": 1234,
                                         "password": "synthetic-secret", "proxy_no": 42})
            created = r.json()["created"]
            assert created["proxy_no"] == 1 and created["display_name"] == "奔富 01 · 杭州"
            url = path + "/" + created["id"]
            updated = (await c.patch(url, json={"name": "换名", "proxy_no": 88})).json()["updated"]
            listed, = (await c.get(path)).json()["proxies"]
            for item in [updated, listed]:
                assert item["proxy_no"] == 1 and item["display_name"] == "代理 01 · 换名"
                assert "synthetic-secret" not in str(item)
    asyncio.run(check())


def test_proxy_numbers_in_panel():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required")
    subprocess.run([node, "-e", r"""
const fs=require("fs"), vm=require("vm"), assert=require("node:assert/strict");
const html=fs.readFileSync("web/index.html","utf8");
const src=html.match(/<script>\s*([\s\S]*?)<\/script>/)[1].split("/* 启动：")[0];
const nodes={}, ctx=vm.createContext({document:{querySelector:s=>nodes[s]??={value:""}},setInterval(){}});
vm.runInContext(src,ctx);
const run=s=>vm.runInContext(s,ctx);
run(`
  proxyCache=[100,3,20,1].map(n=>({proxy_no:n,name:'raw'+n,display_name:'线路 '+n,
    enabled:n!==1,id:'id'+n,site_scope:'doubao'}));
  pageRows=(kind,rows)=>rows;selPrune=selUpdate=()=>{};selAllBox=selBox=()=>'';
  renderProxies();
`);
assert.deepEqual(Array.from(run("shownProxyIds")),["id3","id20","id100","id1"]);
assert.match(nodes['#proxiesTable'].innerHTML,/线路 3/);
assert.deepEqual(Array.from(run("proxyChoicesFor('doubao').map(p=>p.id)")),["","id3","id20","id100"]);
run("SEARCH.proxies='#03';renderProxies()");
assert.deepEqual(Array.from(run("shownProxyIds")),["id3"]);
run("SEARCH.proxies='#20';q('#proxyScope').value='dola';renderProxies()");
assert.equal(run("shownProxyIds.length"),0);
"""], check=True, cwd=Path(__file__).resolve().parents[1], timeout=15)
