"""Offline capacity check. Run as a standalone process with Python 3.12.

No real profiles, .env, background services, browser, network or video downloads.
ASGI -> SQLite -> BrowserPool -> simulated synchronous upstream -> real callbacks.
"""
import argparse
import asyncio
import base64
import contextlib
import io
import json
import math
import os
from pathlib import Path
import resource
import shutil
import statistics
import sys
import tempfile
import threading
import time

import httpx

ROOT = Path(__file__).resolve().parents[1]
MODEL = "doubao-seedance-2.0-fast"
CLOCK = time.perf_counter


def offline(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "subprocess.Popen", "os.system"}:
        raise RuntimeError(f"offline benchmark forbids {event}")


def summary(samples):
    data = sorted(t * 1000 for t in samples)
    return {k: round(v, 3) for k, v in (
        ("median_ms", statistics.median(data)), ("p95_ms", data[math.ceil(.95 * len(data)) - 1]),
        ("max_ms", data[-1]))}


def seed(server, count, history):
    from dola_pool.scheduling.quota import usage_day
    pool, store = server.pool, server.store
    pool.accounts_dir.mkdir(exist_ok=True)
    now = time.time()
    names = [f"sim{i:05d}" for i in range(count)]
    for name in names:
        folder = pool.accounts_dir / name
        folder.mkdir()
        (folder / "cookie_state.json").write_text(json.dumps({
            "cookies_list": [{"domain": ".doubao.com", "name": "sessionid", "value": "fake-" + name}]}))
    pool._conn.execute("BEGIN")
    pool._conn.executemany(
        "INSERT INTO accounts_meta(name,login_ok,created_at,activated_at,source) VALUES (?,1,?,?,'cookie')",
        [(n, now - 86400, now - 86400) for n in names])
    pool._conn.executemany("INSERT INTO usage(account,day,used) VALUES (?,?,2)",
                           [(name, usage_day()) for name in names])
    pool._conn.executemany(
        "INSERT INTO quota_claims(task_id,account,cost,claimed_at) VALUES (?,?,1,?)",
        [(f"past-{i}-{name}", name, now - 60) for name in names for i in range(2)])
    pool._conn.execute("COMMIT")
    key = store.create_key("offline", daily_limit=21000)["key"]
    # Seed at 20k/day. Reserve room for a burst even near midnight.
    with store._conn:
        store._conn.execute("""
            WITH RECURSIVE seq(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM seq WHERE i<?)
            INSERT INTO tasks(id,model,task_type,api_key_hash,status,execution_mode,duration,
                              created_at,started_at,finished_at,reference_count,attempt_history)
            SELECT 'old-'||i,?,'video',?,CASE WHEN i%10=0 THEN 'failed' ELSE 'completed' END,
                   'chat',10,?-i*4.32-350,?-i*4.32-350,?-i*4.32,2,'[]' FROM seq
            """, (history, MODEL, store.hash_api_key(key), now, now, now))
    return key


class Upstream:
    """Keep worker threads occupied until all N reach the barrier and clients finish polling."""
    def __init__(self, target):
        self.target = target
        self.ready = threading.Event()
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.entered = set()
        self.polls = 0
        self.duplicates = 0

    def generate(self, *, account, prompt, on_conversation_id, on_poll, duration,
                 delivery_policy, reference_image_paths, **kwargs):
        assert delivery_policy == "link_only" and len(reference_image_paths) == 2
        on_conversation_id(account, "sim-" + prompt, time.time() + 600)
        on_poll(time.time(), progress="offline")
        with self.lock:
            if account in self.entered:
                self.duplicates += 1
            self.entered.add(account)
            number = len(self.entered)
        if not self.ready.wait(120):
            raise TimeoutError("barrier timeout")
        # Simulate one progress write per 10 seconds, staggered across workers.
        delay = number * 10 / self.target
        while not self.release.wait(delay):
            on_poll(time.time())
            with self.lock:
                self.polls += 1
            delay = 10
        return dict(account=account, delivery="link", delivery_policy="link_only", delivery_status="delivered",
                    video_url=f"https://offline.invalid/{prompt.splitlines()[-1]}.mp4", link_expires_at=time.time() + 3600,
                    source_origin="doubao_official_download", watermark_status="unwatermarked",
                    video_duration=duration, video_width=1280, video_height=720, video_size=2000000)


def ref(color):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (96, 96), color).save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


async def exercise(server, key, n, hold):
    from dola_pool.generation import doubao_gen
    upstream = Upstream(n)
    doubao_gen.generate_doubao_video = upstream.generate
    pool, store = server.pool, server.store
    pool._probe_network = lambda *args: dict(ok=True, portrait_auth=True, probed=False, status="ok", elapsed=0)
    pool.set_max_concurrency(n)
    workers = server.open_thread_pool()
    refs = [ref("red"), ref("blue")]
    headers = {"Authorization": "Bearer " + key}
    times = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                 base_url="http://offline.invalid", headers=headers) as client:
        async def submit(i):
            start = CLOCK()
            response = await client.post("/v1/videos/generations", json=dict(
                model=MODEL, prompt=f"simulation-{n}-{i}", duration=10, ratio="16:9",
                reference_images=refs, execution_mode="chat", delivery_policy="link_only"),
                headers={"Idempotency-Key": f"sim-{n}-{i}"})
            response.raise_for_status()
            times.append(CLOCK() - start)
            return response.json()["id"]

        start = CLOCK()
        try:
            ids = await asyncio.gather(*(submit(i) for i in range(n)))
            accepted = CLOCK() - start
            while len(upstream.entered) < n:
                await asyncio.sleep(.01)
                if CLOCK() - start > 80 or store.pending_task_count() < n:
                    failures = store._conn.execute("SELECT error FROM tasks WHERE id LIKE 'video_%' AND status='failed' LIMIT 2")
                    raise AssertionError((n, len(upstream.entered), [r[0] for r in failures]))
            ramp = CLOCK() - start
            assert len(set(ids)) == n and pool.semaphore.active == n and not upstream.duplicates
            assert len(store.busy_account_ids()) == n
            await asyncio.wait_for(asyncio.to_thread(lambda: None), timeout=2)
            probe_start = CLOCK()
            health = (await client.get("/health")).json()
            health_ms = round((CLOCK() - probe_start) * 1000, 2)
            assert health["queue"]["running"] == n and health["queue"]["queued"] == 0
            assert health["pool"]["account_count"] >= n and "accounts" not in health["pool"]
            samples = []
            tick = CLOCK()
            upstream.ready.set()
            # Fixed rate, include scheduler lateness to avoid hiding slow queries.
            for i in range(math.ceil(hold * n / 5)):
                due = tick + 5 * i / n
                await asyncio.sleep(max(0, due - CLOCK()))
                response = await client.get("/v1/videos/" + ids[i % n])
                response.raise_for_status()
                row = response.json()
                assert row["status"] == "processing" and row["progress"]["running"] == n
                samples.append(CLOCK() - due)
            await asyncio.sleep(max(0, tick + hold - CLOCK()))
            rate = len(samples) / (CLOCK() - tick)
        finally:
            upstream.release.set()
            upstream.ready.set()
        release_at = CLOCK()
        while store.pending_task_count() or pool.semaphore.active:
            if CLOCK() - release_at > 60:
                raise TimeoutError("completion")
            await asyncio.sleep(.01)
        drain = CLOCK() - release_at
        for i, task_id in enumerate(ids):
            result = (await client.get("/v1/videos/" + task_id)).json()
            assert result["status"] == "completed" and result["video_url"].endswith(f"/v/{task_id}.mp4"), result
            # Playback is unauthenticated. Check the redirect without following it.
            request = client.build_request("GET", f"/v/{task_id}.mp4")
            del request.headers["Authorization"]
            redirect = await client.send(request, follow_redirects=False)
            assert redirect.status_code == 302 and redirect.headers["location"] == f"https://offline.invalid/simulation-{n}-{i}.mp4"
        assert not any(Path("downloads").iterdir())
        assert pool._conn.execute("SELECT COUNT(*) FROM quota_claims WHERE task_id LIKE 'video_%'").fetchone()[0] == n
        assert pool._conn.execute("SELECT SUM(used-2) FROM usage").fetchone()[0] == n
        assert pool._conn.execute("SELECT MAX(used) FROM usage").fetchone()[0] == 3
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024**2 if sys.platform == "darwin" else 1024)
        return dict(target=n, workers=workers, active=len(upstream.entered), completed=len(ids),
                    health_ms=health_ms, progress_writes=upstream.polls, process_peak_mib=round(rss, 1),
                    duplicate_accounts=upstream.duplicates, redirects=len(ids), submit=summary(times), accepted_s=round(accepted, 3),
                    ramp_s=round(ramp, 3), hold_s=hold, polls=len(samples), poll_rps=round(rate, 2),
                    poll=summary(samples), drain_s=round(drain, 3))


def exercise_day(server):
    """Accelerated store path only. Test idempotency and the exact daily cutoff."""
    store = server.store
    opts = dict(api_key_hash=store.hash_api_key("day"), daily_limit=20000, max_pending=1000)
    started = CLOCK()
    samples = []
    for i in range(20000):
        task_id = f"day-{i}"
        t = CLOCK()
        store.create(task_id, MODEL, "simulation", "16:9", 10, video_request=(task_id, "sim"), **opts)
        store.update(task_id, status="processing", started_at=time.time())
        assert store.get_for_client(task_id, opts["api_key_hash"])["status"] == "processing"
        store.update(task_id, status="completed", finished_at=time.time())
        samples.append(CLOCK() - t)
    assert store.create("replay", MODEL, "simulation", "16:9", 10, video_request=("day-0", "sim"), **opts) == "day-0"
    try:
        store.create("over", MODEL, "simulation", "16:9", 10, video_request=("over", "sim"), **opts)
    except server.TaskQuotaExceeded:
        assert not store.video_request(opts["api_key_hash"], "over") and not store.get("over")
    else:
        raise AssertionError("daily limit was not enforced")
    return dict(store_tasks=len(samples), seconds=round(CLOCK() - started, 3),
                task=summary(samples), rejected_20001=True, replay_ok=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--levels", type=int, nargs="+", default=[100, 200, 300, 400, 500])
    p.add_argument("--accounts", type=int, default=7000)
    p.add_argument("--history", type=int, default=280000)
    p.add_argument("--hold", type=int, default=15)
    p.add_argument("--daily", action="store_true", help="also exercise 20k store lifecycles")
    args = p.parse_args()
    if not (0 < min(args.levels) <= max(args.levels) <= args.accounts and args.history > 0 and args.hold > 0):
        p.error("invalid levels, history or hold")
    if "server" in sys.modules or "config" in sys.modules or not __debug__:
        p.error("run in a fresh interpreter with assertions enabled")
    sys.addaudithook(offline)
    for name in list(os.environ):
        if name.startswith(("DOLA_", "DOUBAO_")):
            del os.environ[name]
    os.environ.update(DOLA_MAX_PENDING_TASKS="1000", DOLA_PROXY="", DOLA_THREAD_POOL_MAX="0")
    with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
        shutil.copyfile(ROOT / "config.py", "config.py")
        sys.path[:0] = [tmp, str(ROOT)]
        import config
        assert Path(config.__file__).resolve().parent == Path(tmp).resolve()
        assert config.DB_PATH == "tasks.db" and config.POOL_DB_PATH == "pool_usage.db"
        import server
        key = seed(server, args.accounts, args.history)
        timings = []
        for _ in range(12):
            start = CLOCK()
            server.store.queue_progress(created_at=time.time(), duration=10)
            timings.append(CLOCK() - start)
        print(json.dumps(dict(accounts=args.accounts, history=args.history,
                              cold_ms=round(timings[0]*1000, 3), warm=summary(timings[1:]))), flush=True)
        for level in args.levels:
            with open(os.devnull, "w") as quiet, contextlib.redirect_stdout(quiet):
                result = asyncio.run(exercise(server, key, level, args.hold))
            print(json.dumps(result), flush=True)
            # Separate tiers keep their own history and counters.
            server.pool._conn.execute("DELETE FROM quota_claims WHERE task_id LIKE 'video_%'")
            server.pool._conn.execute("UPDATE usage SET used=2 WHERE used<>2")
            with server.store._conn:
                server.store._conn.execute("DELETE FROM tasks WHERE id GLOB 'video_*'")
        if args.daily:
            print(json.dumps(exercise_day(server)), flush=True)
        server.store._conn.close()
        server.pool._conn.close()


if __name__ == "__main__":
    main()
