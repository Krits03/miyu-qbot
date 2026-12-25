<p align="center">
  <a href="README.md">简体中文</a> | English
</p>

# miyu-qbot — QQ Official Bot Integration

A [Miyu](https://github.com/miyu-agent/miyu) package that connects Miyu to **QQ Official Bot API v2**, with a plugin system.

Unlike the official `im` package (OneBot v11, personal account + NapCat), `miyu-qbot` connects directly to the QQ official bot gateway using `AppID` / `AppSecret` / `Access Token` — no personal QQ login needed. Venue IDs use the `qbot:` prefix (`qbot:group:<group_openid>`, `qbot:private:<user_openid>`, `qbot:channel:<channel_id>`), so it can coexist with `im`.

## Features

- **WebSocket gateway**: Hello / Identify / Heartbeat / Resume with auto-reconnect.
- **Webhook callbacks**: Ed25519 signature verification, op=13 callback validation, op=0 event ACK, op=1 heartbeat reply and event-id dedup.
- **Miyu venue bridge**: each QQ group / private chat maps to one newly created Miyu chat session (created via `venue.session` on the first message, reused afterwards so chat records are stored in that session; `miyu-qbot.session_idle_minutes` can start a new session after that many idle minutes, default `0` keeps everything in one session; recovered from `venue.sessions` on restart and recreated if deleted). Messages go through `session.send` with `as` / `venue`, `events` are subscribed, and `message.assistant` is forwarded back to QQ with `venue.delivered` logged.
- **Two-way rich media**: QQ attachments (images, files, voice, video) are downloaded and stored as Miyu blobs via `blob.open/write/close`, then passed to the AI as `session.send` attachments (<= 20 MiB; failures/oversize become notes); images/stickers the AI sends (`tool.result.sent`), files displayed with `show` (`file.shown` effects, up to 20 MiB) and `qbot_send_media` are uploaded and sent to the matching QQ chat as image/video/voice/file messages. URL upload, direct binary upload (<= 5 MiB) and chunked upload (prepare -> presigned PUT -> part_finish -> merge) are supported, with group/private isolation.
- **Plugins**: drop `.py` files into `MIYU_CONFIG_DIR/plugins/` to intercept messages, handle events, and register Miyu tools; hot reload supported.
- **QR scan-to-bind**: scan with mobile QQ to obtain AppID/AppSecret automatically; pure-stdlib AES-256-GCM and QR generation, credentials saved as `0600` in `MIYU_CONFIG_DIR/credentials.json`.
- **Quote replies**: inbound QQ quote messages become Miyu `venue.reply_to` / `venue.quoted`; the AI can call `qbot_quote {msg}` in QQ groups/private chats so the next outgoing message quotes that message via QQ `message_reference`.
- Built-in tools: `qbot_status`, `qbot_send`, `qbot_send_media`, `qbot_quote`, `qbot_pair`, `qbot_pair_status`, `qbot_reload_plugins`.

## Install

Requires Python 3.9+. Create a bot at <https://q.qq.com/>, get `AppID` and `AppSecret`, and configure the IP allowlist.

```bash
miyu pkg info ./miyu-qbot
miyu pkg install ./miyu-qbot
```

Then fill in settings for `miyu-qbot`: `miyu-qbot.app_id`, `miyu-qbot.app_secret` (secret reference), `miyu-qbot.env` (`prod` / `sandbox`), `miyu-qbot.intents` (default `1107296259`), `miyu-qbot.sandbox`, `miyu-qbot.session_idle_minutes` (default `0`: always reuse one chat session per QQ chat; a positive value starts a new session after that many idle minutes), `miyu-qbot.markdown` (`auto` / `always` / `off`, default `auto`), and optional `miyu-qbot.allowed` allowlist. The gateway starts automatically when credentials arrive via `extension.config`. Logs: `~/.miyu/var/log/miyu-qbot/stderr`.

By default, groups only deliver `@bot` messages (`GROUP_AT_MESSAGE_CREATE`). Full group messages require enabling "receive all messages" on the platform and group owner authorization.

## QR onboarding

Run `miyu qbot pair` in a terminal to print a QR code and connect URL, then scan with mobile QQ — credentials are saved to `MIYU_CONFIG_DIR/credentials.json` and loaded automatically. Alternatively use the `qbot_pair` tool (returns QR SVG + URL) and `qbot_pair_status` (`qr: true`, or `cancel: true`). Settings take precedence over saved credentials. The protocol uses `q.qq.com/lite/create_bind_task` + `poll_bind_result` with a local 32-byte AES-256-GCM key to decrypt `bot_encrypt_secret`; IP allowlist and intents still need platform configuration.

## Webhook mode

Set `miyu-qbot.transport = "webhook"` and configure `miyu-qbot.webhook_host` (default `0.0.0.0`), `miyu-qbot.webhook_port` (default `8080`; QQ allows 80/443/8080/8443), and `miyu-qbot.webhook_path` (default `/qbot/webhook`), then restart the extension. Point the QQ Open Platform callback URL at the HTTPS endpoint, e.g. `https://bot.example.com/qbot/webhook`.

Either terminate TLS with a reverse proxy (leave `miyu-qbot.webhook_cert`/`miyu-qbot.webhook_key` empty), or set both to PEM paths so the extension serves HTTPS directly.

`bin/qbot/webhook.py` verifies `X-Signature-Ed25519` over `timestamp + body` with a pure-stdlib Ed25519 implementation (RFC 8032 vectors) keyed by the seed derived from AppSecret. It answers `op=13` callback validation with `plain_token` + `signature` (`Ed25519(event_ts + plain_token)`), ACKs `op=0` with `{"op":12,"d":0}` while dispatching events asynchronously in order (dedup by event `id`), and replies to `op=1` with `{"op":11,"d":seq}`. Invalid, tampered or unsigned requests get `401`. `qbot_status` reports `transport` and webhook listener state.

## Rich media

`miyu-qbot.api.QQApi` provides `upload_url`, `upload_data` (base64, <= 5 MiB), `upload_chunked` (prepare + presigned PUT + part_finish + merge), the unified `upload_media` (auto-selects direct vs chunked; `data` accepts bytes, base64 or a local file path), and `send_media` (`msg_type=7`). `kind` is `group` or `user`; `file_info` is scoped to that scene and cannot be reused across group/private and has a TTL (re-upload after expiry). `file_type` is guessed from the filename/MIME when omitted: 1 image (png/jpg/jpeg/gif/webp/bmp, soft 20 MB), 2 video (mp4 only, soft 30 MB), 3 voice (silk/mp3/wav/ogg, soft 20 MB), 4 file (anything else, soft 200 MB); hard limit 200 MB. Local uploads over a soft limit are downgraded to `file_type=4` automatically, and over the hard limit fail with `850032` (URL uploads follow the same rules on the platform side).

**Chunked upload concurrency and retry** (honouring the `upload_config` returned by `upload_prepare`):

- `concurrency` (default 1, capped at 8): part `PUT`s and `upload_part_finish` calls run concurrently in a thread pool, each part carrying its exact byte chunk and MD5;
- `retry_timeout` (default 300 s) and `retry_delay` (default 1 s): `PUT`, `upload_part_finish`, prepare and merge retry on transient errors (network `12002`, token network failure `100001`, timeouts/5xx, `850027`, `40093001`) every `retry_delay` until `retry_timeout` or an attempt cap; if a part ultimately fails, pending parts are cancelled and the error is raised;
- parameter/format/size/quota errors (`850018`, `850019`, `850031`, `850032`, `40093002`, 4xx) fail fast without retry;
- every retry is logged (`retry part N upload (attempt …, error)`); a single part PUT times out after at least 30 s. The built-in `qbot_send_media` tool (available in local, QQ group and private sessions; `target` defaults to the current QQ chat) and `api.send_media` / `api.upload` plugin helpers wrap these. The bridge also handles `tool.result` events: `sent` images/stickers (read via `blob.get`) and `file.shown` effects from `show` are uploaded and sent to the matching QQ chat automatically, logging `venue.delivered`; uncommon image formats refused by QQ (webp/bmp) fall back to file messages. In the other direction, inbound QQ `attachments` (image/file/voice/video) are downloaded, stored as blobs with `blob.open/write/close` (512 KiB chunks) and passed as `session.send.attachments` (`{blob, name, media_type}`). Attachments over the 20 MiB blob limit (or refused by the core, e.g. unshrinkable oversized animated images) are streamed into the session workspace under `incoming/<message id>/<file name>` (up to 200 MiB) and mentioned by relative path in the text so the AI can read them with its tools; failed downloads are noted instead of dropping the message.

## Quote replies

Miyu venue messages support quote fields (`venue.reply_to` / `venue.quoted`). This package implements both directions with QQ official bot API v2:

- **Inbound**: read `message_scene.ext` (`msg_idx` for this message's quote index, `ref_msg_idx` for the quoted message's index) and `msg_elements` (author, content, attachment kinds), then pass `venue.reply_to` (the resolved platform message id when known, otherwise the quote index) and `venue.quoted {name, text}` on `session.send`. **Attachments inside the quoted message (image/file/voice/video) are downloaded and attached for the AI as regular attachments**, so asking about a quoted image actually shows that image to the AI. The incoming message's own `msg_idx` is kept in the quote index so it can be quoted later.
- **Outbound**: the `qbot_quote {msg}` tool (offered in QQ groups and private chats only; same semantics as the official `im` package's `qq_quote`) takes the platform message id shown as `[msg=…]` in chat history. The next outgoing message (text or rich media) carries QQ `message_reference: {message_id: <REFIDX>}` and consumes the pending quote; an unused quote is cleared on `turn.ended`. Group replies without an explicit `qbot_quote` automatically quote the triggering message once per turn, like the official `im` bridge; private chats do not auto-quote. Message ids and `ext_info.ref_idx` from the bot's own sent messages are also recorded, so the AI can quote both user messages and its own.
- **Quote index**: last 500 `message id → REFIDX` mappings per QQ venue, persisted in `$MIYU_STATE_DIR/quotes.json` and reloaded across restarts.
- **Plugin isolation**: tools use the `qbot_` prefix (the official `im` package uses `qq_` / `tg_`), venues use the `qbot:` platform prefix, state lives in this package's own `var/lib/miyu-qbot/` directory and settings use `miyu-qbot.*`, so it does not conflict with the official `im` package or other plugins; quote handling only touches `qbot:` venue sessions.

## Deleting QQ sessions / continuing conversations

- The manifest declares `[connection] owner = "qbot:owner"`; with `miyu-qbot.sandbox = false` (default) the sandbox switch of QQ group/private venue sessions is off, so they appear with `operable: true` in Miyu and can be **deleted manually** like local sessions (moved to trash for 7 days, restorable).
- On every incoming QQ message the bridge first calls `venue.session` to check whether the previous session still exists:
  - exists -> continue in the same session;
  - deleted manually -> the core creates a new session for the venue; the bridge clears the old mapping/reply context/subscription, subscribes to the new one and sends the message there.
- If `venue.session` temporarily fails, the cached session is used; `session.send` still recreates and retries once on `session_not_found`.
- With `miyu-qbot.sandbox = true` (sandbox switch on), QQ sessions stay read-only in Miyu and cannot be deleted by the human, per Miyu core rules.

## Markdown messages

QQ official bot API v2 supports native Markdown in private chats and groups (no template required). When sending AI replies (and `qbot_send` / plugin replies):

- Default `miyu-qbot.markdown = auto`: replies containing Markdown syntax (`**bold**`, code fences, inline code, headings, lists, quotes, links, tables) are sent natively with `msg_type=2` and `markdown: {content}` so QQ renders them; plain text still uses `msg_type=0`.
- `always` forces native Markdown for every reply; `off` keeps plain text only.
- Long replies are split at `MAX_CHUNK`; in Markdown mode code fences stay balanced across chunks (auto-closed and reopened).
- If QQ rejects a Markdown message (permissions/format), the same content is automatically resent as plain text and a line is written to the log.
- Quote replies (`message_reference`) can be combined with Markdown.
- Formats documented by QQ (private/group): headings, bold/italic/strikethrough/`__underline bold__`, links `[text](url)` and `<url>`, images `![alt #Wpx #Hpx](url)` (public URL or `qqbot-media://`), ordered/unordered/nested lists, blockquotes, horizontal rules, multi-line; channel Markdown still requires an invitation, so channels stay plain text here. Code blocks, inline code and tables are not listed by QQ's docs; the bridge still detects and tries Markdown for them and the final rendering depends on the QQ client.
- **Task lists**: QQ does not render GFM `[ ]` / `[x]` checkboxes, so before sending native Markdown they are converted at line start (including `- ` list prefixes) to `☐` / `☑` (inline `[x]` in normal text is left untouched).
- **Markdown images**: without `#Wpx #Hpx` QQ only shows `[alt]`; before sending, the bridge probes the image header (<= 256 KiB, 5 s timeout, cached) to parse PNG/GIF/JPEG/WebP/BMP dimensions and rewrites the image to `![alt #Wpx #Hpx](url)`. Existing size hints are kept; when probing fails it degrades to a clickable link `[alt](url)`.
- **Inline HTML**: `<u>` -> `__underline__`, `<b>/<strong>` -> `**bold**`, `<i>/<em>` -> `*italic*`, `<s>/<del>/<strike>` -> `~~strike~~`, `<code>/<kbd>` -> inline code, `<br>` -> newline; other HTML tags are stripped (`<https://…>` autolinks and `<@…>` / `<qqbot-…>` are preserved).
- **Footnotes**: QQ's official Markdown has no footnote support (not listed in the docs and no clickable footnote bar). Before sending, numeric references become superscript `¹`/`¹²` (non-numeric labels stay `[note]`) and definition lines become a blockquote footer `> [1] content`; footnote syntax itself also triggers Markdown auto-detection, so footnote-only replies get normalized too.

## Plugins

See `miyu-qbot/plugins/hello.py`. Plugins may define `PLUGIN`, `on_load(api)`, `on_message(ctx)`, `on_event(ctx)`, `TOOLS`, `on_tool(name, args, call)`, `on_unload()`. `on_message` returns `None` to pass through to Miyu, a string to reply directly, `{"ignore": True}` to drop, or `{"text": "...", "pass": True}` to do both. Use `qbot_reload_plugins` to reload.

## Docs

- QQ API v2: <https://bot.q.qq.com/wiki/develop/api-v2/>
- Miyu extensions: <https://github.com/miyu-agent/miyu/blob/main/docs/zh/dev/extensions.md>
- Miyu venues: <https://github.com/miyu-agent/miyu/blob/main/docs/zh/reference/venues.md>
