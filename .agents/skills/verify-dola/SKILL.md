---
name: verify-dola
description: 验收 Dola Pool 视频受理、Fast 回执、素材绑定、失败分流或内容下载改动，及通过 media-relay 向 ComicStudio 交付的历史回放。仅修改账号面板或图片时无需运行视频链路。
---

完整验收 `--verify` 会只读抽查最新一条已匹配原单的 COS 成片直链。退出码 3 表示远端文件未通过，单独报告隔离回放结果和远端原因。仅允许本地回放时用 `--history`。不充值、不重生成、不修改线上数据。

在 Dola Pool 根目录调用同级 Relay 的统一入口。跨项目改动时本轮验收只需跑一次，记录三个工作树的实际版本。

```bash
DOLA_SOURCE="$PWD" ../media-relay/tools/media-relay/test-loop.sh --verify
```

若仅要求离线历史回放，使用 `--history`。跨项目目录不在默认位置时指定 `COMIC_SOURCE`，从正确的 media-relay 工作树调用脚本。回放的原片来自当前 Dola 根目录的 downloads，任务库和额度库均只读。缺少本地源时不要切到线上或调用付费审核。

将方案回放、原始交付、素材绑定与隔离测试结果分开报告。检查无对应额度流水、已记额度但交付失败、结果待核实三类记录。额度标记不能证明实际扣费。受理不明时只查原任务。详见 Relay 的 tools/media-relay/ACCEPTANCE.md。
