"""隔离的一机双浏览器验收。仅启动测试 WSS，不启动应用，不读取生产配置或数据库。"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import tempfile
import time

from dola_pool.identity.login.interaction import LoginControl
from dola_pool.phone_workers.hub import Hub


async def eventually(predicate, timeout=30):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.12)


async def verify(host, work):
    with tempfile.TemporaryDirectory(dir=work) as directory:
        hub = Hub(directory, pilot=True)
        await hub.start(host, 0)
        try:
            hub.registry.configure("local", limit=0)
            invite = work / "pilot.invite"
            with os.fdopen(os.open(invite, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "w") as stream:
                stream.write(hub.registry.invite(hub.prefix, 2))
            print("READY", flush=True)
            await eventually(lambda: hub.choose(set()), 200)
            device = hub.choose(set())
            first = hub.connections[device]
            print("ONLINE", first.cpu, first.memory, flush=True)
            await hub.configure(device, paused=True)
            assert hub.choose(set()) is None
            await hub.configure(device, paused=False)
            await hub.configure(device, limit=2)

            async def exercise(number, name):
                job = {}
                control = LoginControl(job.update)
                task = asyncio.create_task(hub.run(number, control, {"server": "pilot:" + name}))
                try:
                    await eventually(lambda: control.challenge_id or task.done(), 45)
                    if task.done():
                        await task
                        raise RuntimeError("missing challenge")
                    await asyncio.wait_for(barrier.wait(), 20)
                    control.submit(control.challenge_id, number[-6:])
                    cookies = await asyncio.wait_for(task, 15)
                    assert job["worker_id"] == device and not control.challenge_id
                    assert [x["value"] for x in cookies if x.get("name") == "sessionid"] == ["pilot-" + number[-4:]]
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

            barrier = asyncio.Barrier(2)
            await asyncio.gather(exercise("10000123456", "a"), exercise("10000654321", "b"))
            assert len(hub.test_ports) == 2 and not hub.tasks
            print("TWO_IDENTITIES_TWO_PROXIES_OK", sorted(hub.test_ports), flush=True)
            await first.ws.close()
            await eventually(lambda: device not in hub.connections or hub.connections[device] is not first)
            await eventually(lambda: hub.choose(set()) == device)
            assert len(hub.registry.entries) == 1
            print("RECONNECT_OK", flush=True)
            (work / "ready-to-stop").touch()
            await eventually(lambda: not hub.connections, 60)
            assert not hub.choose(set())
            await hub.configure("local", limit=1)
            async def local():
                return "local"
            result = await hub.run("10000000000", LoginControl(lambda **_: None),
                                   {"server": "pilot:local"}, local=local)
            assert result == "local"
            print("OFFLINE_AND_LOCAL_ROUTING_OK", flush=True)
        finally:
            (work / "pilot.invite").unlink(missing_ok=True)
            await hub.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("host")
    parser.add_argument("work", type=Path)
    args = parser.parse_args()
    asyncio.run(verify(args.host, args.work))
