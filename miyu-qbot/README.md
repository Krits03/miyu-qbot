# miyu-qbot — QQ 官方机器人接入

让 [Miyu](https://github.com/miyu-agent/miyu) 接入 **QQ 开放平台官方机器人（API v2）** 的软件包，带插件系统。

与官方 `im` 包（OneBot v11，个人号 + NapCat）不同，`miyu-qbot` 直接连 QQ 官方机器人网关，使用 `AppID` / `AppSecret` / `Access Token`，无需登录个人 QQ 号。场所编号用 `qbot:` 前缀（`qbot:group:<group_openid>`、`qbot:private:<user_openid>`、`qbot:channel:<channel_id>`），可与 `im` 共存。

## 功能

- **QQ 官方 API v2**：`Access Token` 自动获取与刷新、单聊 / 群聊 / 频道消息收发、被动回复 `msg_id` + `msg_seq` 去重与拆条。
- **两种传输方式**：WebSocket 网关（Hello / Identify / Heartbeat / Resume 自动重连）或 HTTP **Webhook 回调**（Ed25519 验签、`op=13` 回调地址校验、`op=0` 事件 ACK、`op=1` 心跳回包、事件去重）。
- **Miyu 场所会话桥接**：每个 QQ 群 / 私聊对应一个 **新建的 Miyu 聊天会话**（首次来消息时通过 `venue.session` 创建并记录，之后一直沿用同一会话，聊天记录按该会话存储）；可用 `miyu-qbot.session_idle_minutes` 设置空闲多久后开新会话（默认 `0` 表示始终沿用同一个会话、不新开）；重启后通过 `venue.sessions` 恢复映射，会话被删或日志损坏时自动新建一个。消息经 `session.send` 带 `as` / `venue` 交给 AI，订阅 `events` 流，把 `message.assistant` 发回 QQ 并记 `venue.delivered`。
- **富媒体双向收发**：QQ 发来的图片、文件、语音、视频（`attachments`）会下载并通过 `blob.open/write/close` 存成 Miyu blob，作为 `session.send` 的附件交给 AI（≤20 MiB，失败/超限会附说明）；AI 在 QQ 会话里发出去的图片/表情（`tool.result` 的 `sent`）、用 `show` 展示的文件（`file.shown` 效果，≤20 MiB）以及 `qbot_send_media` 会按图片/视频/语音/文件类型自动上传发送到对应 QQ 会话。支持 URL 上传、二进制直传（≤5 MiB）、分片上传（预上传 → PUT 分片 → 分片完成 → 合并），单聊/群聊隔离。
- **插件开发**：把 `.py` 文件放进 `MIYU_CONFIG_DIR/plugins/`，可拦截消息、处理事件、注册 Miyu 工具，支持热重载。
- **扫码授权接入**：手机 QQ 扫码自动获取 `AppID` / `AppSecret`（无需手抄凭据），纯标准库实现 AES-256-GCM 解密与 QR 码生成，凭据以 `0600` 权限存到 `MIYU_CONFIG_DIR/credentials.json`。
- **消息引用回复**：入站解析 QQ 引用消息为 Miyu 的 `venue.reply_to` / `venue.quoted`；AI 在 QQ 群聊/私聊里可调用 `qbot_quote {msg}`，让下一条发出的消息引用指定的那条消息（QQ `message_reference`）。
- 内置工具：`qbot_status`、`qbot_send`、`qbot_send_media`、`qbot_quote`、`qbot_pair`、`qbot_pair_status`、`qbot_reload_plugins`。

## 安装

需要 Python 3.9+（Miyu 不自带 Python）。在 QQ 开放平台（`https://q.qq.com/`）创建机器人，拿到 `AppID` 和 `AppSecret`，并配置 IP 白名单、沙箱或正式环境。

```bash
miyu pkg info ./miyu-qbot
miyu pkg install ./miyu-qbot     # 批准 act_for_external / sessions.drive / events.read / events.write / tools / network
```

安装后在设置页（`miyu-qbot` 的设置）填写：

| 设置 | 说明 |
|---|---|
| `miyu-qbot.app_id` | 机器人 AppID |
| `miyu-qbot.app_secret` | AppSecret（`secret` 类型，密钥存在 `~/.miyu/etc/private/secrets.toml`） |
| `miyu-qbot.env` | `prod`（默认，`https://api.bot.qq.com`）或 `sandbox` |
| `miyu-qbot.intents` | 网关事件订阅位掩码，默认 `1107296259`（`GUILDS \| GUILD_MEMBERS \| GROUP_AND_C2C_EVENT \| PUBLIC_GUILD_MESSAGES`） |
| `miyu-qbot.sandbox` | 是否保持 Miyu 场所会话沙盒，默认 `false` |
| `miyu-qbot.session_idle_minutes` | 同一 QQ 群 / 私聊空闲多少分钟后，下一条消息新建 Miyu 聊天会话；`0`（默认）表示始终沿用同一个会话，不新开 |
| `miyu-qbot.markdown` | `auto`（默认，自动识别 Markdown 语法）/ `always`（全部用原生 Markdown）/ `off`（纯文本）；平台拒绝 Markdown 时自动回退纯文本 |
| `miyu-qbot.allowed` | 可选，`group_openid` / `user_openid` 白名单，逗号分隔，留空不限制 |
| `miyu-qbot.transport` | `websocket`（默认）或 `webhook` |
| `miyu-qbot.webhook_host` | Webhook 监听地址，默认 `0.0.0.0` |
| `miyu-qbot.webhook_port` | Webhook 监听端口，默认 `8080`（QQ 平台只允许 80 / 443 / 8080 / 8443） |
| `miyu-qbot.webhook_path` | 回调路径，默认 `/qbot/webhook` |
| `miyu-qbot.webhook_cert` / `miyu-qbot.webhook_key` | 可选，直接提供 HTTPS 时填 PEM 证书与私钥路径；走反向代理时留空 |

密钥也可以在配置文件里引用密钥文件：

```toml
# ~/.miyu/etc/config.toml
miyu-qbot.app_id = "123456789"
miyu-qbot.app_secret = { secret = "qbot_secret" }
```

设置保存后扩展会推送 `extension.config` 并自动启动网关；也可重启扩展。运行日志在 `~/.miyu/var/log/miyu-qbot/stderr`。

### 扫码授权接入（推荐，免手抄凭据）

不用去开放平台复制 `AppID` / `AppSecret`，用手机 QQ 扫码即可自动绑定机器人：

**方式一：终端命令**

```bash
miyu qbot pair
```

终端会打印二维码和可点击的授权链接；用手机 QQ 扫码并确认后，凭据自动保存到 `MIYU_CONFIG_DIR/credentials.json`，重启/启动扩展即可连接网关。

**方式二：在 Miyu 会话里用工具**

让 AI 调用 `qbot_pair` → 返回二维码 SVG（`data.qr_svg`）与授权链接 → 用 `qbot_pair_status`（可传 `qr: true` 获取二维码、或 `cancel: true` 取消）查询进度。扫码完成后会自动写入凭据并启动网关。

凭据优先级：设置页的 `miyu-qbot.app_id` / `miyu-qbot.app_secret` > `credentials.json`。扫码只取得凭据，IP 白名单、intents 与主动消息等权限仍需在开放平台配置；二维码约 10 分钟有效，过期自动刷新（最多 3 次）。协议基于 QQBot Connector 1.2.0 的 `q.qq.com/lite/create_bind_task` 与 `poll_bind_result`，本地用 32 字节随机 AES-256-GCM 密钥解密 `bot_encrypt_secret`，密钥不出现在日志与二维码中。

**权限提醒**：群里默认只收到 `@机器人` 的消息（`GROUP_AT_MESSAGE_CREATE`）；要接收全量群消息（`GROUP_MESSAGE_CREATE`），需在开放平台开启「接收所有消息」并由群主授权。

## Webhook 回调模式

除了默认的 WebSocket 网关，也支持 QQ 开放平台的 HTTP 回调（Webhook）推送。在设置里把 `miyu-qbot.transport` 改为 `webhook`，重启扩展（或重载核心）：

```toml
miyu-qbot.transport = "webhook"
miyu-qbot.webhook_host = "0.0.0.0"
miyu-qbot.webhook_port = 8080
miyu-qbot.webhook_path = "/qbot/webhook"
```

1. 把回调地址填到 QQ 开放平台「开发设置 → 回调地址」，例如 `https://bot.example.com/qbot/webhook`。平台只允许 `80` / `443` / `8080` / `8443` 端口，且必须是 HTTPS。
2. 两种部署方式任选其一：
   - **反向代理**：Nginx / Caddy 等把 HTTPS 终止后转发到 `http://127.0.0.1:8080/qbot/webhook`（`webhook_cert` / `webhook_key` 留空）；
   - **直接 HTTPS**：`miyu-qbot.webhook_cert`、`miyu-qbot.webhook_key` 填 PEM 证书和私钥路径，扩展用标准库 `ssl` 直接监听 HTTPS。
3. 平台会把回调地址校验请求（`op=13`）发到该地址，扩展返回 `plain_token` 与 Ed25519 签名 `signature`；校验通过后，事件以 `op=0` 推送，扩展处理并回 `{"op":12,"d":0}`。

实现细节（`bin/qbot/webhook.py` + `crypto.py`）：

- **签名校验**：每个请求校验 `X-Signature-Ed25519`（hex）与 `X-Signature-Timestamp`，验签消息为 `timestamp + body`；签名私钥种子由 `AppSecret` 重复填充到 32 字节生成；纯标准库 Ed25519 实现，已通过 RFC 8032 测试向量，签名不匹配 / 被篡改 / 缺头一律返回 `401`。
- **回调校验**：`op=13` → `{"plain_token", "signature"}`，签名为 `Ed25519(event_ts + plain_token)` 的 hex。
- **事件 ACK**：`op=0` 立刻返回 `{"op":12,"d":0}`，事件放进队列由后台线程顺序交给 Miyu 会话桥，不阻塞平台回调；事件 `id` 去重避免平台重投造成重复回复。
- **心跳**：`op=1` 回 `{"op":11,"d":seq}`。
- `qbot_status` 会显示 `transport` 与 `webhook` 监听状态（`running/host/port/path/tls/url`）。

## 富媒体（图片 / 视频 / 语音 / 文件）

`qbot/api.py` 提供完整的 QQ 官方富媒体上传 API，纯标准库实现：

| 方法 | 用途 |
|---|---|
| `upload_url(kind, target, url, file_type)` | URL 上传，平台下载转存 |
| `upload_data(kind, target, bytes, file_name, file_type)` | 二进制直传（base64，≤5 MiB） |
| `upload_chunked(kind, target, bytes, file_name, file_type)` | 分片上传：`upload_prepare` → 预签名 PUT → `upload_part_finish` → `/files` 合并 |
| `upload_media(kind, target, url=..., data=..., file_name=...)` | 统一入口，按大小自动选择直传或分片；`data` 可为原始字节、base64 或本地文件路径 |
| `send_media(kind, target, file_info, msg_id, msg_seq)` | 以 `msg_type=7` 发送富媒体消息 |

`kind` 为 `group` 或 `user`，`target` 为 `group_openid` / `user_openid`。单聊与群聊的上传接口相互隔离，不能跨场景使用 `file_info`。`file_type` 省略时按扩展名或 MIME 推断（1 图片 / 2 视频 / 3 语音 / 4 文件）；超过 5 MiB 自动走分片上传，`force_chunked=True` 可强制分片。`file_info` 有 TTL，过期需重新上传；上传接口超时建议 ≥ 5 秒。

对照 QQ 官方富媒体文档的类型与大小规则：

| file_type | 类型 | QQ 支持的格式 | 软限制 | 硬限制 |
|---|---|---|---|---|
| 1 | 图片 | png / jpg / jpeg / gif / webp / bmp | 20 MB | 200 MB |
| 2 | 视频 | mp4（mov/mkv 等按文件发送） | 30 MB | 200 MB |
| 3 | 语音 | silk / mp3 / wav / ogg（flac 等按文件发送） | 20 MB | 200 MB |
| 4 | 文件 | 任意格式 | 200 MB | 200 MB |

本地数据上传超过软限制时自动降级为 `file_type=4` 文件发送，超过 200 MB 硬限制直接报错（`850032`）；URL 上传由平台按同一规则处理。

**分片并发与重试**（按 `upload_prepare` 返回的 `upload_config`）：

- `concurrency`（默认 1，上限保护 8）：分片 `PUT` 与 `upload_part_finish` 用线程池并发执行，每个分片按实际字节块与 MD5 提交；
- `retry_timeout`（默认 300 秒）与 `retry_delay`（默认 1 秒）：`PUT`、`upload_part_finish` 以及预上传、合并阶段遇到**可重试错误**（网络错误 `12002`、token 网络失败 `100001`、超时/5xx、`850027`、`40093001`）时按 `retry_delay` 间隔重试，直到超过 `retry_timeout` 或达到次数保护；若某分片最终失败，就取消其余尚未开始的分片并抛出错误；
- 参数/格式/超限/配额类错误（`850018`、`850019`、`850031`、`850032`、`40093002`、4xx 等）立即失败不重试；
- 每次重试写运行日志（`retry part N upload (attempt …, error)`）；单分片 PUT 超时至少 30 秒。

内置工具 `qbot_send_media` 示例（给 AI 或本地调用；在 QQ 群聊/私聊会话里 AI 可省略 `target`，默认发到当前会话）：

```text
qbot_send_media(target="qbot:group:<group_openid>", url="https://example.com/a.png")
qbot_send_media(target="qbot:private:<user_openid>", data="/abs/path/report.pdf")
qbot_send_media(data="/abs/path/sticker.webp")   # QQ 会话内，默认发到当前聊天
```

插件里可用 `api.send_media(target, url=..., data=..., file_name=...)` 或 `api.upload("group", target, ...)` 获取 `file_info`。

**AI 媒体自动转发（Miyu → QQ）**：桥订阅会话事件，处理 `tool.result` 中的两类媒体并自动上传发送到对应 QQ 群/私聊：

- `body.sent`（表情包/发图工具的输出，通过 `blob.get` 读取）：图片/表情按图片发送，视频、语音、文件按类型发送，并记 `venue.delivered`（带 `images` 哈希）。
- `body.effects` 里 `kind = "file.shown"` 的展示文件（用 `show` 工具展示的本地图片、PDF 等，直接读本地路径，超过 20 MiB 跳过）：常见图片类型（png/jpeg/gif/webp）按图片发送，其余按视频/文件发送；webp/bmp 等 QQ 拒绝当图片时自动改按文件发送。
- 文件类型按内容/扩展名自动判断（1 图片 / 2 视频 / 3 语音 / 4 文件），PDF、txt、zip、doc 等任意文件以 QQ 文件消息发送。

**QQ 媒体入站（QQ → Miyu）**：用户发来的图片、文件、语音、视频（消息里的 `attachments`）会逐个下载（签名 URL，失败时带 `Authorization: QQBot <token>` 重试），通过 `blob.open` / `blob.write` / `blob.close`（每块 512 KiB）存成 Miyu blob，并作为 `session.send` 的 `attachments`（`{blob, name, media_type}`）附加给 AI；同时 `venue.media` 记录每样附件（成功附加的标 `shown: true`）。纯媒体消息（无文字）的 `text` 为空字符串，不再塞占位文本。

**超过 20 MiB 的附件**：Miyu blob 上限为 20 MiB，超过时（或核心拒绝存 blob 时，例如无法缩小的超大动图）桥会流式下载到**会话工作目录** `incoming/<消息编号>/<文件名>`（上限 200 MiB），并在正文附注该相对路径，AI 可用 `read` / `shell` 等工具直接读取处理；下载失败仍会附注原因，消息不会丢。

## 消息引用回复

Miyu 核心的场所消息本身支持引用字段（`venue.reply_to` / `venue.quoted`），本包按 QQ 官方机器人 API v2 的引用机制实现双向支持：

- **入站（用户引用某条消息）**：从事件 `message_scene.ext` 取 `msg_idx`（这条消息的引用索引）与 `ref_msg_idx`（被引用消息的索引），从 `msg_elements` 取被引用内容（发送者、正文、附件类型），写入 `session.send` 的 `venue.reply_to`（能匹配到已知平台消息编号时用编号，否则用引用索引）与 `venue.quoted {name, text}`；**被引用消息里的图片 / 文件 / 语音 / 视频附件也会下载并按普通附件附加给 AI**（所以引用一张图问「查查」时 AI 能看到那张图）；该消息自己的 `msg_idx` 也会记入引用索引簿，供之后被引用。
- **出站（AI 引用回复）**：提供 `qbot_quote {msg}` 工具（仅 QQ 群聊 / 私聊提供，语义同官方 `im` 插件的 `qq_quote`）——`msg` 为聊天记录里的平台消息编号 `[msg=…]`；调用后**下一条发出的消息**（文本或富媒体）带上 QQ `message_reference: {message_id: <REFIDX>}`，随后自动清除；`turn.ended` 时未使用的引用也会清除。群聊回复在没有显式 `qbot_quote` 时，会像官方 im 一样默认自动引用触发本轮的那条消息（每轮一次）；私聊默认不自动引用。机器人发出的消息编号与 `ext_info.ref_idx` 也会记入索引簿，所以 AI 既能引用用户消息，也能引用自己发过的消息。
- **引用索引簿**：按 QQ 场所保存最近 500 条 `消息编号 → REFIDX` 映射，持久化在 `$MIYU_STATE_DIR/quotes.json`，重启后仍可引用旧消息。
- **与其他插件隔离**：工具统一 `qbot_` 前缀（官方 im 插件是 `qq_` / `tg_` 等），平台前缀 `qbot:` 不同，状态文件位于本包自己的 `var/lib/miyu-qbot/`、设置键为 `miyu-qbot.*`，与官方 `im` 及其他插件互不冲突；引用的读写只作用于 `qbot:` 场所会话。

## 删除 QQ 会话 / 会话延续机制

- 清单声明了 `[connection] owner = "qbot:owner"`，当 `miyu-qbot.sandbox = false`（默认）时，QQ 群聊 / 私聊的场所会话沙盒开关是关闭的，在 Miyu 的会话列表里会带 `operable: true`，可以像本机会话一样**手动删除**（进入回收站保留 7 天，可在回收站恢复）。
- 桥接在每条 QQ 消息进来时都会先调用 `venue.session` 检查之前的会话是否仍存在：
  - 存在 → 继续在原来的会话里聊天；
  - 已被手动删除 → 核心为这个场所新建会话，桥清理旧会话映射/回复上下文/订阅，自动订阅并切换到新会话，本条消息发送到新会话。
- 如果 `venue.session` 临时失败，会退回使用本地缓存会话；`session.send` 遇到 `session_not_found` 时也仍会重建会话并重发一次。
- 若把 `miyu-qbot.sandbox` 设为 `true`（沙盒开关开启），QQ 会话在 Miyu 里保持只读，按 Miyu 核心规则人不能删除它。

## Markdown 消息

QQ 官方机器人 API v2 已对单聊 / 群聊开放原生 Markdown（无需模板）。桥接层在发送 AI 回复（以及 `qbot_send` / 插件回复等文本消息）时：

- 默认 `miyu-qbot.markdown = auto`：检测到回复里含 Markdown 语法（`**粗体**`、代码围栏、行内代码、标题、列表、引用、链接、表格等）时，以 `msg_type=2` + `markdown: {content}` 原生发送，由 QQ 客户端渲染；普通文本仍走 `msg_type=0`。
- 设为 `always` 时所有回复都走原生 Markdown；设为 `off` 时只用纯文本。
- 长回复按 `MAX_CHUNK` 分条，Markdown 模式下会保持代码围栏成对（拆条时自动闭合/重开围栏）。
- 平台以错误拒绝 Markdown（例如权限/格式问题）时，同一条内容自动回退为纯文本重发，并写运行日志。
- 引用回复（`message_reference`）与 Markdown 可同时携带。
- 官方支持格式（单聊 / 群聊）：标题、加粗 / 斜体 / 删除线 / `__下划线加粗__`、链接 `[文字](url)` 与 `<url>`、图片 `![alt #宽px #高px](url)`（需公网 URL 或 `qqbot-media://` 素材）、有序 / 无序 / 嵌套列表、块引用、水平分割线、多行；频道场景官方仍要求内邀，所以本包频道仍按纯文本发送。官方文档未列出代码块、行内代码与表格语法，桥仍会识别并尝试发送 Markdown，实际渲染效果取决于 QQ 客户端。
- **待办列表转换**：QQ 不渲染 GFM 的 `[ ]` / `[x]` 复选框，发送前会自动把行首（含 `- ` 列表前缀）转换为 `☐` / `☑`（正文中间的 `[x]` 不动）。
- **Markdown 图片**：`![alt](url)` 没有 `#宽px #高px` 时 QQ 只显示 `[alt]`；发送前会抓取图片头部（≤256 KiB，5 秒超时，带缓存）解析 PNG/GIF/JPEG/WebP/BMP 像素尺寸并补全为 `![alt #宽px #高px](url)`；已有宽高标记不动，探测失败则降级为可点击链接 `[alt](url)`。
- **HTML 行内标签**：`<u>` → `__下划线__`、`<b>/<strong>` → `**粗体**`、`<i>/<em>` → `*斜体*`、`<s>/<del>/<strike>` → `~~删除线~~`、`<code>/<kbd>` → 行内代码、`<br>` → 换行，其余 HTML 标签去除（保留 `<https://…>` 自动链接与 `<@…>` / `<qqbot-…>`）。
- **脚注**：QQ 官方 Markdown 不支持脚注（文档未列出、也没有可跳转的脚注底栏）。发送前会把数字引用转为上标 `¹`/`¹²`（非数字标签保留 `[note]`），定义行转为引用块底栏 `> [1] 内容`；脚注语法本身也会触发 Markdown 自动识别，纯脚注回复同样会被转换。

## 插件开发

把 `.py` 文件放到 `MIYU_CONFIG_DIR/plugins/`（默认 `~/.miyu/etc/miyu-qbot/plugins/`，卸载包时保留）。参考 `miyu-qbot/plugins/hello.py`。

```python
PLUGIN = {"name": "demo", "version": "0.1.0", "description": "..."}

def on_load(api):
    api.log("loaded")

def on_message(ctx):
    # ctx: event, venue, kind, sender, text, msg_id, data, bot_id, reply(text)
    if ctx["text"].strip() == "/ping":
        return "pong"                    # 直接回复 QQ，不再交给 Miyu
    if ctx["text"].startswith("/ignore "):
        return {"ignore": True}          # 静默丢弃
    return None                          # 交给 Miyu 会话

def on_event(ctx):
    pass                                 # 非消息事件（FRIEND_ADD、GROUP_ADD_ROBOT ...）

TOOLS = [{ "name": "qbot_demo_echo", "description": "...",
           "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}},
           "access": "read", "venues": ["local"] }]

def on_tool(name, args, call):
    return args.get("text", "")

def on_unload():
    pass
```

`PluginApi` 提供 `api.send(target, text)`、`api.api(method, path, body)`、`api.session(venue)`、`api.config`、`api.bot_id`、`api.log(msg)`。插件异常会被捕获并记录，不影响桥和其他插件。改完插件后调用 `qbot_reload_plugins` 工具即可热重载。

## 目录结构

```text
miyu-qbot/
├── package.toml          # 清单：[connection] platform = "qbot"、设置项、能力
├── README.md
├── LICENSE               # MIT
├── bin/
│   ├── miyu-qbot         # 扩展主程序（serve 由核心启动，check 供 miyu check）
│   ├── miyu_ext.py       # 官方开发包 miyu-agent/miyu-sdk 的 Python 版（Apache-2.0）
│   └── qbot/
│       ├── api.py        # QQ 官方 API v2 HTTP 客户端（含富媒体上传）
│       ├── gateway.py    # 纯标准库 WebSocket 网关客户端
│       ├── bridge.py     # Miyu 场所会话桥接
│       ├── plugins.py    # 插件加载器
│       ├── onboard.py    # 扫码授权接入（create_bind_task / poll_bind_result）
│       ├── webhook.py    # Webhook HTTP 回调服务器（Ed25519 验签 / op=13 / ACK）
│       ├── crypto.py     # 纯标准库 AES-256-GCM 与 Ed25519
│       └── qrcode.py     # 纯标准库 QR 码生成（ASCII / SVG）
└── plugins/
    └── hello.py          # 示例插件
```

## 调试与打包

```bash
miyu pkg info ./miyu-qbot
miyu pkg pack ./miyu-qbot -o dist
tail -n 50 ~/.miyu/var/log/miyu-qbot/stderr
```

发版：修改 `package.toml` 的 `version`，打 `v<version>` 标签推送，`.github/workflows/release.yml` 会调用官方打包模板生成 `.miyu` 并上传 Release；给仓库加 topic `miyu-package` 即可被社区软件源收录。

## 参考

- QQ 官方文档：<https://bot.q.qq.com/wiki/develop/api-v2/>
- Miyu 扩展协议：<https://github.com/miyu-agent/miyu/blob/main/docs/zh/dev/extensions.md>
- Miyu 场所协议：<https://github.com/miyu-agent/miyu/blob/main/docs/zh/reference/venues.md>
