# 变更记录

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
