"""在 Windows 的独立 Python 环境中打包，浏览器版本随已安装的 Patchright。"""
import json
import os
from pathlib import Path
import subprocess
import sys

import patchright


def build():
    if sys.platform != "win32":
        raise SystemExit("Use a Windows x64 build host")
    root = Path(__file__).resolve().parents[2]
    os.chdir(root)
    browser_dir = Path(os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(root / ".browsers")))
    driver = Path(patchright.__file__).parent / "driver"
    browsers = json.loads((driver / "package/browsers.json").read_text("utf8"))["browsers"]
    revision = next(b["revision"] for b in browsers if b["name"] == "chromium-headless-shell")
    shell = "chromium_headless_shell-" + revision
    if not (browser_dir / shell / "INSTALLATION_COMPLETE").is_file():
        subprocess.run([sys.executable, "-m", "patchright", "install", "--only-shell", "chromium"], check=True)
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile", "--windowed", "--noupx",
        "--hidden-import", "pystray._win32", "--name", "DolaWorker", "--paths", str(root), "--specpath", "build", "--workpath", "build",
        "--distpath", "dist", "--exclude-module", "dola_pool.automation.browser",
        "--exclude-module", "dola_pool.network.proxy_store", "--add-data", f"{driver};patchright/driver",
        "--add-data", f"{browser_dir / shell};browsers/{shell}", str(Path(__file__).with_name("app.py").resolve())
    ], check=True)


if __name__ == "__main__":
    build()
