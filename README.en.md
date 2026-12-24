<p align="center">
  <a href="README.md">简体中文</a> | English
</p>

# miyu-qbot

A [Miyu](https://github.com/miyu-agent/miyu) package that connects Miyu to **QQ Official Bot API v2**, with a plugin system.

Unlike the official `im` package (OneBot v11, personal account + NapCat), `miyu-qbot` connects directly to the QQ official bot gateway using `AppID` / `AppSecret` / `Access Token` — no personal QQ login needed. Venue IDs use the `qbot:` prefix (`qbot:group:<group_openid>`, `qbot:private:<user_openid>`, `qbot:channel:<channel_id>`), so it can coexist with `im`.

## Features

- **QQ Official API v2**: automatic access_token refresh, WebSocket gateway (Hello / Identify / Heartbeat / Resume with auto-reconnect), private / group / channel messaging, passive replies with `msg_id` + `msg_seq` dedup and chunking.
- **Miyu venue bridge**: QQ message → `venue.session` → `session.send` with `as` / `venue` → subscribe `events` → forward `message.assistant` back to QQ and log `venue.delivered`.
- **Plugins**: drop `.py` files into `MIYU_CONFIG_DIR/plugins/` to intercept messages, handle events, and register Miyu tools; hot reload supported.
- Built-in tools: `qbot_status`, `qbot_send`, `qbot_reload_plugins`.

## Install

Requires Python 3.9+. Create a bot at <https://q.qq.com/>, get `AppID` and `AppSecret`, and configure the IP allowlist.

```bash
miyu pkg info ./miyu-qbot
miyu pkg install ./miyu-qbot
```

Then fill in settings for `miyu-qbot`: `qbot.app_id`, `qbot.app_secret` (secret reference), `qbot.env` (`prod` / `sandbox`), `qbot.intents` (default `1107296259`), `qbot.sandbox`, and optional `qbot.allowed` allowlist. The gateway starts automatically when credentials arrive via `extension.config`. Logs: `~/.miyu/var/log/miyu-qbot/stderr`.

By default, groups only deliver `@bot` messages (`GROUP_AT_MESSAGE_CREATE`). Full group messages require enabling "receive all messages" on the platform and group owner authorization.

## Plugins

See `miyu-qbot/plugins/hello.py`. Plugins may define `PLUGIN`, `on_load(api)`, `on_message(ctx)`, `on_event(ctx)`, `TOOLS`, `on_tool(name, args, call)`, `on_unload()`. `on_message` returns `None` to pass through to Miyu, a string to reply directly, `{"ignore": True}` to drop, or `{"text": "...", "pass": True}` to do both. Use `qbot_reload_plugins` to reload.

## Docs

- QQ API v2: <https://bot.q.qq.com/wiki/develop/api-v2/>
- Miyu extensions: <https://github.com/miyu-agent/miyu/blob/main/docs/zh/dev/extensions.md>
- Miyu venues: <https://github.com/miyu-agent/miyu/blob/main/docs/zh/reference/venues.md>
