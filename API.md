# dola-pool 接口文档

dola-pool 把 Dola（dola.com）与豆包（doubao.com）账号组成号池，对外提供 OpenAI 兼容的视频生成、图片生成接口，并兼容火山 Ark 任务式协议。本文说明接入方式、鉴权、各接口的请求与响应、限制和错误码；管理面板接口与常用环境变量见文末附录。

## 基本信息

| 项 | 值 |
|---|---|
| Base URL | `https://<你的域名>`（下文写作 `https://your-domain`） |
| 鉴权 | `Authorization: Bearer <API Key>`，Key 在管理面板「API 密钥」中创建 |
| 交互式文档 | `https://your-domain/docs`：列出全部调用接口，可在页面里直接试调 |
| OpenAPI 描述 | `https://your-domain/openapi.json`：与 `/docs` 同源，可导入 Apifox、Postman 等工具 |
| 服务版本 | `GET /health` 返回的 `version` 字段 |
| 管理面板 | `https://your-domain/` |

`/docs` 与 `/openapi.json` 只列调用方使用的接口；管理面板接口不在其中，见附录 A。

---

## 接入说明

### 第 1 步：准备 Key 和模型

在管理面板「API 密钥」中为调用方创建 Key，可同时设置每日任务数、并发上限、允许的时长和过期时间。可用模型用 `GET /v1/models` 获取（无需鉴权）。

### 第 2 步：提交任务、轮询、取视频

```bash
BASE=https://your-domain
KEY=<你的 API Key>

# 1) 提交一条 10 秒竖屏视频，立即返回任务 ID
curl -s -X POST "$BASE/v1/videos/generations"   -H "Authorization: Bearer $KEY" -H "Content-Type: application/json"   -d '{"model":"seedance-2.0-fast","prompt":"一只猫在窗台上看雨","size":"720x1280","duration":10}'
# -> {"id":"video_xxx","status":"queued","model":"seedance-2.0-fast","prompt":"..."}

# 2) 每 3～5 秒查询一次
curl -s "$BASE/v1/videos/video_xxx" -H "Authorization: Bearer $KEY"
# -> queued -> processing -> completed（带 video_url）

# 3) 下载：直接下载 video_url，或使用内容接口
curl -s "$BASE/v1/videos/video_xxx/content" -H "Authorization: Bearer $KEY" -o out.mp4
```

提交是异步的：接口立即返回 `queued`，视频生成通常需要数分钟，需要轮询查询接口。`video_url` 是本服务的地址（`/videos/<文件>.mp4` 或 `/v/<任务ID>.mp4`），不会因为上游临时链接过期而失效。

### 第 3 步：接入网关或画布工具

| 接入方 | 做法 |
|---|---|
| new-api / OpenAI 兼容网关 | Base URL 填服务地址，提交用 `POST /v1/videos/generations` 或 `POST /v1/videos`，查询用 `GET /v1/videos/{id}`，取文件用 `GET /v1/videos/{id}/content`，详见 [6.3](#63-接进-new-api--openai-兼容网关) |
| 画布工具（Sora 风格 multipart） | 直接调用 `POST /v1/videos/generations`，表单字段见 [3.1](#31-创建视频任务openai-风格) |
| 火山 Ark 任务式工具 | 使用 [3.7](#37-火山-ark-任务式协议画布工具兼容) 的任一路径前缀 |
| 浏览器前端直连 | 默认同源，跨站画布需在 `DOLA_CORS_ORIGINS` 配置精确来源 |

### 指定执行方式（chat / work / auto）

JSON、multipart 和 Ark 接口支持 `execution_mode`：

| 值 | 含义 |
| --- | --- |
| `chat` | 普通模式，不进入工作模式。豆包只派给有普通入口的账号，跳过工作号；Dola 的 2.0 只有 5 / 10 秒 |
| `work` | 工作模式：用 CloakBrowser 打开网页，进入工作模式并选择视频技能。豆包工作号和个人号都可以派 |
| `auto` | 默认，不传就是它。由号池决定，规则见下 |

`auto` 的规则：

| 站点 | 条件 | 实际方式 |
| --- | --- | --- |
| 豆包 | 派到工作号 | `work` |
| 豆包 | 派到个人号或未识别的账号 | `chat` |
| Dola | 2.0 的 15 秒，且面板开启了「2.0 的 15 秒」 | `work` |
| Dola | 2.0 的 30 秒，且面板开启了「2.0 的 15 秒」 | 两段 15 秒 `work` 拼接 |
| Dola | 其它 | `chat` |

豆包的账号类型按 Cookie 里的 `has_biz_token`，或豆包启动接口返回的会话模式识别。同一个豆包 `auto` 请求换号后可能改用另一种方式；需要固定方式时请明确传 `chat` 或 `work`。
显式指定的方式不会被悄悄换掉：`chat` 遇到全是工作号的号池、或工作模式独有的时长会直接报错，`work` 不会按普通模式执行。提交和查询结果里的 `execution_mode` 是实际采用的方式；豆包 `auto` 任务派到账号之前显示 `auto`。

豆包仍使用 `doubao-` 模型名，例如：

```json
{"model":"doubao-seedance-2.0-fast","prompt":"白鹭飞过清晨湖面","duration":15,"ratio":"16:9","execution_mode":"work"}
```

Dola 使用 `seedance-2.0-fast`。显式 `work` 的 30 秒请求尝试**单条原生 30 秒**；上游拒绝或返回短片时记录实际结果，保留已获得的视频，不自动拼接或补做。`auto` 的 Dola 30 秒仍按原有配置使用两段拼接。

工作模式需要安装 CloakBrowser。账号可以不绑定代理：没绑定时使用默认代理 `DOLA_PROXY`，留空则用服务器网络。绑定的代理已停用或没有可用节点时，不会改走默认代理或直连，任务在发送前停止。Dola 仍只接受日本 / 韩国出口，服务器不在日韩时 Dola 账号还是要绑代理。两个站点分别使用自己的 Cookie、技能和会话接口，共用全局并发、账号锁及工作模式浏览器名额。Dola 工作模式按每号 7 天一次免费额度记账；豆包沿用自身额度和套餐限制。付费确认会停止，发送后超时只读取原会话，不重复提交。

工作模式发送前核对输入框正文与本次任务完全一致，技能自带示例或其他内容混入时结束并报告参数问题。豆包通过明确的发送按钮提交，点击后即使前端响应延迟也只查询原会话，避免重复发送。豆包 2.5 的专用技能安装和账号权益仍须由官方页面确认。

管理员固定账号测试接口同样接受 `execution_mode`（对工作号传 `chat` 返回 422）；显式 `work` 允许单账号原生 30 秒尝试。原生 30 秒的可用性以实际回执和成片时长为准。

Dola 工作模式的单个任务可传 `"video_count": 2`、`"duration": 15`，要求同一个账号、同一个会话交付两条独立视频。返回后通过 `videos` 数组读取每条视频的地址和实际时长；`video_url` 保留第一条地址。只产出一条时任务报告条数不符并保留现有成片，不重新发送、不补做。此参数仅支持显式 Dola 工作模式的 15 秒请求，默认条数为 1。

当前服务实测：Seedance 2.0 Fast 的原生 30 秒请求被上游拒绝，回复时长范围为 5～15 秒；同一账号分两次提交 15 秒时，第一条成功、第二条触发工作模式的 7 天免费额度限制。单任务两条的测试账号也已达免费额度上限，未进入生成，双条结果仍待有可用额度时验收。测试生成收到周额度拒绝时，按上游给出的恢复时间锁定工作模式，不计入每日聊天额度。

### 排队与进度（`progress`）

`POST /v1/videos`（含 `/v1/videos/generations`）与 `GET /v1/videos/{id}` 的响应里都带一个
`progress` 对象，客户端可以直接拿 `message` 展示，不用自己猜：

```json
{
  "id": "video_xxx", "status": "queued",
  "progress": {
    "state": "queued",           // queued | running | done | failed
    "position": 3,                // 排队位次（1 = 下一个出片）
    "ahead": 2,                   // 前面还有几个任务
    "running": 2,                 // 正在出片数
    "workers": 5,                 // 全局并发上限，0 = 不限并发
    "typical_seconds": 260,       // 同档位预计耗时（近 3 天实测均值，样本不足用兜底表）
    "eta_seconds": 260,
    "eta_text": "约 4 分钟",
    "message": "排队中，预计约 4 分钟（前面还有 2 个任务）"
  }
}
```

- `status` 仍是权威状态字段（`queued/processing/completed/failed`），`progress` 只是**附加**信息，
  老客户端忽略它不受影响；
- `state` 的取值把服务端的 `processing` 映射成 `running`，方便直接显示"生成中"；
- `status=queued` 表示**还没拿到账号**（在等空闲账号或并发槽）；真正开始出片后才转成
  `processing`。所以不限并发时也可能短暂出现 `queued` —— 那是号被占满，不是服务端在限流；
- 生成大文件（30 秒档）时预计耗时较长（实测 6～10 分钟），客户端**不要**用几分钟的超时把任务判失败；
  画布前端已按这个字段在视频节点上显示「排队中，预计 N 分钟」。
- 携带有效 Bearer Key 请求 `GET /health` 也带一份队列概况：`queue: {queued, running, workers, typical_seconds, eta_text}`。

---

## 1. 鉴权

服务里有两套**完全独立**的鉴权，不要混用。

### 1.1 调用接口

```http
Authorization: Bearer <API_KEY>
```

Key 有两个来源，**先查环境变量、再查数据库**（`server.py::_auth`）：

| 来源 | 说明 | 额度限制 |
|---|---|---|
| 环境变量 `DOLA_API_KEYS`（逗号分隔，可配多个） | 部署时写死的 Key | `daily_limit=0`、`concurrency_limit=0`、允许全部时长 —— **不受限** |
| 管理面板「API 密钥」创建的客户 Key | 每个 Key 可单独设每日任务数、并发上限、允许时长、过期时间 | 按下表生效 |

面板 Key 的字段（`POST /api/admin/keys`）：

| 字段 | 语义 | `0` / 空 |
|---|---|---|
| `name` | 客户名（只用于统计与显示） | — |
| `daily_limit` | 每自然日最多受理多少个任务 | `0` = 不限 |
| `concurrency_limit` | 该 Key 同时进行中的任务数上限 | `0` = 不限（受服务端全局并发约束） |
| `allowed_durations` | 该 Key 允许的时长列表，如 `[5,10]` | 默认全允许 |
| `expires_at` | 过期时间（Unix 秒） | 不填 = 永不过期 |

> 客户任务、查询和生图始终要求有效 Bearer Key。没有配置密钥或最后一个密钥停用、过期时返回 `401`。旧示例中的占位值不再可用。

HTTP 请求体上限为 64 MiB，超限返回 `413`。参考图只接受公网 HTTP(S) 地址、data URL 或上传的文件。已签发的成片地址仍可凭完整链接访问，请按私密信息保管。

鉴权失败（`401`）：

| 响应体 | 触发条件 |
|---|---|
| `{"detail":"missing bearer token"}` | 没带 `Authorization`，或 `Bearer ` 后面为空 |
| `{"detail":"invalid api key"}` | Key 不存在 / 已禁用 / 已过期 |

### 1.2 管理接口（`/api/admin/*`）

管理接口用**会话令牌**（不是 API Key）：

```http
POST /api/admin/login
Content-Type: application/json

{"username":"admin","password":"<面板密码>"}
```

```json
{"ok":true,"auth_required":true,"token":"<SESSION_TOKEN>","username":"admin","role":"owner"}
```

之后所有管理请求带 `X-Admin-Key: <SESSION_TOKEN>`。使用该头调用 `POST /api/admin/logout` 可撤销当前会话。升级后旧会话失效。浏览器只能从面板同源调用管理接口，客户 API 的 CORS 配置不适用于管理接口。

新库用 `DOLA_ADMIN_KEY` 初始化 `admin`，留空不创建。面板密码要求 15 至 256 位，不能与环境变量 API Key 相同。登录请求体上限为 4 KiB。同一客户端和用户名在 60 秒窗口内失败 5 次后，余下时间返回 `429` 和 `Retry-After`。反向代理可独立限速。

| 响应体 | 触发条件 |
|---|---|
| `{"detail":"用户名或密码错误"}` | 账号或密码不对 |
| `{"detail":"请先登录"}` | 没带 `X-Admin-Key` |
| `{"detail":"登录已过期，请重新登录"}` | 令牌失效（有效期 12 小时） |

> 会话保存在数据库中，服务重启或面板一键更新后无需重新登录。

---

## 2. 能力、时长与计费口径

### 2.1 模型 × 时长 × 扣点

| 模型 | 支持时长 | 每次出片扣点 | 一个号一天（默认 4 点）能出 |
|---|---|---|---|
| `seedance-2.5` | 5 / 10 / 30 秒（15 秒报价 12 点出不了；30 秒需 `DOLA_30S_MODE=pair`，见下） | 5 秒 2 点、10 秒 4 点、15 秒 12 点、30 秒 2 点（补后半段时共 4 点） | 5 秒 2 条 / 10 秒 1 条 / 30 秒 2 条 |
| `seedance-2.0-fast` | 5 / 10 秒（普通聊天已没有 15 秒；在面板开启「2.0 的 15 秒」后走工作模式可请求 15 秒，以及两段 15 秒拼成的 30 秒，否则返回 422） | 5 秒 2 点、10 秒 4 点 | 5 秒 2 条，或 5 秒 + 10 秒各 1 条，或 10 秒 1 条 |

> `seedance-2.0-fast` 即 dola 网页上的「Seedance 2.0 Fast」。旧名 `seedance-2.0` 仍然收（按 2.0 Fast 处理，返回和落库的模型名是 `seedance-2.0-fast`），但 `/v1/models` 不再列出。

> 2.1.9 起扣点按「模型 + 时长」（dola 实际报价）。报价超过一个号每日额度的组合在提交时返回
> `422 seedance-2.5 生成 15 秒视频，dola 要扣 12 个额度，超过每个号每日上限 4 个，号池无法生成…`。

- 时长字段优先级：`duration` → `seconds` → `duration_seconds` → 默认 `10`。
  （new-api 的 sora/vinted 插件会把时长改写成 `seconds`，本服务已兼容。）
- 请求里**显式写了 2.0 / 2.5 版本**，就只允许该版本的时长，不会"悄悄换型号"。
- 写不出可识别的版本（如 `model: "seedance"`）时，按请求时长自动挑一个支持的版本。

### 2.1.1 豆包号的模型（2.3.0 起）

| 模型 | 支持时长 | 谁能用 | 豆包页面的消耗标注 |
|---|---|---|---|
| `doubao-seedance-2.0-mini` | 4～15 秒任意整数 | 豆包免费号、会员 | 日常生成使用（不标倍数） |
| `doubao-seedance-2.0-fast` | 4～15 秒任意整数 | 豆包免费号、会员 | 快速出片选择（不标倍数） |
| `doubao-seedance-2.0` | 4～15 秒任意整数 | 豆包会员 | 2 倍消耗 |
| `doubao-seedance-2.5` | 4～30 秒任意整数（原生 30 秒） | 豆包会员 | 5 倍消耗 |

豆包不公开每日免费额度的具体条数，也不报剩余；实测数据见 README「豆包号的模型」。

- 只派给号池里的豆包号（doubao.com 的 Cookie 导入）；没有豆包号时报 `号池里没有豆包号…`。
- 时长超范围直接 `422 doubao-seedance-2.0-mini 支持 4~15 秒（收到 20 秒）`；API Key 的时长白名单只约束 5/10/15/30 这几个档位。
- 水印按号设置：`DOUBAO_AUTO_NO_WATERMARK=1`（默认）时号池自动替号关掉「AI 生成」明水印，成片干净；
  普通聊天直提时，豆包返回指定付费按钮，或同时出现“付费额度”和“是否”时，按 `DOUBAO_ALLOW_PAID` 处理。包含“将消耗付费额度，并”的受理通知不按文字追问处理。金额、收费、积分等文字本身不触发付费判断。模型降档、素材授权和独立交易仍单独核对。

### 2.1.2 生图（2.4.0 起）

见 README「生图（Seedream）」：`POST /v1/images/generations`、`POST /v1/images/edits`，只接豆包号，
模型 `doubao-seedream-5.0-flash / -5.0-pro / -4.5 / -4.0`（一次 1 张，号关了 AI 水印即无水印）。
文生图首轮若由普通助手以纯文字结束，且原始请求匹配、未发现创作记录或付费确认，服务会保留原文，在同一会话用原模型和比例追发一次「直接绘图，不要改写提示词」。
带参考图时，追发前还要核对原附件及顺序，追发时重新关联同一批参考图。仍只返回普通文字时，服务会在请求时限内换号重试，合计最多尝试 3 个账号。
首发或续绘明确限流后，该豆包账号暂停生图和视频派单，直到下次每日重置。首发没有受理迹象，或续绘明确拒收且回查确认原会话未变化时，可尝试其他可用账号。若所有尝试均为此类拒收或纯文字，且至少一次被限流，接口返回 HTTP 429。受理状态不明时停止重试。
明确的内容拒绝不换号。仍在生成或只有占位图时继续等待原会话，超时未确认结果时停止，避免重复生成。
若所有尝试都已确认只返回文字，接口返回 HTTP 422，调用方可结束任务。各账号的原文可在管理面板的任务列表中展开查看。
混有未确认请求时仍按上游错误或超时处理，不能仅凭最后一条文字判断整次请求失败。

服务将同步生图或改图任务记为失败后，HTTP 422、429、502、504 响应保留原有的 `detail`，并返回
`X-Dola-Image-Status: failed` 和 `X-Dola-Image-Task-Id: img_…` 两个响应头。
调用方可以结束等待、显示失败原因，用任务号对照面板记录。该编号不能用于视频轮询。
超时或原图下载失败时，豆包仍可能已接单，不要自动重投。没有这组回执的网关错误不能证明任务已失败。

```bash
curl https://your-domain/v1/images/generations -H "Authorization: Bearer sk-xxx" -H "Content-Type: application/json" \
  -d '{"model":"doubao-seedream-5.0-flash","prompt":"雪地里的红色狐狸","size":"1536x1024"}'
# → {"created":1792373000,"data":[{"url":"https://your-domain/videos/img_xxx.png"}],"model":"Seedream 5.0 Flash",...}
```

### 2.2 尺寸 → 画幅

| 传入 `size` | 归一化 `ratio` |
|---|---|
| `1280x720`、`1920x1080` | `16:9` |
| `720x1280`、`1080x1920` | `9:16` |
| `1024x1024` | `1:1` |
| `1440x1080` | `4:3` |
| `1080x1440` | `3:4` |
| `1680x720`、`2520x1080` | `21:9` |

也可以用 `ratio` 直接传 `16:9 / 9:16 / 1:1 / 4:3 / 3:4 / 21:9`（Ark 风格接口同样支持这 6 种）；都不带就用上游默认。

### 2.2.1 分辨率 `resolution`（自动超分）

Dola 原片是 720p。创建任务时可以带 `resolution`：`720p`（或不传）交原片；`1080p` / `2k` / `4k`（也认 `1080`、`fhd`、`1440p`、`2160p` 等写法）在后台开启「按请求分辨率自动超分」且超分服务可用时，出片后自动超分到该档位。

- 超分完成前查询返回 `processing`；完成后 `video_url` 与 `video_url_hd` 都是高清地址（`/v/<id>-1080p.mp4`）；超分失败交原片 720p。
- 后台没开自动超分或超分服务不可用时，照常交原片，不报错。
- 写在哪里都行（OpenAI 风格和 Ark 协议规则相同，按顺序找第一个认得出的值）：
  - 顶层字段 `resolution`、`quality`、`video_resolution`、`output_resolution`、`video_quality`、`definition`；
  - 以上字段放在 `metadata`、`extra_body`、`parameters`、`params`、`options`、`config`、`generation_config`、`extra`、`input`、`settings` 里面也认；
  - 提示词里写 `--resolution 1080p` / `--rs 1080p`（这段会从提示词里去掉，不发给上游）。
  认不出的值（如 `quality: "high"`）按没写处理。
  比例 `ratio` / `aspect_ratio` 和尺寸 `size` 也按同样规则找（顶层优先，其次 `metadata` 等），例如：

  ```json
  {"model": "seedance-2.0-fast", "prompt": "海边日落", "seconds": 10,
   "metadata": {"ratio": "16:9", "resolution": "1080p"}}
  ```
- **确认有没有认出来**：创建和查询的返回里有 `resolution`（认出的档位，没写或认不出为 `null`）和 `upscale_note`（如「出片后自动超分到 1080p」「已超分到 1080p」，或没超分的原因）。要了 1080p 却看到 `resolution: null`，说明字段位置或写法不对。
- 高清地址 `/v/<id>-1080p.mp4` 支持 GET 和 HEAD，返回 302 跳到成片。
- 后台可选「没有 resolution 时按 `size` 判断」（按短边：1080 → 1080p、1440 → 2k、2160 → 4k）；默认不看 `size`，因为很多客户端默认就带 `1920x1080`。

### 2.3 服务级限制（默认值）

| 项 | 值 | 说明 |
|---|---|---|
| 号池账号数 | 见带密钥的 `GET /health` | 空池直接 `503` |
| 服务端全局并发 | `5`（`DOLA_MAX_CONCURRENCY`） | 满额后任务保持 `queued`，有空位再派发。面板保存的值优先，显式设为 `0` 时不限 |
| 排队等待上限 | `1800` 秒（`DOLA_MAX_QUEUE_WAIT_SECONDS`） | 超时未派发的任务会标为失败。排队不占用生成时限 |
| 待处理任务上限 | `100`（`DOLA_MAX_PENDING_TASKS`） | 满了返回 `429` |
| 单任务出片截止 | 纯 API 路径 `900` 秒（`DOLA_PURE_TIMEOUT`）／浏览器路径 `300` 秒（`DOLA_VIDEO_TIMEOUT`）；服务重启后续跑的任务，30 秒档放宽到 `1800` 秒 | 超时判 `failed` |
| 失败重试 | 普通任务不限次数，总时限 `600` 秒（`DOLA_TASK_DEADLINE` / `DOLA_VIDEO_MAX_ATTEMPTS`）；工作模式换号窗口默认 `1800` 秒（`DOLA_WORK_RETRY_SECONDS`） | 发送前失败自动换号，一轮试完等冷却后再来一轮；已拿到会话的超时继续取回原会话，工作模式 30 秒的第二段最多额外换号重做一次；上游会话最终卡片确认失败（无视频）时最多换号重提 `DOLA_GENERATION_FAILURE_RETRIES` 次 |
| Dola 账号每日额度重置 | `UTC` 每天 `0:00`（北京 8:00） | `DOLA_LIMIT_RESET_TZ` / `DOLA_LIMIT_RESET_HOUR` |

> 排队是**正常现象**：号池越大吞吐越高。提交后拿到 `queued` 就一直轮询即可，不要因为排队就重试提交（会重复扣额度）。

---

## 3. 调用接口

### 3.1 创建视频任务（OpenAI 风格）

```http
POST /v1/videos/generations
Authorization: Bearer <API_KEY>
Content-Type: application/json
```

请求体：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `prompt` | string | ✅ | 提示词，长度 ≥ 1 |
| `model` | string | | 默认 `seedance-2.0-fast`，可用值见 `GET /v1/models` |
| `duration` | int | | 4～30，默认 10；实际可用时长由模型决定，见 2.1 |
| `seconds` | int | | `duration` 的别名（new-api 插件用） |
| `duration_seconds` | int | | 同上 |
| `size` | string | | 见 2.2 映射表 |
| `ratio` | string | | 见 2.2 |
| `reference_images` | string[] | | 参考图 URL / data URI，见第 7 节 |
| `reference_source` | string | 省略 = 有参考图时 `ai_generated`、否则 `unspecified`（`DOLA_DEFAULT_REFERENCE_SOURCE`） | `ai_generated` 时提交前附加“参考图人物由 AI 生成”的来源说明，不改写返回的 `prompt`；显式 `unspecified` 关闭。`ai_generated` 但无参考图或非法值返回 422；不保证通过审核。JSON、multipart 和 Ark 顶层字段均支持。 |
| `image_url` / `image` / `input_image` / `input_images` | 任意 | | 参考图的兼容写法 |
| `resolution` | string | | `720p`（默认）/ `1080p` / `2k` / `4k`，见 2.2.1 |
| `execution_mode` | string | | `auto`（默认）/ `chat` / `work`，见「指定执行方式」 |
| `video_count` | int | | `1`（默认）或 `2`；`2` 仅用于 Dola 工作模式 15 秒 |

多余字段会被忽略（不会 422），方便各种网关直接转发。

也可以用 `multipart/form-data` 提交（Sora / 画布风格）：`model`、`prompt`、`seconds`（或 `duration`）、`size`、`ratio`、`resolution`、`execution_mode`、`reference_source` 为文本字段；参考图放在 `image[]` / `image` / `input_image` / `first_frame` / `last_frame` 文件字段，或在同名字段里填图片 URL。`video[]`、`audio[]` 暂不支持，会被忽略。

响应 `200`：

```json
{"id":"video_5f3c…","status":"queued","model":"seedance-2.0-fast","prompt":"一只猫在窗台上看雨"}
```

示例：

```bash
curl -s -X POST https://your-domain/v1/videos/generations \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{
        "model":"seedance-2.5",
        "prompt":"无人机穿过东京雨夜街道，电影感",
        "size":"1920x1080",
        "duration":30,
        "reference_images":["https://example.com/ref.jpg"]
      }'
```

### 3.2 创建视频任务（等价别名，返回 202）

```http
POST /v1/videos      # 与 3.1 完全同逻辑，只是 HTTP 状态码固定 202 Accepted
```

给「Sora/Vinted 风格」的任务插件用：请求体、响应体、错误码都与 3.1 一致，只有成功状态码是 `202`。

### 3.3 查询任务

```http
GET /v1/videos/{task_id}
Authorization: Bearer <API_KEY>
```

```json
{
  "id": "video_5f3c…",
  "status": "completed",
  "model": "seedance-2.5",
  "prompt": "无人机穿过东京雨夜街道，电影感",
  "video_url": "https://your-domain/videos/video_5f3c….mp4",
  "error": null
}
```

| 字段 | 说明 |
|---|---|
| `status` | `queued` / `processing` / `completed` / `failed` |
| `video_url` | 仅 `completed` 时有值；本服务地址 `/videos/<文件>.mp4`（服务端已下载）或 `/v/<任务ID>.mp4`（每次访问 302 到刷新后的上游直链），都可长期使用 |
| `videos` | 多条视频时的列表，每项含地址和实际时长；单条时可忽略，以 `video_url` 为准 |
| `progress` | 排队与进度，见「排队与进度」 |
| `resolution` / `upscale_note` | 服务端识别出的分辨率档位与超分说明，见 2.2.1 |
| `error` | 版权、内容审核、参考图和重复拦截提供可展示的固定建议。其他失败统一为「视频生成失败」。后台取回时提示稍后查看 |
| `execution_mode` | 实际执行方式 `chat` / `work`；豆包 `auto` 任务派到账号之前为 `auto` |
| `failure_code` | `content_copyright` 版权限制、`content_rejected` 内容审核未通过、`content_input_rejected` 参考图审核未通过、`content_duplicate` 原样重提已拦截。其他情况为 `null` |
| `upstream_error` | 兼容字段，固定为 `null`。原始错误码和诊断仅供管理员排查 |
| `video_url_hd` | 这条视频超分后的高清地址（`/v/<id>-1080p.mp4`，2K / 4K 为 `-2k` / `-4k`）；没有超分时为 `null`。见 [UPSCALE.md](UPSCALE.md) |
| `delivery_policy` | 任务创建时冻结的交付策略快照：`download` / `link` / `link_only` |
| `delivery` | 实际交付形态：`download` / `link` / `bucket`（未交付时为 `null`） |
| `delivery_status` | 交付状态：`delivered` / `downloaded` / `link_unavailable` / `watermark_rejected` / `watermark_unverified` |
| `watermark_status` | 官方水印校验结果：`unwatermarked` / `watermarked` / `unknown` |
| `watermark_reason` | 水印状态或拒绝原因说明 |
| `source_origin` | 视频实际来源标识（如 `doubao_high_bitrate` / `doubao_official_download` / `doubao_work_official`；可选原生高码率来源为 `doubao_native_high_bitrate`） |
| `source_strategy` | 豆包 `link_only` 任务创建时冻结的来源策略快照（`high_bitrate_preferred` / `official_download_preferred` / `high_bitrate_only` / `official_download_only`） |
| `allow_source_fallback` | 任务冻结的来源回退开关（两种 `*_only` 策略固定为 `false`） |
| `source_fallback_used` | 本次交付是否从首选来源回退到同一成片的其他合格官方直链 |
| `source_fallback_reason` | 发生来源回退时的脱敏原因说明 |
| `video_bitrate_estimated` | 码率是否由 `size * 8 / duration` 估算而来（估算时为 `true`，上游直报时为 `false`） |

任务号查询和业务请求号找回使用相同的错误提示。请勿根据错误文案判断是否已经受理或结算。
豆包 Fast 视频在生成前检查同一客户近 2 小时内已明确拒绝的任务。有效提示词、模型、时长、画幅、清晰度、生成方式、参考图原始内容和顺序均相同才会拦截。更换临时图片链接不会改变图片内容。拦截后返回 `status=failed`、`failure_stage=generation_failed`、`failure_code=content_duplicate`，未提交上游生成。拦截不会延长时间窗口。仅相似的请求正常处理，不封禁用户。

上述四种内容失败均应停止自动重提，请用户核对授权、调整素材或提示词后再用新请求号创建。相同幂等号只会返回原任务。超时或处于取回中时只查询原单。

部署共享 Relay 时，先在 Dola 的 `DOLA_RELAY_KEY_HASHES` 中配置每把 Relay 专用密钥的完整 SHA-256 十六进制摘要，多个用逗号分隔。摘要不赋予调用权限。普通直连密钥按自身隔离，传入内部客户标识会返回 422。共享密钥缺少客户标识时兼容旧版请求，跳过重复检查和相似记录，避免不同客户互相影响。升级前核对所有实际渠道的服务密钥，切换版本后用隔离订单验证客户边界。不要把客户自己的直连密钥加入共享列表。

确认参数阶段出现的非零 `ai_creation_res_code`（如 `710082041`）不代表失败；含义未公开的错误码也不要当成风控或额度不足。

**只能查到自己 Key 创建的任务**；别人的 task_id 一律 `404 task not found`。

### 3.4 取视频内容（new-api 任务插件兼容）

```http
GET /v1/videos/{task_id}/content
Authorization: Bearer <API_KEY>
```

- `200` → 二进制流（`Content-Type: video/mp4`）；直链交付的任务返回 `302` 跳到上游直链，客户端跟随跳转即可。
- `409 {"detail":"video not ready"}` → 还没 completed。
- `502 {"detail":"failed to fetch video from upstream"}` → 视频文件读取失败。
- `404 {"detail":"task not found"}` → 任务不存在或不属于该 Key。

### 3.5 模型列表

```http
GET /v1/models        # 无需鉴权
```

返回 Dola 视频模型、豆包视频模型和豆包生图模型，例如：

```json
{"object":"list","data":[
  {"id":"seedance-2.0-fast","object":"model","owned_by":"dola-pool","created":0},
  {"id":"seedance-2.5","object":"model","owned_by":"dola-pool","created":0},
  {"id":"doubao-seedance-2.0-mini","object":"model","owned_by":"dola-pool-doubao","created":0},
  {"id":"doubao-seedance-2.0-fast","object":"model","owned_by":"dola-pool-doubao","created":0},
  {"id":"doubao-seedance-2.0","object":"model","owned_by":"dola-pool-doubao","created":0},
  {"id":"doubao-seedance-2.5","object":"model","owned_by":"dola-pool-doubao","created":0},
  {"id":"doubao-seedream-5.0-flash","object":"model","owned_by":"dola-pool-doubao","created":0}
]}
```

### 3.6 健康检查 / 容量探测

```http
GET /health           # 匿名仅返回 ok 和 version
Authorization: Bearer <API_KEY>   # 查看以下容量汇总时必填
```

```json
{
  "ok": true,
  "version": "2.8.9",
  "pool": {"account_count": 1, "healthy_count": 1, "inflight": 0, "…":"…"},
  "queue": {"queued": 0, "running": 0, "workers": 0, "typical_seconds": 260, "eta_text": "约 4 分钟"},
  "available": true,
  "pending_tasks": 0,
  "max_pending_tasks": 100
}
```

调用方可以用它做**容量探测**：`available=false` 或 `pool.healthy_count=0` 时先别提交（虽然提交也会得到 429/503，但一次探测比多次失败请求便宜）。

### 3.7 火山 Ark 任务式协议（画布工具兼容）

下列 4 个前缀**等价**，都注册了同样的逻辑（画布/Ark 类工具任选其一即可）：

```
/v1/video/contents/generations/tasks
/api/v3/contents/generations/tasks
/v1/contents/generations/tasks
/seedance/v3/contents/generations/tasks
```

创建：

```http
POST {前缀}
Authorization: Bearer <API_KEY>

{
  "model": "seedance-2.5",
  "content": [
    {"type":"text","text":"一只柴犬在雪地里奔跑"},
    {"type":"image_url","image_url":{"url":"https://example.com/dog.jpg"}}
  ],
  "duration": 10,
  "ratio": "16:9"
}
```

响应：`{"id":"video_xxx","status":"queued"}`

查询：

```http
GET {前缀}/{task_id}
```

```json
{
  "id": "video_5f3c…",
  "model": "seedance-2.5",
  "status": "succeeded",
  "created_at": 1789804800,
  "updated_at": 1789804923,
  "content": {"video_url": "https://your-domain/videos/video_5f3c….mp4"}
}
```

状态映射：`queued→queued`、`processing→running`、`completed→succeeded`、`failed→failed`。失败时的 `error` 提示、`failure_code` 和 `upstream_error` 与 3.3 相同。

### 3.8 静态出片文件

```http
GET /videos/<文件名>.mp4      # 无需鉴权
```

服务端下载交付时 `video_url` 指向这里（`DOLA_DOWNLOAD_DIR` 目录）；生图结果也在这里。

```http
GET /v/<任务ID>.mp4           # 无需鉴权，支持 HEAD
```

直链交付时 `video_url` 指向这里，每次访问 302 到刷新后的上游直链；`/v/<任务ID>-1080p.mp4`（或 `-2k` / `-4k`）是超分结果。

- `link` 模式支持 `?relay=1` 在直链无法直连时经账号代理中转。
- `link_only`（严格仅直链）模式禁止 `?relay=1`（返回 `409`），也禁止下载落盘、自动/手动转存及自动/手动超分；过期刷新失败时返回 `502`，不会静默回退到服务器下载。
- `link_only` 的成片若在管理面板点击「预览」，面板先调用 `POST /api/admin/tasks/<任务ID>/playback-token` 获取 300 秒、单任务、仅播放范围的无凭据 `playback_url`（`/preview/<一次性令牌>.mp4?relay=1`），再由播放器携带 `Range` 请求该地址。只为这次管理员主动预览按需经账号代理流式中转，不下载落盘、不转存，也不改变任务交付策略或保存的视频链接；普通 `/v/<任务ID>.mp4?relay=1` 仍返回 `409`，`preview-token` 签发的旧预览地址不获得中继能力。令牌不能用于其他任务或省略 `relay=1`，携带管理凭据访问预览媒体地址仍返回 `403`；令牌到期或流断开后再次预览会重新申请。
- 客户创建任务（`/v1/videos/generations`、`/v1/videos`、Ark 任务接口）及面板测试生成均支持可选参数 `delivery_policy`（`download` / `link` / `link_only`）、`require_unwatermarked`（布尔值）、`source_strategy`（四种豆包来源策略）与 `allow_source_fallback`（布尔值；与 `*_only` 互斥，传 `true` 返回 `422`）。

---

## 4. 任务状态机与轮询建议

```
提交 ──► queued ──► processing ──► completed   (video_url 可用)
               └───────────────► failed       (error 给出统一提示)
```

- `queued`：已受理、等并发额度或等账号。
- `processing`：已经开始出片（内部可能因失败在换号重试）。
- `completed`：`video_url` 就绪。
- 豆包对话模式仅直链任务已出片、已保存原视频标识且链接暂不可用时，查询返回 `processing`。后台立即按原标识刷新，随后按 `DOLA_RECOVER_INTERVAL_SECONDS` 重试，最多 15 分钟且不超过 `DOLA_RECOVER_TIMEOUT_SECONDS`（设为 0 关闭）。不重新生成。取回成功转为 `completed`，超时转为 `failed`，仍可由管理员取回原片。
- `failed`：`error` 仅供展示。若 `failure_stage=recovering`，请继续查询原任务，避免重复提交。

| 场景 | 建议 |
|---|---|
| 轮询间隔 | 3～5 秒；不要 < 1 秒（无收益） |
| 轮询上限 | 一般档建议按 15 分钟设上限（纯 API 路径出片截止 900 秒）；30 秒档按 30 分钟 |
| 客户端超时 | 单次查询 10 秒足够（接口是立即返回的） |
| 不要做的事 | 失败就立刻重新提交同一个 prompt（会重复占用账号额度）；应等 `failed` 后再决定重试 |

---

## 5. 错误码总表

### 调用接口

| HTTP | `detail` 文案（原文） | 含义与处理 |
|---|---|---|
| `400` | `invalid json body` | 请求体不是合法 JSON |
| `401` | `missing bearer token` | 没带 Key |
| `401` | `invalid api key` | Key 不对/被禁用/过期 |
| `404` | `task not found` | 任务不存在，或不属于该 Key |
| `409` | `video not ready` | 视频还没出完（仅内容端点） |
| `422` | `seedance-2.0-fast 仅支持 5/10 秒视频（收到 15 秒）` | 模型与时长不匹配 |
| `422` | `不支持的模型/时长组合：模型='x'，时长=7秒（seedance-2.5 仅支持 5/10/30 秒，seedance-2.0-fast 仅支持 5/10 秒）` | 同上，模型名无法识别时 |
| `422` | `当前 API Key 不允许生成 30 秒视频` | Key 的 `allowed_durations` 限制 |
| `422` | `dola 自 2026-10-12 起单条视频最长 15 秒，30 秒无法直接生成…` | `DOLA_30S_MODE=reject`（默认）时请求 30 秒 |
| `422` | `豆包 Fast 参考图最多 9 张` / `参考图片最多 30 张` / `参考文件不是有效图片` / `参考图片只支持 http/https 公网 URL` / `参考图片 URL 指向内网或保留地址` / `参考图片超过单文件大小限制` | 参考图校验失败 |
| `422` | pydantic 校验错误（如缺 `prompt`） | 请求体字段不合法 |
| `429` | `账号限流：所有已开启调度的账号均已达到 Dola 每日视频上限，请明天再试` | 号池当天额度用尽，UTC 0 点（北京时间 8 点）恢复 |
| `429` | `积分不足：所有已开启调度的账号都没有足够积分，请等待额度刷新` | 号池积分不足 |
| `429` | `API Key 今日额度已用完（N 个任务）` | 该 Key 的 `daily_limit` 用完 |
| `429` | `待处理任务已达到服务上限（100）` | 服务端队列满，稍后重试 |
| `502` | `failed to fetch video from upstream` | 内容接口读取视频文件失败 |
| `503` | `no account in pool` | 号池没有任何账号（运维告警项） |

### 管理接口

| HTTP | 文案 | 说明 |
|---|---|---|
| `401` | `用户名或密码错误` | 登录失败 |
| `401` | `请先登录` | 没带 `X-Admin-Key` |
| `401` | `登录已过期，请重新登录` | 令牌失效（重启后必现，需重新登录） |
| `409` | `账号正在出片，稍后再验证` / `账号正在出片，不能删除` | 账号忙 |
| `409` | `验证失败（服务器异常）: xxx` | 验证流程内部异常（**含 Node.js 缺失这类环境问题**） |
| `409` | `代理名称已存在: xxx` | 代理重名 |
| `400` | `动态IP 代理要么填提取链接，要么粘贴节点列表（host:port:user:pass 一行一个）` | 动态代理创建参数不足 |

---

## 6. 完整对接示例

### 6.1 curl 全流程

```bash
BASE=https://your-domain
KEY=sk-your-key

TASK=$(curl -s -X POST "$BASE/v1/videos/generations" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model":"seedance-2.0-fast","prompt":"赛博朋克城市夜景","size":"1280x720","duration":10}' \
  | python -c 'import sys,json;print(json.load(sys.stdin)["id"])')

while :; do
  R=$(curl -s "$BASE/v1/videos/$TASK" -H "Authorization: Bearer $KEY")
  S=$(echo "$R" | python -c 'import sys,json; d=json.load(sys.stdin); print("recovering" if d.get("failure_stage") == "recovering" else d["status"])')
  case "$S" in
    completed) echo "$R"; curl -s "$BASE/v1/videos/$TASK/content" -H "Authorization: Bearer $KEY" -o out.mp4; break;;
    failed)    echo "$R"; break;;
    *)         sleep 4;;
  esac
done
```

### 6.2 Python（同步轮询，带 429 退避）

```python
import time, requests

BASE = "https://your-domain"
KEY  = "sk-your-key"
H    = {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}

def create(prompt, duration=10, model="seedance-2.0-fast", size="720x1280", refs=None, retries=3):
    body = {"model": model, "prompt": prompt, "duration": duration, "size": size}
    if refs:
        body["reference_images"] = refs
    for i in range(retries):
        r = requests.post(f"{BASE}/v1/videos/generations", headers=H, json=body, timeout=30)
        if r.status_code in (200, 202):
            return r.json()["id"]
        if r.status_code == 429:                    # 队列满/额度用尽：退避后再试
            time.sleep(5 * (i + 1)); continue
        r.raise_for_status()                        # 4xx 参数问题直接抛出
    raise RuntimeError("create failed after retries")

def wait(task_id, interval=4, timeout=1800):
    end = time.time() + timeout
    while time.time() < end:
        r = requests.get(f"{BASE}/v1/videos/{task_id}", headers=H, timeout=15)
        r.raise_for_status()
        d = r.json()
        if d["status"] == "completed":
            return d["video_url"]
        if d["status"] == "failed" and d.get("failure_stage") != "recovering":
            raise RuntimeError(d["error"])
        time.sleep(interval)
    raise TimeoutError("轮询超时")

url = wait(create("一只柴犬在雪地里奔跑，30fps 电影感", duration=10))
print("视频地址:", url)
open("out.mp4", "wb").write(requests.get(url, timeout=120).content)
```

### 6.3 接进 new-api / OpenAI 兼容网关

| 项 | 填法 |
|---|---|
| 渠道类型 | OpenAI 兼容 / Sora 任务型插件 |
| Base URL | `https://your-domain` |
| 模型 | `seedance-2.0-fast`、`seedance-2.5`（`GET /v1/models` 会自动返回） |
| 提交路径 | `POST /v1/videos/generations`（或插件要求的 `POST /v1/videos`） |
| 查询路径 | `GET /v1/videos/{id}`，取文件 `GET /v1/videos/{id}/content` |
| 时长字段 | 插件若把时长写成 `seconds`，本服务同样识别（不会掉回默认 10 秒） |
| Ark 任务式插件 | 用 3.7 的四个前缀之一 |

---

## 7. 参考图输入规范

支持字段（任选，可同时给，服务端会去重合并）：`reference_images[]`、`image_url`、`image`、`input_image`、`input_images`；另外会对请求体做深度扫描，自动识别 JSON 里出现的图片 URL。

| 约束 | 值 |
|---|---|
| 最多张数 | 全局默认 30（`DOLA_REFERENCE_IMAGE_MAX_COUNT`）。豆包 `doubao-seedance-2.0-fast` 另限 9 张，取较小值 |
| 单张大小 | ≤ 20 MB（`DOLA_REFERENCE_IMAGE_MAX_BYTES`） |
| 形式 | `http(s)://` 公网 URL，或 `data:image/...;base64,...` |
| 禁止 | 内网/环回/保留地址、URL 里带用户名密码、非图片内容 |
| 超时 | 拉取 60 秒（`DOLA_REFERENCE_DOWNLOAD_TIMEOUT`） |
| DNS 解析 | 解析失败后最多重试 2 次，分别等待 0.2 秒、0.5 秒。仅重试域名解析，不重新提交生成任务 |

提交校验和后台下载各自按域名复用本批已校验的公网地址。下载时会重新解析，直连使用本次校验结果。每条 URL 和重定向目标仍单独检查，内网或保留地址直接拒绝。

提交时参考图校验失败返回 `422`，原因见 `detail`。已建单的视频任务如果在准备参考图时失败，任务状态为 `failed`，具体原因可在管理面板查看。

---

## 8. FAQ

**Q：`video_url` 会过期吗？**
不会。地址由 `DOLA_PUBLIC_BASE` 拼接：服务端下载交付时是 `/videos/xxx.mp4`，直链交付时是 `/v/<任务ID>.mp4`，后者每次访问都会换成刷新后的上游直链。任务记录按 `DOLA_TASK_RETENTION_DAYS`（默认 14 天）保留，管理端删除任务时文件一并删除。

**Q：为什么提交后一直是 `queued`？**
`queued` 表示还没分到空闲账号或并发名额。账号每日额度有限，任务会排队；只要 `progress.position` 在减少就是正常的。携带密钥查看 `GET /health` 的 `queue` 观察积压。

**Q：为什么同样的请求有时 429？**
三种情况：号池当天额度全用尽、号池积分不足、队列满。前两种等 UTC 0 点（北京时间 8 点）恢复或加号；第三种过一会儿重试。文案会明确告诉你是哪一种。

**Q：能不能指定用哪个账号出片？**
调用接口不能。账号选择由号池内部按健康度/额度/代理隔离自动调度（管理端有 `route` 预览接口）。

**Q：30 秒有什么额外注意？**
dola 自 2026-10-12 起对 30 秒请求回「只支持 4～15 秒，按 15 秒生成」，但实际仍按 30 秒出片（2026-10-14 实测 4 单都是 30.08 秒）。服务端按 `DOLA_30S_MODE` 处理：默认 `reject`，提交时直接返回
`422 dola 自 2026-10-12 起单条视频最长 15 秒，30 秒无法直接生成…`；运维开启 `pair` 后，30 秒先原样请求一次（dola 回执常说「按 15 秒」，实测多数出满 30 秒，只扣 2 点），落地 ≥27 秒直接交付；只出了半截才补一次「后半段」并在服务端拼接（共 4 点）；dola 反问「是否按 15 秒生成」时服务端在同一会话回「确认生成」；成片不到 13 秒则失败（`PairSegmentShortError`，不换号重试）；号池里没有剩余 ≥2 点的 Cookie 号时立即失败。耗时约等于 dola 报的排队时间（常为 1 小时左右；需要补后半段时再加一轮），补段拼接时两段之间可能有接缝。

**Q：任务失败会退额度吗？**
账号侧的每日点数是按"实际出片成功"记账的，按**模型 + 时长**计（见上方 2.1 的表与 `config.DURATION_COSTS`；认不出的模型一律按 3 点计），失败重试会换号；但 **API Key 的 `daily_limit` 是按下发任务数计**的（`store.create` 时即计数，与结果无关），所以别用同一个 Key 反复试错。

**Q：能不能出 4～30 秒里任意时长？**
默认不行：只认原生档位 `5/10/15/30`（`DOLA_NATIVE_DURATION_MAX=0`）。要放开就把 `DOLA_NATIVE_DURATION_MAX` 设成 15 / 20 / 30 —— 非原生时长**只能走 `seedance-2.5`**，且**原生档位永远放行**（把上限设成 15 也不会把 30 秒夹成 15 秒）。上游对号池回的话术是「4到15秒 / 超出了单条生成范围」，所以建议一档一档试；出问题把变量改回 `0` 即可，不用回滚代码。

**Q：Key 从哪来？**
管理面板 →「API 密钥」创建，可设每日额度、并发、允许时长和过期时间；也可以加到 `DOLA_API_KEYS` 环境变量里（这类 Key 不受限，慎用）。

---

## 附录 A：管理接口一览

管理接口供管理面板使用，不在 `/docs` 中列出。

所有路径都需要 `X-Admin-Key: <SESSION_TOKEN>`（除 `/api/admin/login`）。

### A.1 登录与管理员

| 方法 | 路径 | 用途 |
|---|---|---|
| POST | `/api/admin/login` | 登录取令牌 |
| GET | `/api/admin/me` | 当前用户名、角色和员工权限 |
| GET | `/api/admin/users` | 主管理员查看登录用户，子管理员仅查看本人 |
| POST | `/api/admin/users` | 主管理员创建登录用户，员工传 `role=employee` 和可选的 `permissions` |
| PATCH | `/api/admin/users/{username}` | 主管理员可修改用户名、密码、启停状态或员工权限。子管理员只能修改本人密码。员工调用返回 403 |
| DELETE | `/api/admin/users/{username}` | 主管理员删除登录用户，不能删除主管理员 |

#### 员工接口

员工只能处理本人添加的豆包账号，不能调用常规后台管理接口。`permissions` 是完整的开关集合，`view` 和 `verify` 默认开启，`add`、`edit`、`delete` 默认关闭。所有操作均要求 `view`。权限变更后重新检查正在进行的登录。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/admin/employee/accounts` | 返回本人的账号、进行中的登录任务及权限 |
| PATCH | `/api/admin/employee/accounts/{name}` | 要求 `edit`，提交 `name` 和 `note` |
| DELETE | `/api/admin/employee/accounts/{name}` | 要求 `delete`，提交与路径一致的 `confirm_name` |
| POST | `/api/admin/employee/accounts/{name}/verify` | 要求 `verify`，返回的 `verified` 为真、假或无法确认时的 `null` |
| POST | `/api/admin/employee/login` | 要求 `add`。提交 `name` 和 `method`（`phone` 或 `qr`），手机号方式还要提交 `phone` 和本人确认的 `terms_accepted`。重登原账号传 `relogin=true`，改为要求 `verify`。受理返回 202 和 `job_id`，无空位返回 409 |
| GET | `/api/admin/employee/login/{job_id}` | 仅本人按对应权限读取进度、二维码或验证要求 |
| POST | `/api/admin/employee/login/{job_id}` | 提交 `action`，取消用 `cancel`，刷新二维码用 `refresh`，回答验证用 `answer` 并传 `challenge_id` 和 `code` |

### A.2 账号管理

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/admin/accounts` | 账号列表（状态、额度、绑定代理、出口 IP） |
| POST | `/api/admin/accounts` | 新增账号（`202` 异步；带 `cookies` 即 cookie 导入，`cookie_skip_verify` 控制是否在线校验） |
| PATCH | `/api/admin/accounts/{name}` | 改备注/调度开关等 |
| DELETE | `/api/admin/accounts/{name}` | 删除账号 |
| POST | `/api/admin/accounts/{name}/verify` | 验证登录态（cookie 号走纯 API 探活，需服务器装 Node.js） |
| POST | `/api/admin/accounts/batch-verify` | 批量验证（返回 `job_id`） |
| GET | `/api/admin/batch/{job_id}` | 批量任务进度 |
| POST | `/api/admin/accounts/{name}/test-generate` | 用指定账号跑一条真实出片；可带 `reference_images`（URL 或 data: URL，规则同客户任务，测试结束即删除）及仅用于 Dola 隔离诊断的 `browser_runtime: "cloak"`（见下文） |
| GET | `/api/admin/test-gen/{task_id}` | 测试出片进度 |
| POST | `/api/admin/accounts/import-cookies` | 多行 Cookie 头文本批量导入（按 `sessionid` 去重，自动命名 `accN`） |
| POST | `/api/admin/accounts/import-accounts` | 多行「邮箱/密码/TOTP」批量登录导入 |
| POST | `/api/admin/accounts/reset-quotas` | 重置全部账号当日额度 |
| POST | `/api/admin/accounts/{name}/prefer` | 设优先账号 |
| POST | `/api/admin/accounts/{name}/weight` | 设调度权重 |
| GET | `/api/admin/jobs` | 进行中的加号任务 |
| GET | `/api/admin/route` | 预览下一个任务会落到哪个账号/出口 |

测试生成默认不改变普通 Patchright 路径，也不改变原有的自动重试规则。要区分「普通浏览器首次提交」与「隔离浏览器首次提交」，可显式传 `browser_runtime: "cloak"`：仅适用于非豆包（Dola）固定账号的 `chat` 普通模式、非 30 秒且本次不带 `reference_images`；不符合时在启动浏览器前返回 `422`。该选项独立于 `DOLA_CLOAK_RETRY`，只执行本次提交，不切换账号、不使用自动重试或工作模式，也不修改账号绑定。提交阶段抛错时尽量保存服务器本地页面截图（文件名净化，截图可能含页面内容，日志与任务记录只写文件名）；失败仍如实回报，不自动重发。不传该字段即保持旧行为。面板「测试生成」对非豆包账号提供同名复选框，默认关闭，勾选后自动切为普通模式。

#### 豆包 Fast 多图对照（管理员可选）

仅 `POST /api/admin/accounts/{name}/test-generate` 提供。省略 `doubao_strategy` 或传 `default` 时关闭，无需提供 `trial_id`。每次选择以下一组，需要豆包普通账号、`model=doubao-seedance-2.0-fast`、`execution_mode=chat`、`video_count=1`、4～15 整秒、指定画幅、非空分镜和2～9 张不同的 `reference_images`（公网 URL 或 data URL，按分镜顺序）。请按真实情况描述素材来源。

| 组 | doubao_strategy | 首轮消息 | 确认 |
|---|---|---|---|
| A | `baseline` | 现有 Fast 首发，图文分条，要求直接生成 | 短句 |
| B | `plan` | 图文分条，先核对方案 | 短句 |
| C | `inline` | 图文同条，先核对方案 | 短句 |
| D | `dialogue` | 普通对话，图文同条，先核对方案 | 短句 |
| D+ | `dialogue_specs` | 同 D | 复述模型、画幅、时长和清晰度 |

每个新测试传唯一的 `trial_id`，格式为 32 位小写十六进制字符串。面板自动生成。返回的任务号为 `test_plan_` 加该值。重复提交同一编号返回 409，请查询原任务。账号有警告时也返回 409，`force` 不能覆盖。组合不合法返回 422。实际下载后发现同内容的不同图源会在首发前终止该任务。每次只启动一项测试，消耗该号真实额度。

各组共用严格的确认规则。仅在原图回显、来源、方案参数及发前复查一致时回复一次。直接受理或已委派时跳过确认，授权、付费额度追问、拒绝和冲突均不代答。确认结果不明时保留原会话核对。服务重启、有会话时只读取回，缺少会话时停止。不能通过通用重试改用另一组。只在平台允许且账号支持普通对话生成时测试 D 和 D+，该入口的可用性需实测。A 仅复用现行首发，后续没有常规流程的催促或纠偏。

管理任务的 `attempt_history` 增加实验组别、版本、输入关联标识、会话时间。尝试中的 `doubao_receipt.trial` 记录首个可识别角色、至多 32 项轮次及角色、确认意图和回执、委派、首次工具状态与原片观察时间。确认回执仅代表聊天请求得到应答。原图集合核验、实际模型和成片规格仍沿用既有校验。`echo_order` 对应用户附件回显，`listed_order` 只比较成片卡明确列出的原图标识顺序。可能为 `same`、`reordered`、`duplicate`、`different` 或 `unknown`，未披露时也可缺失。集合一致不能证明顺序或最终画面正确。

### A.3 代理管理

豆包国内静态代理可通过 PATCH 设置 `auto_assign` 参与员工自动分配。列表返回 `account_count`、`reserved_count`、`remaining_slots` 和 `account_limit`。统一上限由运行参数 `DOUBAO_PROXY_ACCOUNT_LIMIT` 控制，默认每条记录 3 个账号。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/admin/proxies` | 代理列表，含固定编号 `proxy_no`（已换出的旧记录可为空）、展示名 `display_name` 和原始名称 `name`。创建和编辑也返回这些字段。绑定仍使用 `id` |
| POST | `/api/admin/proxies` | 新建（`mode=static` 要 `host/port`；`mode=extract` 可只给 `extract_url` 或 `nodes_text`） |
| PATCH | `/api/admin/proxies/{id}` | 改代理 |
| POST | `/api/admin/proxies/{id}/password` | 已登录管理员显式读取单条代理密码，返回 `{ "password": "..." }`，响应禁止缓存；代理列表不返回密码 |
| DELETE | `/api/admin/proxies/{id}` | 删代理 |
| POST | `/api/admin/proxies/{id}/probe` | 探测代理出口 |
| GET | `/api/admin/proxies/{id}/nodes` | 节点池（节点、存活、出口 IP、过期时间） |
| POST | `/api/admin/proxies/{id}/nodes` | 手工粘贴/追加节点（`text` 一行一个 `host:port:user:pass`） |
| POST | `/api/admin/proxies/{id}/refresh-nodes` | 调提取链接补节点 |
| POST | `/api/admin/proxies/{id}/prune-nodes` | 清理死节点 |
| POST | `/api/admin/proxies/{id}/rotate` | 给该代理下所有号换出口 |
| POST | `/api/admin/accounts/{name}/proxy` | 给账号绑定/解绑代理 |
| POST | `/api/admin/accounts/{name}/rotate-ip` | 给该号换出口 IP |
| POST | `/api/admin/accounts/{name}/probe-ip` | 探测该号当前出口 IP 与归属；忙碌账号返回 `ok:false, skipped:true`，不存在返回 404；不提交视频 |
| POST | `/api/admin/accounts/batch-proxy` | 批量改代理 |
| POST | `/api/admin/accounts/rebalance-proxies` | 自动重分配（一节点一号） |
| POST | `/api/admin/accounts/bind-proxies` | 批量绑定 |

### A.4 客户 API Key

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/admin/keys` | Key 列表 + 今日用量（`today_total/completed/failed/active/queued`） |
| POST | `/api/admin/keys` | 新建 Key（`name`/`daily_limit`/`concurrency_limit`/`allowed_durations`/`expires_at`） |
| PATCH | `/api/admin/keys/{key}` | 改 Key（含启停 `enabled`） |
| DELETE | `/api/admin/keys/{key}` | 删 Key |

### A.5 任务、视频、统计

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/admin/tasks?task_type=video&limit=50` | 按类型取最近任务，`task_type` 可选 `video` 或 `image`，省略时返回混合列表。支持 `q` 搜索历史和尝试记录（含错误码、实测出口 IP），先筛选再限制条数，`limit` 上限 1000 |
| GET | `/api/admin/videos` | 出片列表 |
| DELETE | `/api/admin/videos/{task_id}` | 删任务记录并删本地文件 |
| GET / PATCH | `/api/admin/settings/upscale` | 视频超分设置（fal / 自建开源模型；密钥只回末 4 位） |
| POST | `/api/admin/tasks/{task_id}/upscale` | 对已完成的视频发起超分，见 [UPSCALE.md](UPSCALE.md) |
| GET | `/api/admin/stats` | 总览统计（按账号/按 Key 用量） |
| GET | `/api/admin/stress` | 压测状态 |
| POST | `/api/admin/stress` | 启动压测 |

---

## 附录 B：管理接口补充说明

### 账号 Cookie 导出与初始代理选择

`POST /api/admin/accounts` 的 `name` 须为 1～32 个字符，支持汉字、英文字母、数字、下划线、短横线和中英文括号。例如 `13800000000(工作)` 和 `13800000000（工作）` 是两个不同的账号名。账号名会保存并用于目录和文件名。将它用作路径参数时请按 UTF-8 进行 URL 编码。单账号导出时，含中文的下载文件名通过 `Content-Disposition` 的 `filename*` 传递。

`POST /api/admin/accounts/export-cookies`，请求头 `X-Admin-Key` 使用管理面板登录 token；客户 API Key 不可代替。请求体 `{"names":["acc1","acc2"]}`（1～500 项，去重后导出）。单账号返回 JSON 附件，多账号返回 ZIP，每账号一个 `<name>.json`，另含 `_export/manifest.json` 成功/失败清单。响应带 `Cache-Control: no-store, private`、`X-Exported-Accounts`、`X-Failed-Accounts`。账号不存在返回 404，全部不可导出返回 409；超过 32 MB 返回 409。Cookie 仅来自已保存快照，不是实时有效性检测，不含完整浏览器存储。

`POST /api/admin/accounts` 新增可选 `proxy_id`，选择已有启用代理，在 Google 登录或 Cookie 验证前绑定。`POST /api/admin/accounts/import-cookies` 和 `/api/admin/accounts/import-accounts` 新增可选 `proxy_ids` 数组，去重后轮流分配给非重复的新账号。无选择时保持原行为；不存在/停用的代理在受理时拒绝，执行前也会复核。

### 豆包手机号登录

管理接口使用 `X-Admin-Key` 管理员会话。单个账号添加窗口默认选择「豆包 → 手机号登录」，协议默认勾选。直接调用接口时须指定登录方式和协议确认，旧客户端的默认行为不变。

1. 向 `POST /api/admin/accounts` 提交 `name`、`site: "doubao"`、`login_method: "phone"`、字符串 `phone`（中国大陆 11 位手机号，可带 `+86`）及布尔值 `terms_accepted: true`。本人同意豆包用户协议、隐私政策和账号服务须知后才可申请短信。可选 `proxy_id` 须为国内静态代理。不接受密码、Cookie 或跳过验证。HTTP 202 表示已排队，短信是否送达以手机为准。
2. 轮询 `GET /api/admin/jobs`。当该账号出现 `challenge.kind: "code"`，将 `challenge.id` 作为 `challenge_id`，连同字符串 `code` 提交至 `POST /api/admin/jobs/{name}/login-answer`。保留前导零。`challenge.code_length` 缺省时为 6，值为 `null` 时以短信中的 4 至 6 位数字为准。过期、重复或不匹配的回答返回 409。
3. 继续查询任务直到结束。官网登录成功后，按豆包扫码登录的方式保存登录态并在线验证，账号来源为 `cookie`，登录环境记录为 `phone`。若 `verified` 为 `false`，请到账号列表重新验证。`phone` 和验证码字段不写入任务记录或凭据库。主动填入 `name` 的手机号会随账号名保存。

手机号任务的 202 响应含独立 `job_id`。管理员和员工默认共用 32 个并发窗口，超出的任务按顺序等待空位，排队期间不会发短信。同一手机号在登录或排队中重复申请返回 409。`GET /api/admin/jobs` 的 `phone_concurrency` 为当前并发上限（0 表示不限），各手机号任务提供 `job_id` 和 `phone_tail`（末四位）以便核对。不同账号可按任意顺序提交各自的验证码。

登录窗口初始等待上限为 5 分钟。短信登录返回 `2046` 且原窗口出现新设备扫码验证时，从识别到验证组件起另计 5 分钟。管理员和有权限的对应员工通过原进度接口读取 `phone_mfa`（`loading`、`scan`、`expired`、`scanned`、`checking`）及 `mfa_expires_at`（本轮验证截止时间，Unix 秒）。仅在 `scan` 时展示本任务的 `qr_image`（PNG data URL），其他状态立即撤下。图片不能缓存、转发或写入日志。官网码失效时仅使用验证组件内的刷新按钮，不延长期限。此时无需再次提交答案或调用普通扫码登录的刷新接口。原窗口取得登录态后自动继续验证和保存。

任务可取消时调用 `POST /api/admin/jobs/{name}/login-cancel?job_id={job_id}`。携带任务 ID 可避免误取消同名新任务，ID 不匹配返回 409。旧客户端仍可省略该参数。系统不会自动重发短信，失败后需重新添加。

### Apple 登录

`POST /api/admin/accounts` 可传 `login_method: "apple"`，同时提供 `name`、`email`（Apple 账号，可为电话号码）、`password` 和 `proxy_id`。账号来源记为 `apple`；密码和验证码不保存，登录期间不会发送生成请求。成功后才将独立资料目录加入号池。

通过 `GET /api/admin/jobs` 读取进度。需要操作时，任务的 `challenge` 包含 `id`、`kind`（`code` 或 `continue`）、`expires_at`。调用 `POST /api/admin/jobs/{name}/apple-answer`，传 `challenge_id`；`code` 类型同时传六位数字 `code`，`continue` 类型确认 Apple 当前的邮箱共享设置。过期、重复或不匹配的回答返回 409。

`POST /api/admin/jobs/{name}/apple-cancel` 取消登录并等待浏览器关闭、临时目录清理。上述接口均要求 `X-Admin-Key` 管理员会话。总等待时间为 10 分钟；失败后重新填写密码登录，现有 Google 凭据重试接口不适用于 Apple 账号。

### 工作模式超时恢复

Dola 2.0 的 15 秒和两段拼接的 30 秒任务支持浏览器只读取回。`recover_state` 为 `watching` 时仍在检查原会话，迟到出片后任务转为 `completed`，`recover_state` 为 `recovered`，并记录 `recovered_at`。明确结束或观察到期时为 `gave_up`；已交付任务完成迟到分段额度核对后为 `checked`。`DOLA_RECOVER_INTERVAL_SECONDS` 默认 120，`DOLA_RECOVER_TIMEOUT_SECONDS` 默认 10800，后者设为 0 可关闭后台取回。

工作模式 30 秒任务的第二段发送后超时最多额外换号一次，第一段不会重做。两次第二段会话都可能实际使用各自账号的 7 天额度。迟到片段取回后先完成拼接再交付，已交付视频的链接保持不变。第一段迟到时，继续完成原订单所需的第二段。客户收到超时失败且 `recover_state=watching` 时，可继续查询该任务的最终结果。

账号列表新增 `duplicate_of`：同站点、同邮箱的历史重复项返回自动调度所使用的账号名；空字符串表示该记录可独立参与调度。此字段只影响自动派单，管理面板的验证、导出和删除仍可操作原记录。

### AI 对话判断

新加入的豆包账号默认自动开启「素材合规承诺」（`DOUBAO_AUTO_PORTRAIT_AUTH=1`）。手机号登录、扫码、单个和批量 Cookie 导入共用此设置。跳过验证的导入保持离线，等登录验证或探测通过后再处理。系统仅在豆包明确返回关闭时写入，并回读确认。若无法确认，下次验证或探测时重试，不影响登录状态。初始化完成后，手动关闭不会触发自动重开。可在加入账号前设为 `0` 停用此功能，已有承诺不受影响。

豆包普通聊天视频任务带有参考图，且携带 AI 人物来源说明或提示词明确要求人物、五官、肖像等参考时，系统在派单前实时读取账号的「素材合规承诺」。状态为关闭或无法核实时跳过该账号，不占生成尝试。没有符合条件的可用账号时，管理员可在任务列表查看具体原因。固定账号和自动调度都会在上传前复查。账号持有人可在豆包「设置 → 内容生成与产物设置」中核对。单次素材授权确认卡与账号设置独立。即使预检通过，上游仍可能拒绝素材，收到明确合规拒绝后停止，不自动换号或重提。

豆包普通聊天模式的 `doubao-seedance-2.0-fast` 默认直接提交视频。请求的模型和方案文字不能证明实际使用的模型。普通直提和原会话取回时，上游没披露实际模型就留空，不因此阻止交付。若明确用了其他模型或模型证据冲突，保留已取到的原片并返回 `failed`，不自动补做。显式对照测试仍要求核实模型。仅直链模式仍遵守原有来源和水印限制。

Fast 直提时，若创作助手询问参数、原会话已回显“确认生成”、随后只有普通助手的文字回复，后台会只读复查原会话，期间 `failure_stage=recovering`。从确认回显起默认保留 90 秒（`DOUBAO_HANDOFF_SECONDS`），到期后的轮询仍未见视频工具、用量、委派或成片时，返回 `acceptance_unconfirmed`。设为 0 时停用该计时器，仍受取回总时限约束。请继续查询原任务，避免重复提交。

带参考图的豆包 Fast 聊天任务优先请求视频创作智能体按上传顺序使用全部原图进行图生视频。上游选择具体工具，当前接口不支持强制指定。发现缺图、多图、替换、联网搜图或改用文生视频时，保留已取回的原片，任务标为 `failed`，不重提。无参考图任务不要求图片凭据。

确认前会核对上传回显、参考图编号和明确的选图要求。张数需要有参考素材或选图动作作为依据。“图3三洋巷尾”指第 3 张图，台词中单独说的“再来五张”不算参考图数量。若上传七张却明确提出“使用三张参考图”，仍会停止确认，不自动重提。管理员任务列表、尝试记录及账号历史用“本地参考图校验”标注这类拦截，新任务附具体原因。旧记录保留原始错误和任务状态。上游明确报告无法读取参考图时仍按上游错误展示。

画幅校验按比例字段、输出规格和改参指令判断。分镜中的钟点、道具进度、镜头运动方向不能代替画幅声明。即使正文已声明正确参数，后文明确要求改画幅、改时长、换图或少用图也会阻止自动确认。结构化回显、确认前二次读取和成片回执仍分别核验。

豆包 Fast 成片通过常规交付检查后立即返回。程序使用当前会话已有的回执比对原图，不等待或补查逐图明细。首次生成和后台取回适用同一规则。

`GET /v1/videos/{task_id}` 的 `reference_binding` 为 `verified` 时表示逐图标识完整匹配，为 `unknown` 时表示无法确认全部绑定。后者不影响 `completed` 状态和视频地址，也不代表已证明全部原图都用于画面。明确的搜图、换图、缺图等冲突仍按交付校验失败处理。

管理员任务列表 `GET /api/admin/tasks` 的 `doubao_receipt` 与每次 `attempt_history` 内的同名字段记录智能体 `agent`、视频工具 `tool`、实际模型 `model`、是否后台委派 `delegated`、是否见到成片 `has_video`，以及原图数量 `expected` 和匹配数量 `matched`。空值表示缺少回执。绑定状态 `binding` 分为 `none`（无图）、`pending`（未见成片）、`verified`（完整绑定）、`unknown`（待核验）、`mismatch`（不匹配）、`search`（搜图）。不在这些字段返回原图地址或下载链接。

`doubao_route_stats` 统计最近 200 个已结束且不在取回中的带图 Fast 聊天任务。回执样本数只计有参考图回执的尝试。只有最后一次尝试可以继承交付结果或任务级限流原因。`verified_creator` 表示视频创作智能体使用 `image_to_video`、Fast 模型和原图绑定均核验通过且已交付的次数。`handoff_misses` 只计多图未接管，方案校验失败、明确审核拒绝和工具失败不当作未接管。

豆包的 `used_today` 按近 24 小时记账，Dola 仍按配置的额度日统计。豆包明确报额度耗尽时，按上游给出的时间恢复。若未提供时间，本地从原拒绝起暂停 24 小时，后台重复读到相同拒绝不会延长暂停。

自动派单先检查账号资格、互斥、限额和冷却。豆包账号达到本地出片上限（`DOUBAO_DAILY_LIMIT`，默认近 24 小时 3 条）即不再接新单。Fast 普通聊天保留置顶和权重。同优先级的多图任务按最近 3 次有结果的多图尝试分档（`recent_outcomes`）。核验原图后交付（`recent_delivered`）且交付数不低于未接管数的账号优先，其次是中性账号，再次是未接管多于核验交付的账号。最近一次核验交付后仍有限流记录的账号排在最后。上游首发限流即使没有会话也计入 `recent_limits`，不虚增回执或未接管数。各档优先选择近 24 小时用量较少的账号，同用量再按近期创作智能体核验交付减去未接管和限流次数排序。单图在用量相同时按历史得分 `(verified_creator - (samples - delivered)) / (samples + 2)` 降序排列。固定账号、无图和工作模式不使用上述历史分档。

豆包账号收到明确的上游限流（如 `710022002`、`710022004`、提交 HTTP 429）后进入异常组。`abnormal_until` 为下一次每日重置时间，默认北京时间 08:00，`abnormal_reason` 显示恢复时刻。同一上游用户的其他登录入口同步停调。到期自动解除本次暂停，不改变调度开关、风控和独立的额度限制。旧版已标记 `throttle_review=true` 的账号保留原复核要求。限流暂停期间请求手动恢复返回 409。

#### 豆包 Fast 多图普通对话（D+ v3）

豆包 Fast 的 9 张上限适用于 OpenAI 兼容接口、Ark 兼容接口、管理员测试及重新提交，涵盖 auto、chat 和 work 模式。超限在入队前返回 422，不截断原图。已提交的历史任务仍可查询和取回。

正式视频接口默认在首轮直接提交视频请求，Comic 无需新增参数。普通生成确认沿用原会话，无需 AI 先审核方案或让豆包逐图列出用途。仍会核验原图绑定。未启用对照时，下面的 D+ 阶段和确认流程不适用于新任务。

显式开启 D+ v3 后，适用范围为 `doubao-seedance-2.0-fast`、2～9 张不同的原图、单条视频、4～15 整秒、720p 或未指定分辨率，且明确画幅为 `16:9`、`9:16`、`1:1`、`4:3`、`3:4` 或 `21:9`。传 `execution_mode=chat` 可限定普通号。默认 `auto` 按实际账号决定，派到工作号仍走工作模式。按分镜顺序传 `reference_images`，空项和重复地址会被拒绝。普通对话还会在上传前检查原图内容是否重复。

用原任务号查询 `GET /v1/videos/{task_id}`。派到普通号并进入 D+ 后返回 `execution_mode="chat"`、`doubao_strategy="dialogue_specs"`、`strategy_version=3`。尚未派号或其他路径的后两个字段为空。服务启动时读取 `DOLA_DOUBAO_FAST_DPLUS`，默认关闭。设为 `1` 并重启才会为符合条件的新任务启用 D+。已入队任务保留原策略。

查询接口和管理员列表的可选字段 `execution_stage` 表示同一次 D+ 尝试已经观察到的最高阶段。旧任务没有相应凭据时可以为空，允许跳过中间阶段。请同时读取 `status`、`failure_stage` 和 `reference_binding`。

| execution_stage | 含义 |
|---|---|
| `conversation` / `plan_verified` | 取得会话 / 生成方案通过文字核对 |
| `confirmation_pending` / `acknowledged` | 已记录确认意图 / 同一会话收到确认回执，仍未观察到视频执行 |
| `awaiting_confirmation` | 原会话仍在等待确认，尚无视频执行凭据，查看 `failure_hint`，勿重提 |
| `execution_notice` / `delegated` | 有执行提示或用量 / 观察到后台委派，均不能单独证明视频工具成功 |
| `tool_seen` / `executing` | 有工具记录（包括失败） / 观察到执行信号 |
| `video_received` / `delivered` | 拿到成片凭据 / 成片通过交付校验 |

首轮按顺序向豆包发送全部原图和分镜。D+ v3 支持简短确认。明确沿用原参数时允许省略模型、时长和画幅。省略清晰度时按首发及固定确认中的 720p 处理。明确按上传顺序使用全部原图时，无需逐图复述用途。若列出图号，仍核对数量和顺序。上传回显和生成结果的原图绑定校验保持不变。

收到完整的文字提案后，服务先核验来源、规格、上传回显和安全条件，再由「设置 → AI 代答」配置的模型核对启动意图、用图与额外操作。两种处理顺序均需 AI 通过。审核输入为规格、原图索引（没有完整索引时使用原请求文字）和方案文字，不传图片。AI 只给结构化裁决。程序重读原会话并核对未变后，记录意图并发送一次固定确认。

管理员可查看 `doubao_receipt.trial` 的 `first_review_at`、`first_verdict`、`first_issue_images` 和 `review.reason`。代答关闭、超时、输出不符合约定或无法确认时，任务停在 `plan_blocked`。审核接口的 HTTP 429 记为 `ai_limited`，按 Retry-After 让本进程的首轮与追问审核共同暂停（未指定时 60 秒），不计入豆包账号限流。

已执行、已委派或发现授权、拒绝、参数冲突时不代答。D+ v3 的生成费用、额度和扣减说明不阻止确认，可能使用付费额度。单独或夹在方案中的付费额度追问不代答。独立支付、开通订阅和转账操作不属于生成确认。确认应答仅表示上游收到回复。首发和确认前分别记录发送意图，进入 D+ 后不自动换号或切回旧流程。超时且能定位原账号和会话时按后台取回配置只读续查。发送结果不明且缺少会话时停止。请保留原任务号，避免重新 POST 产生另一条计费任务。

正式 D+ v3 任务遇到创作助手在同一会话再次追问时，使用「设置 → AI 代答」的当前模型核对已确认的首轮方案、追问和请求规格。两种处理顺序均使用语义判断。追问可按内容分组或合并图号范围，服务按原会话上传回显核实文件顺序，AI 逐图核对用途。模型必须确认仍在等待启动同一条视频，原图用途和顺序、模型、时长、比例及 720p 一致，且没有其他操作。服务不发送 AI 撰写的文本。若代答关闭、接口异常、答案无效或语义不明，不补发确认。

发送前重读原会话，必须核实账号、分区、原图、首轮方案、首次确认回显和追问均未变化，且无工具、执行或委派凭据。原子记录意图后只回复一次「确认生成」，不重发分镜、图片或新请求。发送结果不明、第三次追问、后台取回或服务重启后均只读续查。

确认送达后，默认先等 90 秒接管凭据（`DOUBAO_HANDOFF_SECONDS`，设为 0 关闭该计时器）。有视频执行提示、用量、委派、工具或成片时不适用此时限，受理后按出片时限和上游预计等待计时。未观察到接管且启用后台取回时，释放前台名额并保留原会话；查询仍为 `status=failed`、`failure_stage=recovering`、`progress.state=running`，请继续查询同一任务。面板把未解决的再次追问显示为“等待确认”，其余显示为“后台取回”。取回成功后转为完成。未接管时不展示普通出片倒计时。

v3 用一条普通对话消息发送原图、原分镜和单列的生成参数，请豆包简要列出生成参数和逐图用途，每张图只列一次，省略表格和分镜复述。豆包明确表示已开始生成时，只在原会话等待工具或成片。需要确认时，服务在原会话复述模型、画幅、时长和 720p，不重复发送图片。

对创作助手返回的 `710082041`，v3 只接受主会话内已完成的纯文字清单。已知的空展示字段可随文字一起返回。支持“是否开始生成视频？”等明确询问。若上文明确承诺按参考图生成本次视频，也可识别末句“请确认以上参数是否无误”。模型、时长、画幅、720p 与全部原图仍须符合要求。升级前已入队的 v2 任务仍使用 v2 的判断和版本号。

若回复在正文和逐图用途表中分别列出了图号，服务会分别检查两份清单，每份都必须按原顺序完整列出所有图号。用途表中明确要求换图、跳过或舍弃某张图时，服务停止确认。确认前仍会复查实际附件及顺序，并用原始回复核对是否有变化。

检查清单时会区分视频总时长、分镜表的镜头时间段和等待预估。表格内外仍检查授权、验证、降档、改参和换图等提示。按钮、未知字段及无法核实的卡片均不代答。

通用任务助手和普通助手的清单须分行列出模型、时长、比例和清晰度，并按上传顺序逐图说明用途，最后明确询问是否开始生成视频。图号可带名称，支持“图1：锁定人物造型”“图2（街道）：锁定街景；用于远景镜头。”和“图3：手机外观参考”等写法。收图声明中的张数必须一致。“视频生成消耗较高”可以和启动询问在同一句中，独立的素材授权请求仍会阻止确认。“镜头1/2/3出镜”按镜头编号检查。通用任务助手可附带已核实的耗时及固定的技能查阅展示。出现其他交互内容时停止确认。

逐图行先核对图号和锁定对象，再区分画面说明与执行指令。单件道具数量、避免多视图并排、人物外观、声线或镜头中道具的状态变化可以作为画面说明。改模型、少用图、改规格、附加操作或授权仍阻止确认。逐图行无法核实时，管理面板会显示具体图号。二次读链仍比较完整原始回复和全部原图顺序。

清单核验失败时，管理员可在任务列表查看缺少的参数、逐图用途或启动询问。豆包明确回复因模型准确性问题无法生成时，管理面板显示“上游拒绝生成”和脱敏后的回复，不据此判定内容违规，不自动重发。

独立的图号行已写明锁定对象时，“锁定白色羽毛的形态，仅作为羽毛特效参考”表示限定该图的视觉用途。仅作示例、弃图或换图等条件仍会阻止确认。复查时仍逐字核对原回复。

启用后台取回时，若连续两次读到与本次确认匹配的普通助手能力限制或仅口头承诺启动生成，且未见委派、执行、用量或成片，服务会结束前台等待，转到后台只读查询。普通助手持续只回显旧方案或本次确认时，除上面的接管计时器外，超过 `DOLA_NO_ACK_SECONDS`（默认 300 秒，须大于 0）再连续两次核实相同回显，也会转入只读取回。后台仍使用原账号和原会话，取回中为 `failure_stage=recovering`。不要重复 POST。关闭后台取回或已有执行证据时，仍按原出片时限等待。后台查到明确拒绝时，回执会记录拒绝类别，派单统计不再把这次等待算作未接管。

收到确认回执后，如果普通助手仍明确要求提供视频提示词，服务会核对本次确认原文并在原会话再读一次。两次读到同一条已完成的追问且没有委派、执行、用量或成片证据时，任务以“需要补充信息”结束，不再发送分镜或重复确认。后台取回也执行相同核对。

管理员可在任务列表的 `doubao_receipt.trial.review` 查看本次核对的分类、原因和脱敏文字。`display` 标记文字、耗时、耗时和技能查阅、按钮或其他内容，分别为 `text`、`elapsed`、`elapsed_skill`、`button`、`other`。经识别的敏感行会隐藏，超过 12000 字时保留首尾各 6000 字并标注省略。只记录判断时的文字和分类，不保存按钮或技能内容。历史截断回执无法补齐。

`GET /api/admin/tasks` 的 `doubao_dplus_stats` 按版本统计最近 200 个已结束的正式 D+ 聊天任务，排除取回中及管理员对照任务。每条正式 D+ 聊天记录的同名字段显示同一范围内该账号的统计。只统计可匹配的末次尝试，首发受限也计入尝试提交。各阶段独立计数，提交和确认以已写入发送意图为准，确认回执需匹配同一会话。接管指见到创作助手或后台委派。出片指见到成片回执，交付指已完成且校验通过。交付率的分母为尝试提交数。统计不参与派号，不代表账号当前有额度或可用。

豆包 Fast 普通助手未交接视频创作时，自动调度对该账号冷却 120 秒。后台取回会复查普通回复或无明确错误码的委派工具失败，回执变化时继续只读核对。首发或确认收到明确限流后停止本次提交，不换号重发。登录探测通过不会提前解除豆包限流。已有会话保留原标识。

`GET /v1/videos/{task_id}` 与管理员任务列表为失败的 Fast 聊天视频提供可选 `failure_stage`，原有 `status` 和 `reference_binding` 语义不变。证据不足或不适用时为空。

查询接口将下表中的明确失败阶段（`rate_limited`、`upstream_refused`、`plan_blocked`、`pre_submission`、`quota_exhausted`、`generation_failed`）统一返回为 `generation_failed`。版权限制和内容审核未通过时，`failure_hint` 提供与 `error` 一致的固定建议。仍在核对、取回或交付的阶段保留原标识和等待指引。下表列出管理员可以查看的内部阶段。

| failure_stage | 含义 |
| --- | --- |
| `recovering` | 仍在后台核对原会话，请等待 |
| `rate_limited` | 上游明确限流 |
| `upstream_refused` | 视频工具启动前收到明确的首轮拒绝 |
| `plan_blocked` | 本地无法安全确认生成方案，未发送对应确认。旧记录如同时带有内容审核和创作参数未确认标签，仅在同次回执证实本地敏感信息拦截且未发确认时按此归类 |
| `pre_submission` | 准备阶段失败，尚未记录生成请求的发送意图 |
| `acceptance_unconfirmed` | 尚无视频工具受理凭据，含首次发送或确认后未取得有效回执 |
| `quota_exhausted` | 上游明确拒绝本次生成，当前可用额度已耗尽 |
| `generation_unconfirmed` | 已见工具或执行信号，尚未取得成片，最终结果不明 |
| `generation_failed` | 上游视频工具报告失败 |
| `delivery_incomplete` | 已见成片，取片或交付未完成 |
| `delivery_validation` | 其他交付校验未通过 |

豆包普通视频任务发现后台委派后，只轮询原会话和它关联的子线程。服务重启或超时后台取回沿用同一读取逻辑。已委派的任务不会再自动确认、代答或换号重提。主会话与子线程中的相同成片按视频标识去重，沿用原任务的交付策略和参数校验。

管理面板的「设置 → AI 代答」同时用于豆包、Dola 普通聊天与工作模式的未识别回复。AI 返回受约束的回复、换号、等待或结束判断，程序记录原因与原文；已接单或生成中的会话保持只读，后台取回也不发送代答。AI 判断为内容审核拒绝时直接结束。每会话最多对未知回复判断 3 次，每任务最多因 AI 判断换号 2 次，两段工作模式视频共用此上限；异常暂停默认 30 分钟，保留登录态与额度记录。固定账号「测试生成」只记录暂停与失败，不自动换号。API 客户不需要增加请求字段。

---

## 附录 C：常用环境变量

下表为代码默认值，实际值以部署时的环境变量为准（Docker 部署见 `.env`，systemd 部署见服务的 EnvironmentFile）。

### 服务与对外

| 变量 | 默认值 | 说明 |
|---|---|---|
| `DOLA_PORT` | `8000` | 监听端口，建议只对反向代理开放 |
| `DOLA_PUBLIC_BASE` | `http://127.0.0.1:8000` | `video_url` 的拼接基址，必须是调用方可访问的地址 |
| `DOLA_API_KEYS` | 空 | 环境变量 Key，逗号分隔；**不受额度限制** |
| `DOLA_CORS_ORIGINS` | 空 | 精确列出可信前端来源，逗号分隔，通配符无效 |
| `DOLA_VIDEO_DELIVERY` | `download` | `download` = 服务端下载后交付 `/videos/…`；`link` = 直链优先、失败回退下载；`link_only` = 严格仅直链（仅支持豆包官方直链，禁止下载/中继/转存/超分） |
| `DOLA_DOUBAO_VIDEO_DELIVERY` | 空 | 豆包专属交付策略覆盖：留空继承 `DOLA_VIDEO_DELIVERY`；支持 `download` / `link` / `link_only`（混合号池推荐全局保持 `download`/`link`，仅豆包设 `link_only`） |
| `DOLA_DOUBAO_REQUIRE_UNWATERMARKED` | `1` | 豆包 `link_only` 模式是否强制要求官方返回可验证的无水印凭证；`0` 允许交付水印状态为 `unknown` 的官方直链并诚实标注 |
| `DOLA_DOUBAO_SOURCE_STRATEGY` | `high_bitrate_preferred` | 豆包 `link_only` 视频来源策略：`high_bitrate_preferred` / `official_download_preferred` / `high_bitrate_only` / `official_download_only` |
| `DOLA_DOUBAO_ALLOW_SOURCE_FALLBACK` | `1` | 豆包优先策略下首选源不可用时是否允许回退同一成片的其他合格官方直链（`*_only` 下固定为 `0`） |
| `DOLA_DOUBAO_NATIVE_LINK_ENABLED` | `0` | 可选原生高码率直链来源，默认关闭。仅对 `high_bitrate_preferred` / `high_bitrate_only` 生效，不改写官方下载专用策略。启用后服务端用原账号传输层查询 `video_model.fallback_api`、仅在内存还原地址、经严格来源/水印/账号设置/Range 两字节探活/实际大小校验后交付直链；不去除水印、不下载完整视频、不落盘（探活最多检查前两字节）。上游真实画质与水印须以实际成片核验，不能由配置开关推断 |
| `DOLA_DOUBAO_NATIVE_ALLOW_UNKNOWN` | `0` | 仅原生高码率来源的未知水印证据例外，默认关闭。也可由管理员在交付设置中修改 `doubao_native_allow_unknown` 并持久化回读；仅在 `link_only` 且来源为 `high_bitrate_preferred` / `high_bitrate_only`、原生来源已启用时生效。开启后只允许缺少结构化凭证的 `unknown` 原生直链，交付、`/v/` 取回及临近过期续签使用同一口径，仍如实返回 `watermark_status=unknown`、`unwatermarked=false` 和原因；撤销后不再复用或续签已存的未知原生链。明确带水印、账号无水印设置明确关闭、结构化字段未识别或冲突时继续拒绝，不去除水印，也不放宽官方下载源及其他通道 |
| `DOLA_DOUBAO_NATIVE_LINK_API_HOSTS` | `.doubao.com,.douyinvod.com,.doubaocdn.com,vas-lf-x.snssdk.com` | 原生播放信息接口允许的 HTTPS 443 域名后缀，逗号分隔。末项为实测官方播放信息接口使用的主机，仅放行该主机及其子域；它不属于 CDN 白名单，不要扩大为整个 `snssdk.com` 或加入不受控域名 |
| `DOLA_TASK_RETENTION_DAYS` | `14` | 任务记录保留天数 |

### 并发与队列

| 变量 | 默认值 |
|---|---|
| `DOLA_MAX_CONCURRENCY` | `5`（`0` 表示不限） |
| `DOLA_MAX_PENDING_TASKS` | `100` |
| `DOLA_VIDEO_TIMEOUT` | `300` |
| `DOLA_PURE_TIMEOUT` | `900` |
| `DOLA_TASK_DEADLINE` | `600` |
| `DOLA_WORK_RETRY_SECONDS` | `1800` |

### 号池与额度

| 变量 | 默认值 |
|---|---|
| `DOLA_DAILY_LIMIT` | `4`（每号每日点数） |
| `DOLA_30S_MODE` | 空 = `reject`（30 秒直接拒绝）；`pair` = 两段 15 秒拼接；`native` = 原样提交 |
| `DOLA_ALLOW_30S_PAIR` | `0`（旧变量；未设 `DOLA_30S_MODE` 时 `1` 等同 `pair`） |
| `DOLA_NATIVE_DURATION_MAX` | `0`（关闭任意时长；>0 时才允许非原生时长） |
| `DOLA_LIMIT_RESET_TZ` / `DOLA_LIMIT_RESET_HOUR` | `UTC` / `0` |

### 代理与出口

| 变量 | 默认值 | 说明 |
|---|---|---|
| `DOLA_PROXY` | `http://127.0.0.1:7890` | 账号未绑定代理时使用的默认代理；设为空则用服务器网络 |
| `DOLA_EXTRACT_TIMEOUT` / `DOLA_EXTRACT_NODE_TTL` | `30` / `300` | 动态代理节点提取超时与存活时长 |
| `DOLA_DYNAMIC_ROTATE_MIN_INTERVAL` / `DOLA_DYNAMIC_STICKY_TTL` | `60` / `0` | 换 IP 最小间隔 / session 有效期 |

### 上游协议与浏览器

| 变量 | 默认值 | 说明 |
|---|---|---|
| `DOLA_PURE_API` | `1` | Cookie 账号走纯 API（需要 Node.js） |
| `DOLA_PURE_REGION` / `DOLA_PURE_PC_VERSION` | `JP` / `3.33.11` | 上游区域与客户端版本 |
| `DOLA_HEADLESS` | `1` | 浏览器无头运行 |

### 参考图与存储

| 变量 | 默认值 |
|---|---|
| `DOLA_REFERENCE_IMAGE_MAX_COUNT` | `30` |
| `DOLA_REFERENCE_THUMB_COUNT` | `8`，面板保存值优先。0 关闭，最多 30 张且不超过上传上限。仅影响回看。 |
| `DOLA_REFERENCE_IMAGE_MAX_BYTES` | `20971520`（20 MB） |
| `DOLA_REFERENCE_DOWNLOAD_TIMEOUT` | `60` |
| `DOLA_DEFAULT_REFERENCE_SOURCE` | `ai_generated` |
| `DOLA_DB_PATH` / `DOLA_POOL_DB_PATH` | `tasks.db` / `pool_usage.db` |
| `DOLA_DOWNLOAD_DIR` | `downloads` |

---

## 附录 D：排障顺序

1. 带有效密钥调用 `GET /health` 查看 `pool` 汇总和 `queue` 积压。账号明细仅在管理后台提供。
2. `POST /api/admin/accounts/{name}/probe-ip` → 出口是否为绑定的代理。
3. `POST /api/admin/accounts/{name}/verify` → 登录态；失败时检查服务器是否安装了 Node.js（纯 API 签名依赖）。
4. `GET /api/admin/proxies/{id}/nodes` → 动态代理节点池是否为空、节点是否被判死。

### 中转站视频请求回执

带认证的 JSON 视频提交可加 `Idempotency-Key`（1–128 位英文、数字、下划线、短横线）。
相同 Key 身份、编号和请求内容复用同一任务，不再次入队。参数变化返回 409。
超时仅用原凭据请求 `GET /v1/video-requests/{request_id}`，找回与按任务号查询相同的回执。
404 不证明上游未受理。回执按 API Key 隔离，任务删除后仍保留去重记录。
轮换凭据前须等所有在途任务结束。未传编号的旧客户端保持原行为。
