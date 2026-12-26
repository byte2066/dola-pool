# 公网部署

目标为同一 HTTPS 域名上的客户 API、成片和管理后台。优先使用仍有安全维护的系统，推荐 Ubuntu 22.04+ 或 Debian 12+。下方旧版宝塔章节只供已有环境参考。

## 升级前

- 在旧版的私有访问环境中，为主管理员、子管理员、员工设置各自独立的 15 至 256 位密码，去掉首尾空格后至少 15 位。禁止与环境变量 API Key 共用。旧版短密码在升级后不能登录。升级会让旧会话失效，已有密码不会自动更改。
- 备份配置、账号目录、密钥、SQLite 数据和媒体，限制备份访问权限。只将已核对的代码带到目标机器。先确认原有服务用户和数据权限，特别是已有 Xvfb、更新器和自定义安装目录。已有非 root 服务账号可通过 `DOLA_USER` 继续使用。
- 在服务器防火墙和云安全组仅对外开放本服务的 80、443 端口。独立使用一个域名。不要把项目目录配置为网站静态根目录。管理后台涉及账号和密钥，建议在入口为管理页面、`/api/admin/`、`/thumbs/` 和 `/preview/` 增加支持 MFA 的身份网关，保留程序化客户 API 的 Bearer 鉴权。
- 如原来在运行特权更新器，须另行确认是否保留。新安装默认不启动，已有服务不会自动卸载。不要通过远程旧版镜像或面板更新覆盖本地修改。

## 部署与访问

从已核对的源码目录安装，域名需提前解析至目标机器。新安装自动生成独立的管理员密码和 API Key，写入权限为 600 的 `/opt/dola-pool/dola.env`。已有配置需先将 `DOLA_PUBLIC_BASE` 改为同一域名的 HTTPS 来源，不带末尾斜杠。安装脚本只监听回环，未指定域名时不配置公网入口。

```bash
sudo DOLA_DOMAIN=video.example.com bash deploy/install.sh
```

Docker 部署在源码目录执行 `docker compose up -d --build`，确认 `docker compose config --images` 显示 `dola-pool-local:source`。使用 28 或更新版本的 Docker Engine。只在初次安装时创建权限为 600 的 `dola.env`，以 `deploy/dola.env.example` 为模板。在宿主机配置下面的 Nginx，端口填 8000。隔离浏览器镜像沿用单独的 Cloak 构建步骤。限制 `data/` 访问权限，不将数据卷挂载给无关容器。

| 配置 | 公网要求 |
|---|---|
| `DOLA_PUBLIC_BASE` | 例 `https://video.example.com`，与面板和成片所用域名一致 |
| `DOLA_ADMIN_KEY` | 只在首次创建 admin 时生效，留空不创建。可用密码管理器或 `openssl rand -hex 24` 独立生成。登录后修改初始密码，在安全保管恢复资料后移除初始化变量 |
| `DOLA_API_KEYS` | 可留空，仅接受面板签发的有效密钥。环境变量 Key 无额度限制，建议给每个客户单独发有额度和有效期的 Key |
| `DOLA_CORS_ORIGINS` | 默认留空。跨站画布需列出完整可信来源，如 `https://canvas.example.com`。不允许通配符，面板只支持同源 |
| `DOLA_HOST` | 源码服务固定监听 `127.0.0.1`。Docker 在容器内监听，宿主机只发布到回环地址 |

### Nginx 和验收

[站点模板](nginx-site.conf.example) 放在 `http` 上下文内。手动配置时替换 `YOUR_DOMAIN`、`YOUR_PORT` 和唯一的 `YOUR_ZONE`（仅字母数字和下划线）。先启用 `# HTTPS` 之前的部分，用 `/var/www/dola-acme` 作为证书验证目录。取得证书后启用完整模板，按实际情况修改证书和日志路径。检查 `nginx -t` 后再加载。模板按公网直连 Nginx 设计，前置 CDN 时需按提供方说明仅信任实际代理节点，并实测限速所用的客户端地址。

- HTTP 仅用于证书验证和跳转，客户端从第一次请求就使用 HTTPS。确认证书链、域名和自动续签均正常。验证外部无法直接连接应用端口。
- 匿名 `GET /health` 只应返回 `ok` 和 `version`。带有效 API Key 时返回队列及容量汇总。匿名任务请求应为 401。登录面板后刷新，再点注销，确认回到登录页。
- 每 IP 普通请求平均每秒 30 次，额外突发 60 次，同时处理上限 40。登录平均每分钟 10 次，允许额外突发 5 次。超限返回 429。大量客户共用同一网关时，按实际轮询量和带宽调整。请求体上限 64 MiB，登录 4 KiB。
- 成片地址仍按完整链接交付，持有链接者可访问。不要把链接、令牌或带权限的 URL 写入共享日志。检查外围代理、CDN 和运维平台的日志及缓存规则。限制服务和代理的出站访问，禁止访问云元数据及无关内网服务。

配置参考 [OWASP REST 安全指南](https://cheatsheetseries.owasp.org/cheatsheets/REST_Security_Cheat_Sheet.html)、[NIST 密码要求](https://pages.nist.gov/800-63-4/sp800-63b.html)、[Nginx 请求限速](https://nginx.org/en/docs/http/ngx_http_limit_req_module.html)及 [Docker 端口发布](https://docs.docker.com/engine/network/port-publishing/)。

# 旧版部署手册（CentOS 7 / glibc 2.17 / 宝塔面板）

## 0. 目录约定

| 项 | 路径 |
|---|---|
| 代码 | `/www/wwwroot/stable-dola-pool`（属主 `www:www`） |
| Python 运行时 | `/www/server/pyenv-dola/python`（CPython 3.11.9 独立发行版） |
| 虚拟环境 | `<代码目录>/.venv` |
| Node（bdms 签名） | `/usr/local/bin/node`（v16 即可，官方二进制在 glibc 2.17 上能跑） |
| 日志 | `/www/wwwlogs/python/stable-dola-pool/{access,error}.log` |
| 运行期数据 | `tasks.db`、`pool_usage.db`、`downloads/`、`refs/`、`accounts/` |

## 1. Python 与依赖

```bash
# 1) 独立发行版 Python（自带 OpenSSL 3，不依赖系统 python2）
mkdir -p /www/server/pyenv-dola && cd /www/server/pyenv-dola
curl -sSL -o py311.tar.gz \
  https://github.com/astral-sh/python-build-standalone/releases/download/20240726/cpython-3.11.9%2B20240726-x86_64-unknown-linux-gnu-install_only.tar.gz
tar -xzf py311.tar.gz && rm -f py311.tar.gz

# 2) venv + 依赖（必须带 -c 约束文件，见下）
cd /www/wwwroot/stable-dola-pool
/www/server/pyenv-dola/python/bin/python3 -m venv .venv
.venv/bin/pip install -i https://pypi.tuna.tsinghua.edu.cn/simple --upgrade pip setuptools wheel
.venv/bin/pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -c deploy-constraints.txt -r requirements.txt
.venv/bin/pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -c deploy-constraints.txt -r deploy-extra-requirements.txt
```

**为什么必须带 `-c deploy-constraints.txt`**：`pillow / greenlet / numpy / opencv-python-headless`
最新版只发 manylinux_2_28 轮子，glibc 2.17 上会退化成源码编译，而这类机器通常没有 clang。
`deploy-extra-requirements.txt` 则补了 `requirements.txt` 漏掉的 `opencv-python-headless`
（import 链 `server.py → browser_pool.py → video_worker_ui.py → gap.py → cv2`）。

## 2. Node（纯 API 出片的 bdms 签名依赖）

```bash
mkdir -p /www/server/nodejs && cd /www/server/nodejs
curl -sSL -o node16.tar.xz https://registry.npmmirror.com/-/binary/node/v16.20.2/node-v16.20.2-linux-x64.tar.xz
tar -xJf node16.tar.xz && rm -f node16.tar.xz
ln -sfn /www/server/nodejs/node-v16.20.2-linux-x64/bin/node /usr/local/bin/node
ln -sfn /www/server/nodejs/node-v16.20.2-linux-x64/bin/npm  /usr/local/bin/npm

# 自测（能出 a_bogus 就对了）
echo '{"url":"https://www.dola.com/api/samantha/chat/completion?aid=1","method":"POST","headers":{},"body":"{}","cookies":{}}' \
  | node protocol/js/bdms_sign_url.js | head -c 160
```

> v18/v20 官方二进制要 glibc ≥ 2.28，CentOS 7 跑不了；v16 足够。

## 3. systemd 托管（本目录的模板）

```bash
cp deploy/run.sh.example /www/wwwroot/stable-dola-pool/run.sh     # 改域名，密码与 Key 放同目录 dola.env
cp deploy/service.sh          /www/wwwroot/stable-dola-pool/
cp deploy/healthcheck.sh      /www/wwwroot/stable-dola-pool/
chmod 750 /www/wwwroot/stable-dola-pool/{run.sh,service.sh,healthcheck.sh}
chown -R www:www /www/wwwroot/stable-dola-pool

cp deploy/stable-dola-pool.service        /etc/systemd/system/
cp deploy/stable-dola-pool-health.service /etc/systemd/system/
cp deploy/stable-dola-pool-health.timer   /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now stable-dola-pool stable-dola-pool-health.timer
```

- `stable-dola-pool.service`：单进程 uvicorn，`Restart=always`，`MemoryLimit=2800M`
  （跑飞被内核杀掉后自动拉起，而不是半死卡着）。
- `stable-dola-pool-health.timer` + `healthcheck.sh`：每 2 分钟探 `/health`，
  连续 3 次不通自动重启服务。

## 4. nginx 反代

按上方公网章节配置 HTTPS，端口填 8000。宝塔维护的证书路径、验证目录与日志路径按站点设置调整。限速区、日志格式及 map 需要放在 http 上下文。

## 5. 环境变量（systemd 加载 dola.env，run.sh 显式赋值优先）

| 变量 | 建议值 | 说明 |
|---|---|---|
| `DOLA_PUBLIC_BASE` | `https://你的域名` | `video_url` 拼接基址，客户端必须可达 |
| `DOLA_API_KEYS` | `sk-dola-…` | 环境变量 Key（不受额度限制），逗号分隔多个 |
| `DOLA_MAX_CONCURRENCY` | `5`（0 = 不限） | 达到上限后排队。已有配置文件中的显式值仍生效，面板「设置 → 全局并发」保存的值优先 |
| `DOLA_MAX_PENDING_TASKS` | `5000` | 待处理任务上限（超出 429）。放开并发后这才是真正的派发闸门 |
| `DOLA_THREAD_POOL_MAX` | `0` | 纯 API 生成使用同步线程。自动模式取 64、CPU 核数 × 8、并发上限加预留线程三者中的最大值。预留量为并发的 25% 向上取整，至少 16 个。正数为显式上限 |
| `DOLA_PURE_POLL_INTERVAL` | `60` | 上游轮询间隔（秒）。每次轮询都要过 BDMS 签名，调大直接降签名压力 |
| `DOLA_SIGNER_PROCESSES` | `12` | BDMS 签名进程池大小。签名是 CPU 密集，并发靠多进程横向扩，建议 ≈ CPU 核数 |
| `DOLA_REFERENCE_THUMB_COUNT` | `8` | 每个任务保留的缩略图张数，面板保存值优先，最多 30 张且不超过上传上限（`0` = 关闭）；最长边 `DOLA_REFERENCE_THUMB_MAX_PX`(160) |
| `DOLA_VIDEO_DELIVERY` | `download` | 全局交付策略：`download` / `link` / `link_only`（面板「设置 → 视频交付」优先） |
| `DOLA_DOUBAO_VIDEO_DELIVERY` | 空 | 豆包专属交付策略覆盖（留空继承全局；混合号池建议仅豆包设 `link_only`） |
| `DOLA_DOUBAO_REQUIRE_UNWATERMARKED` | `1` | 豆包 `link_only` 是否强制要求官方返回可验证的无水印凭证（`0` 允许交付并标注 `unknown`） |
| `DOLA_MIN_SUBMIT_INTERVAL_SECONDS` | `20` | 同号两次提交最小间隔，缓解上游 `710022002` 限流 |
| `DOLA_NATIVE_DURATION_MAX` | `15` | 任意时长上限（0 = 只放原生 5/10/15/30） |
| `DOLA_ALLOW_30S_PAIR` | `1` | 上游要拆段时本地生成 2×15 秒 + ffmpeg 拼接 |
| `DOLA_CORS_ORIGINS` | 空或完整前端来源 | 浏览器直连（画布）需要 |
| `DOLA_REFERENCE_FILE_DIR` / `DOLA_REFERENCE_TOTAL_MAX_BYTES` | `refs` / `67108864` | 参考图落盘目录与单请求总量上限 |
| `DOLA_MAX_PROMPT_CHARS` | `20000` | 单条 prompt 上限（超出 422） |
| `DOLA_TASK_RETENTION_DAYS` / `DOLA_DOWNLOAD_MAX_BYTES` | `14` / `21474836480` | 任务保留期、出片目录体积上限（超限自动清旧） |
| `DOLA_MAX_QUEUE_WAIT_SECONDS` / `DOLA_STALE_TASK_SECONDS` | `1800` / `600` | 排队等待上限、看门狗判「没进展」的阈值 |
| `DOUBAO_HANDOFF_SECONDS` | `90` | 正式 D+ v3 确认后无执行信号时转后台只读的等待秒数，0 关闭此计时器 |
| `DOLA_SIGN_TIMEOUT` / `DOLA_SIGN_RECYCLE_AFTER` | `5` / `500` | BDMS 签名单次超时、长驻进程重启频率 |

### 豆包普通模式的 500 路配置示例

适用于单进程、异步提交、`execution_mode=chat`、单条原片。下列值供容量验证使用，服务仍保留原来的启动默认值。

```dotenv
DOLA_MAX_CONCURRENCY=500
DOLA_MAX_PENDING_TASKS=1000
DOLA_THREAD_POOL_MAX=0
DOLA_DOUBAO_VIDEO_DELIVERY=link_only
```

- 500 路时自动线程池至少允许 625 个线程，按需创建。面板上调并发时自动扩容，旧线程池中的工作继续完成。调低时由并发闸门控制新任务。检查容器 PID、进程线程数和文件描述符限制，注意为后台任务留余量。
- 面板保存的全局并发、待处理上限和交付设置优先。待处理数包含运行中和排队中任务。客户 Key 还可以单独限额。账号锁和并发闸门在单进程内生效，不要给同一号池开启多个独立 worker。
- 仅直链任务返回 `/v/<任务ID>.mp4`，播放时 302 跳转到豆包。请求参数可覆盖默认交付策略。参考图、失败重试素材、缩略图和任务记录仍占磁盘。旧库首次启动会补索引，按现有数据量预留启动时间和磁盘空间。
- 在仓库根目录使用 Python 3.12 和开发依赖运行 `python scripts/benchmark_capacity.py --hold 20 --daily`。脚本使用临时 SQLite、7,000 个模拟账号、28 万条历史任务，通过进程内 ASGI 接口依次测 100、200、300、400、500 路。每档都等全部线程就绪后再计时。客户端每 5 秒查一次，模拟上游每 10 秒写一次进度。查询延迟含计划发送时刻之后的调度等待。`process_peak_mib` 是进程累计峰值。
- `--daily` 另跑 2 万次数据库创建、状态更新和查询，校验日限额和重放。测试使用小图和模拟回执，未覆盖公网带宽、真实生成时长、上游额度和限流。线上应结合任务堆积、进程资源及真实参考图大小逐级调整。

## 6. 排障小抄

```bash
curl -s -H "Authorization: Bearer $KEY" http://127.0.0.1:8000/health | python -m json.tool \
  | grep -A8 -E 'storage|queue'          # 库/磁盘体积、排队与 ETA
ls -la /www/wwwroot/stable-dola-pool/tasks.db      # 正常 100KB~几 MB 量级
tail -f /www/wwwlogs/python/stable-dola-pool/access.log   # stdout：[maint]/[watchdog]/[resume]/[pool]
tail -f /www/wwwlogs/python/stable-dola-pool/error.log    # 异常堆栈
systemctl status stable-dola-pool                        # 服务状态
```

- 面板卡死先看 `tasks.db` 体积和 `select sum(length(reference_images)) from tasks;`
  —— 任务表里**绝不能存 base64/二进制**（历史上被撑到 587MB，接口 MemoryError）。
- 任务长时间没结果看 `[watchdog]` 行：超过 `DOLA_MAX_QUEUE_WAIT_SECONDS` 仍在排队会被判失败并写明原因。
- 大量 `710022002 当前服务访问频繁` = 上游限流，调大 `DOLA_MIN_SUBMIT_INTERVAL_SECONDS`
  或降低 `DOLA_MAX_CONCURRENCY`，别脉冲式批量提交。
