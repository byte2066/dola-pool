"""Dola Worker, Windows 入口。交互方式无需命令行或管理员权限。"""
import asyncio
import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback

if getattr(sys, "frozen", False):
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(Path(sys._MEIPASS) / "browsers")
    os.environ.pop("PLAYWRIGHT_NODEJS_PATH", None)
    os.environ["DOLA_DOUBAO_QR_HEADLESS"] = "1"

from dola_pool.phone_workers.agent import Agent, parse_invite
from dola_pool.phone_workers.relay import relay_url


def relay_setting():
    file = Path(sys.executable if getattr(sys, "frozen", False) else __file__).with_suffix(".relay")
    return relay_url(file.read_text("utf-8-sig").strip()) if file.exists() else None


def protect(config):
    import win32crypt
    return win32crypt.CryptProtectData(json.dumps(config).encode(), "DolaWorker", None, None, None, 1)


def unprotect(data):
    import win32crypt
    return json.loads(win32crypt.CryptUnprotectData(data, None, None, None, 1)[1])


def desktop():
    import tkinter as tk
    from tkinter import messagebox, simpledialog, ttk
    import winreg
    import pystray
    from PIL import Image, ImageDraw
    import socket
    import win32api
    import win32event

    root = tk.Tk()
    root.withdraw()
    root.title("Dola 上号助手")
    mutex = win32event.CreateMutex(None, False, "Local\\DolaLoginWorker")
    if win32api.GetLastError() == 183:
        messagebox.showinfo("Dola", "程序已运行，请从系统托盘打开。")
        return
    folder = Path(os.environ["LOCALAPPDATA"]) / "DolaWorker"
    folder.mkdir(exist_ok=True)
    path = folder / "device.dat"

    def save(cfg):
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(protect(cfg))
        os.replace(tmp, path)

    cfg = None
    if path.exists():
        try:
            cfg = unprotect(path.read_bytes())
        except Exception:
            messagebox.showwarning("Dola", "本机配对信息不可用，请重新配对。")
    while not cfg:
        text = simpledialog.askstring("首次连接", "请粘贴 Mac 主管理员生成的一次性配对串", show="•")
        if not text:
            return
        try:
            cfg = parse_invite(text)
        except ValueError:
            messagebox.showerror("Dola", "配对格式有误。")

    loop = asyncio.new_event_loop()
    try:
        agent = Agent(cfg, paired=save, relay=relay_setting())
    except (ValueError, OSError):
        messagebox.showerror("Dola", "请检查程序旁的 .relay 文件和 WSS 地址。")
        return
    exiting = False

    def work():
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(agent.run())
        finally:
            loop.close()

    def pause():
        agent.paused = not agent.paused

    def quit_app(reset=False):
        nonlocal exiting
        if exiting:
            return
        if reset and not messagebox.askokcancel("解除配对", "清除本机信息后退出，下一次启动需要重新配对。"):
            return
        exiting = True
        agent.paused = True
        root.deiconify()

        def drain():
            if worker.is_alive() and (agent.jobs or agent.pending):
                root.after(450, drain)
                return
            if not loop.is_closed() and worker.is_alive():
                try:
                    loop.call_soon_threadsafe(agent.stop.set)
                except RuntimeError:
                    pass  # 后台线程恰好已退出
                root.after(200, drain)
                return
            if reset:
                path.unlink(missing_ok=True)
            tray.stop()
            root.destroy()
        drain()

    run_key = r"Software\Microsoft\Windows\CurrentVersion\Run"
    startup = tk.BooleanVar()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run_key) as key:
            startup.set(bool(winreg.QueryValueEx(key, "DolaWorker")[0]))
    except OSError:
        pass

    def set_startup():
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, run_key) as key:
                if startup.get():
                    winreg.SetValueEx(key, "DolaWorker", 0, winreg.REG_SZ, f'"{sys.executable}"')
                else:
                    winreg.DeleteValue(key, "DolaWorker")
        except OSError:
            startup.set(not startup.get())
            messagebox.showerror("Dola", "无法更新本用户的启动项。")

    root.resizable(False, False)
    box = ttk.Frame(root, padding=22)
    box.pack()
    ttk.Label(box, text="Dola   /   上号助手", font=("Microsoft YaHei UI", 16, "bold")).pack(anchor="w")
    target = "中转优先，内网备用" if agent.relay else cfg["host"]
    ttk.Label(box, text=f"{socket.gethostname()}   ·   {target}").pack(anchor="w", pady=6)
    status = ttk.Label(box, width=48, font=("Microsoft YaHei UI", 10), justify="left")
    status.pack(anchor="w", pady=12)
    ttk.Checkbutton(box, text="登录 Windows 后自动运行", variable=startup, command=set_startup).pack(anchor="w")
    row = ttk.Frame(box)
    row.pack(pady=(16, 0))
    toggle = ttk.Button(row, command=pause)
    toggle.pack(side="left")
    ttk.Button(row, text="最小化到托盘", command=root.withdraw).pack(side="left", padx=5)
    ttk.Button(row, text="解除配对", command=lambda: quit_app(True)).pack(side="left")
    ttk.Button(row, text="安全退出", command=quit_app).pack(side="left", padx=5)
    icon = Image.new("RGB", (64, 64), "#354ad5")
    ImageDraw.Draw(icon).ellipse((17, 17, 47, 47), fill="white")
    tray = pystray.Icon("DolaWorker", icon, "Dola 上号助手", pystray.Menu(
        pystray.MenuItem("打开", lambda: root.after(0, root.deiconify), default=True),
        pystray.MenuItem("安全退出", lambda: root.after(0, quit_app))))
    root.protocol("WM_DELETE_WINDOW", root.withdraw)

    def refresh():
        note = "正在等待当前任务结束…" if exiting else agent.state
        status.configure(text=f"{note}   {'已暂停接单' if agent.paused else ''}\n\n"
                         f"运行 {len(agent.jobs)} / {agent.limit}     本次回传 {agent.success}\n"
                         f"CPU  {agent.cpu}%          内存  {agent.memory}%")
        toggle.configure(text="继续接单" if agent.paused else "暂停接单", state="disabled" if exiting else "normal")
        root.after(500, refresh)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    root.deiconify()
    refresh()
    tray.run_detached()
    root.mainloop()


async def pilot():
    # 只接受隔离测试主机。测试材料在运行时生成，浏览器不能请求真实页面。
    cfg = parse_invite(Path("pilot.invite").read_text(encoding="utf-8-sig"))
    cfg = unprotect(protect(cfg))
    agent = Agent(cfg, pilot=True, relay=relay_setting())

    async def monitor():
        started = time.monotonic()
        try:
            while time.monotonic() - started < 150 and not Path("pilot.stop").exists():
                Path("pilot.status").write_text(json.dumps(dict(state=agent.state, active=len(agent.jobs),
                    cpu=agent.cpu, memory=agent.memory, success=agent.success)), encoding="utf8")
                await asyncio.sleep(1)
        finally:
            agent.stop.set()
    from unittest.mock import patch
    from dola_pool.phone_workers.pilot import simulated_window
    with patch("dola_pool.identity.doubao_login.login_window", simulated_window):
        await asyncio.gather(agent.run(), monitor())


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        from dola_pool.phone_workers.pilot import offline
        try:
            import tkinter
            root = tkinter.Tk()
            root.withdraw()
            root.update_idletasks()
            root.destroy()
            import pystray
            import win32event
            import win32api
            from PIL import Image
            if unprotect(protect({"test": 1})) != {"test": 1}:
                raise RuntimeError("Device storage unavailable")
            result = asyncio.run(offline())
            result["dpapi"] = True
            result["tk"] = True
            result["tray"] = pystray.Icon.__module__
        except Exception:
            result = {"ok": False, "exception": traceback.format_exc()[-2500:]}
        Path("worker-check.json").write_text(json.dumps(result), encoding="utf8")
        sys.exit(0 if result["ok"] else 1)
    elif sys.argv[1:] == ["--pilot"]:
        asyncio.run(pilot())
    else:
        desktop()
