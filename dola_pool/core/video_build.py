"""视频链路启动快照。只读取固定的源码文件，不导入应用、打开任务库或读取配置值。"""
import hashlib
from pathlib import Path

FILES = (
    "server.py", "dola_pool/core/video_build.py",
    "dola_pool/generation/doubao_gen.py", "dola_pool/generation/doubao_handoff.py",
    "dola_pool/generation/doubao_receipts.py", "dola_pool/generation/doubao_threads.py",
    "dola_pool/generation/request_audit.py", "dola_pool/dialogue/doubao_video.py",
    "dola_pool/dialogue/doubao_plan.py", "dola_pool/network/upload_probe.py",
    "dola_pool/scheduling/browser_pool.py", "dola_pool/scheduling/upload_monitor.py",
    "dola_pool/scheduling/video_quality.py", "dola_pool/scheduling/delivery_metrics.py",
)


def fingerprint(root=Path(__file__).resolve().parents[2]):
    digest = hashlib.sha256()
    for name in FILES:
        digest.update(name.encode("ascii"))
        digest.update(hashlib.sha256((root / name).read_bytes()).digest())
    return digest.hexdigest()


if __name__ == "__main__":
    print(fingerprint())
