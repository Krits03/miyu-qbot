# 变更记录

## v1.2.5（2026-12-25）

**修复：Markdown 其余 QQ 不支持的写法**

- **图片**：`![alt](url)` 缺少宽高标记时 QQ 只显示 `[alt]`；发送前会探测图片尺寸（读取文件头，支持 PNG/GIF/JPEG/WebP/BMP）并补全为 `![alt #宽px #高px](url)`；已有宽高标记原样保留，探测失败（超时/非图片/无法访问）自动降级为可点击链接 `[alt](url)`
- **HTML 行内标签**：`<u>` → `__下划线__`（QQ 的下划线加粗）、`<b>/<strong>` → `**粗体**`、`<i>/<em>` → `*斜体*`、`<s>/<del>/<strike>` → `~~删除线~~`、`<code>/<kbd>` → 行内代码、`<br>` → 换行；其余 HTML 标签去除（保留 `<https://…>` 自动链接与 `<@…>` / `<qqbot-…>`）
- **脚注**：`[^1]` → `[1]`，定义行 `[^1]: 内容` → `[1] 内容`
- 图片尺寸探测有缓存（100 条）与 5 秒超时，失败只记日志不影响发送

## v1.2.4（2026-12-25）

**修复：Markdown 待办列表未渲染**

- QQ 原生 Markdown 不支持 GFM 待办列表的 `[ ]` / `[x]` 复选框，之前会原样显示
- 发送原生 Markdown 前自动把行首（含 `- ` 列表前缀）的 `[ ]` / `[x]` 转换为 Unicode 复选框 `☐` / `☑`，自动识别规则也覆盖待办列表
- 普通列表、引用、粗体、链接、表格、行内代码及正文中的 `[x]` 文本不受影响

## v1.2.3（2026-12-25）

**修复：Markdown 消息**

- 之前所有文本回复都按 `msg_type=0` 纯文本发送，AI 输出的 Markdown 在 QQ 里原样显示为 `**...**`、代码围栏等
- 现在支持 QQ 官方原生 Markdown（`msg_type=2` + `markdown.content`），单聊/群聊均可用：
  - 新增设置 `miyu-qbot.markdown`：`auto`（默认，自动识别 Markdown 语法）、`always`、`off`
  - 长 Markdown 回复按块拆分且保持代码围栏闭合/重开
  - 平台拒绝 Markdown 时自动回退为纯文本重发并记日志
  - 可与引用回复 `message_reference` 同时携带
- 对照官方文档（单聊 / 群聊自定义 Markdown 2026-04-23 全面开放、无需模板；频道仍需内邀）补齐自动识别语法：斜体、下划线加粗、加粗斜体、删除线、`<url>` 自动链接、分割线、Markdown 图片、表格；频道保持纯文本；文档未列出代码块 / 行内代码 / 表格渲染支持，仅做兼容性识别提示

**对齐富媒体规则（对照 official rich-media 文档）**

- 类型识别收紧：仅 `png/jpg/jpeg/gif/webp/bmp` 为图片（1）、仅 `mp4` 为视频（2）、仅 `silk/mp3/wav/ogg` 为语音（3），其余格式（mov、flac、svg 等）统一按文件（4）发送
- 新增强制限制处理：本地数据超过软限制（图片 20 MB、视频 30 MB、语音 20 MB）自动降级为文件发送；超过 200 MB 硬限制直接报错（`850032`）
- 分片上传按 `upload_config` 实现并发与重试：`concurrency` 线程池并发上传分片（上限 8），`retry_timeout` / `retry_delay` 控制瞬态错误重试（网络、超时、5xx、`850027`、`40093001`），格式/超限/配额等错误立即失败不重试；预上传与合并阶段也带重试，分片 PUT 单次超时 ≥30 秒

## v1.2.2（2026-12-25）

**修复：引用回复**

- 入站引用消息里的图片 / 文件 / 语音 / 视频附件现在会下载并作为普通附件附加给 AI（之前只生成 `[图片]` 占位，导致引用图片问「查查」时 AI 看不到被引用的图）
- 与官方 `im` 插件对齐：群聊回复在没有显式 `qbot_quote` 时默认自动引用触发本轮的消息（每轮一次）；私聊保持不自动引用

## v1.2.1（2026-12-25）

**新增：QQ 消息引用回复（双向）**

### 出站（AI 引用回复）

- 新增内置工具 `qbot_quote {msg}`（仅 QQ 群聊 / 私聊会话提供）：
  - `msg` 为聊天记录里的平台消息编号（`[msg=…]`），语义与官方 `im` 插件的 `qq_quote` 一致；
  - 调用后**下一条发出的消息**（文本或富媒体）自动携带 QQ `message_reference: {message_id: <REFIDX>}`，使用一次后清除；本轮结束时未使用的引用也会清除。
- 机器人自己发出的消息会记录 QQ 返回的 `ext_info.ref_idx`，因此 AI 既能引用用户消息，也能引用自己发过的消息。
- 引用索引簿按 QQ 场所保存最近 500 条 `消息编号 → REFIDX`，持久化到 `$MIYU_STATE_DIR/quotes.json`，重启后仍可引用旧消息。
- `send_user` 补齐 `message_reference` 参数，群聊与私聊都支持引用回复。

### 入站（用户引用消息）

- 解析 QQ 消息事件里的 `message_scene.ext`（`msg_idx`、`ref_msg_idx`）与 `msg_elements`（被引用者、正文、附件类型），写入 Miyu 场所消息的：
  - `reply_to`：优先使用索引簿解析出的真实平台消息编号，找不到时回退为引用索引；
  - `quoted {name, text}`：被引用内容；纯图片 / 文件引用会合成为 `[图片]` 等占位。
- 入站消息自身的 `msg_idx` 记入引用索引簿，后续可被 AI 引用。

### 兼容与隔离

- 工具统一 `qbot_` 前缀（官方 `im` 插件为 `qq_` / `tg_`），不重名；
- 场所平台前缀为 `qbot:`，引用读写只作用于 `qbot:` 会话；
- 引用索引位于本包自己的 `$MIYU_STATE_DIR`（`~/.miyu/var/lib/miyu-qbot/quotes.json`），不碰 `im` 等其他插件的状态；
- 设置键仍为 `miyu-qbot.*`，无新增设置项，无需重新授权能力。

### 变更文件

- `miyu-qbot/bin/qbot/bridge.py`：引用索引簿、入站引用解析、出站 `message_reference`、`qbot_quote` 工具实现
- `miyu-qbot/bin/qbot/api.py`：`send_user` 支持 `message_reference`
- `miyu-qbot/bin/miyu-qbot`：注册 `qbot_quote` 工具
- `README.md` / `README.en.md` / `miyu-qbot/README.md`：引用回复章节与工具列表
- `miyu-qbot/package.toml`：版本号升至 `1.2.1`

### 验证

- 新增 `test_quote`：工具声明、入站/出站引用索引记录、引用用户与机器人消息、群聊引用、非法消息报错、入站引用解析与回退、`turn.ended` 清理、富媒体携带引用、索引持久化重载、命名空间隔离
- 全部 11 套测试通过
