"""登录诊断仅在本机按 UTC 月份追加，单条记录一次写入。"""
import json
import os

from dola_pool.network import proxy_store


def append_diagnostic(directory_name: str, record: dict):
    directory = proxy_store.DB_PATH.parent / directory_name
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink():
        raise OSError("invalid diagnostic directory")
    path = directory / (record["at"][:7] + ".log")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    data = (json.dumps(record, separators=(",", ":")) + "\n").encode()
    fd = os.open(path, flags, 0o600)
    try:
        if os.write(fd, data) != len(data):
            raise OSError("short write")
    finally:
        os.close(fd)
