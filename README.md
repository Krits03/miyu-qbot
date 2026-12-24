# miyu-qbot

让 [Miyu](https://github.com/miyu-agent/miyu) 接入 **QQ 开放平台官方机器人（API v2）** 的软件包，带插件系统。

与官方 `im` 包（OneBot v11，个人号 + NapCat）不同，`miyu-qbot` 直接连 QQ 官方机器人网关，使用 `AppID` / `AppSecret` / `Access Token`，无需登录个人 QQ 号。场所编号用 `qbot:` 前缀（`qbot:group:<group_openid>`、`qbot:private:<user_openid>`、`qbot:channel:<channel_id>`），可与 `im` 共存。

## 功能

- **QQ 官方 API v2**：`Access Token` 自动获取与刷新、WebSocket 网关（Hello / Identify / Heartbeat / Resume 自动重连）、单聊 / 群聊 / 频道消息收发、被动回复 `msg_id` + `msg_seq` 去重与拆条。
- **Miyu 场所会话桥接**：收到 QQ 消息 → `venue.session` 找到/创建会话 → `session.send` 带 `as` / `venue` 交给 AI → 订阅 `events` 流 → 把 `message.assistant` 发回 QQ 并记 `venue.delivered`。
- **插件开发**：把 `.py` 文件放进 `MIYU_CONFIG_DIR/plugins/`，可拦截消息、处理事件、注册 Miyu 工具，支持热重载。
- 内置工具：`qbot_status`、`qbot_send`、`qbot_reload_plugins`。

## 安装

需要 Python 3.9+（Miyu 不自带 Python）。在 QQ 开放平台（`https://q.qq.com/`）创建机器人，拿到 `AppID` 和 `AppSecret`，并配置 IP 白名单、沙箱或正式环境。

```bash
miyu pkg info ./miyu-qbot
miyu pkg install ./miyu-qbot     # 批准 act_for_external / sessions.drive / events.read / events.write / tools / network
```

安装后在设置页（`miyu-qbot` 的设置）填写：

| 设置 | 说明 |
|---|---|
| `qbot.app_id` | 机器人 AppID |
| `qbot.app_secret` | AppSecret（`secret` 类型，密钥存在 `~/.miyu/etc/private/secrets.toml`） |
| `qbot.env` | `prod`（默认，`https://api.bot.qq.com`）或 `sandbox` |
| `qbot.intents` | 网关事件订阅位掩码，默认 `1107296259`（`GUILDS \| GUILD_MEMBERS \| GROUP_AND_C2C_EVENT \| PUBLIC_GUILD_MESSAGES`） |
| `qbot.sandbox` | 是否保持 Miyu 场所会话沙盒，默认 `false` |
| `qbot.allowed` | 可选，`group_openid` / `user_openid` 白名单，逗号分隔，留空不限制 |

密钥也可以在配置文件里引用密钥文件：

```toml
# ~/.miyu/etc/config.toml
qbot.app_id = "123456789"
qbot.app_secret = { secret = "qbot_secret" }
```

设置保存后扩展会推送 `extension.config` 并自动启动网关；也可重启扩展。运行日志在 `~/.miyu/var/log/miyu-qbot/stderr`。

**权限提醒**：群里默认只收到 `@机器人` 的消息（`GROUP_AT_MESSAGE_CREATE`）；要接收全量群消息（`GROUP_MESSAGE_CREATE`），需在开放平台开启「接收所有消息」并由群主授权。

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
│       ├── api.py        # QQ 官方 API v2 HTTP 客户端
│       ├── gateway.py    # 纯标准库 WebSocket 网关客户端
│       ├── bridge.py     # Miyu 场所会话桥接
│       └── plugins.py    # 插件加载器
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
