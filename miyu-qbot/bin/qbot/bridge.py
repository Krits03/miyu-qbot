"""Bridge between QQ official bot gateway events and Miyu venue sessions."""

import base64
import hashlib
import json
import mimetypes
import os
import re
import struct
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from .api import ApiError, QQApi, PROD_API, SANDBOX_API, detect_file_type
from .gateway import GatewayClient
from .onboard import PairSession, load_credentials
from .plugins import PluginManager
from .webhook import WebhookServer

PLATFORM = "qbot"
# Settings keys are "<package id>.<setting name>": the manifest declares no
# custom `prefix`, so the core hands them over as `miyu-qbot.*`.
SETTINGS_PREFIX = "miyu-qbot."
MAX_CHUNK = 1500
MAX_DEDUP = 5000
MAX_REPLY_SEQ = 5
SHOWN_MAX_BYTES = 20 * 1024 * 1024
LARGE_ATTACHMENT_LIMIT = 200 * 1024 * 1024
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
MARKDOWN_HINTS = [
    re.compile(r"```"),
    re.compile(r"`[^`\n]+`"),
    re.compile(r"(?m)^\s{0,3}#{1,6}\s+\S"),
    re.compile(r"\*\*\*[^*\n]+\*\*\*"),
    re.compile(r"\*\*[^*\n]+\*\*"),
    re.compile(r"__[^_\n]+__"),
    re.compile(r"\*[^*\n]+\*"),
    re.compile(r"(?<![A-Za-z0-9])_[^_\n]+_(?![A-Za-z0-9])"),
    re.compile(r"~~[^~\n]+~~"),
    re.compile(r"(?m)^\s{0,3}[-*+]\s+\S"),
    re.compile(r"(?m)^\s{0,3}\d+[.)]\s+\S"),
    re.compile(r"(?m)^\s{0,3}>\s?\S"),
    re.compile(r"\[[^\]\n]+\]\(https?://[^)\s]+\)"),
    re.compile(r"<https?://[^>\s]+>"),
    re.compile(r"(?m)^\s{0,3}(?:\*\s*){3,}$"),
    re.compile(r"(?m)^\s*\|.*\|\s*$"),
    re.compile(r"(?m)^\s*(?:[-*+]\s+)?\[[ xX]\]\s+\S"),
    re.compile(r"\[\^[^\]\n]+\]"),
]
TASK_ITEM_RE = re.compile(r"(?m)^(\s*(?:[-*+]\s+)?)\[([ xX])\]\s+")
HTML_BR_RE = re.compile(r"<br\s*/?>", re.I)
HTML_PAIR_RES = [
    (re.compile(r"<u>(.*?)</u>", re.I | re.S), lambda m: "__" + m.group(1) + "__"),
    (re.compile(r"<(?:b|strong)>(.*?)</(?:b|strong)>", re.I | re.S), lambda m: "**" + m.group(1) + "**"),
    (re.compile(r"<(?:i|em)>(.*?)</(?:i|em)>", re.I | re.S), lambda m: "*" + m.group(1) + "*"),
    (re.compile(r"<(?:s|del|strike)>(.*?)</(?:s|del|strike)>", re.I | re.S), lambda m: "~~" + m.group(1) + "~~"),
    (re.compile(r"<(?:code|kbd)>(.*?)</(?:code|kbd)>", re.I | re.S), lambda m: "`" + m.group(1) + "`"),
]
HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>\n]*>")
FOOTNOTE_DEF_RE = re.compile(r"(?m)^\[\^([^\]\n]+)\]:\s*(.*)$")
FOOTNOTE_REF_RE = re.compile(r"\[\^([^\]\n]+)\]")
SUPERSCRIPT_DIGITS = str.maketrans("0123456789", "\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079")
MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)")
IMAGE_SIZE_RE = re.compile(r"#\d+(?:\.\d+)?px\s*#\d+(?:\.\d+)?px")


def image_dimensions(data):
    """Read pixel dimensions from PNG/GIF/JPEG/WebP/BMP header bytes."""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
            return struct.unpack(">II", data[16:24])
        if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
            return struct.unpack("<HH", data[6:10])
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            kind = data[12:16]
            if kind == b"VP8X" and len(data) >= 30:
                return (1 + int.from_bytes(data[24:27], "little"),
                        1 + int.from_bytes(data[27:30], "little"))
            if kind == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
                bits = int.from_bytes(data[21:25], "little")
                return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
            if kind == b"VP8 ":
                index = data.find(b"\x9d\x01\x2a", 20, 40)
                if index >= 0 and len(data) >= index + 7:
                    width = int.from_bytes(data[index + 3:index + 5], "little") & 0x3FFF
                    height = int.from_bytes(data[index + 5:index + 7], "little") & 0x3FFF
                    return width, height
        if data[:2] == b"\xff\xd8":
            index = 2
            while index + 9 < len(data):
                if data[index] != 0xFF:
                    index += 1
                    continue
                while index < len(data) and data[index] == 0xFF:
                    index += 1
                if index >= len(data):
                    break
                marker = data[index]
                index += 1
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    continue
                if index + 1 >= len(data):
                    break
                segment = int.from_bytes(data[index:index + 2], "big")
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    if index + 7 <= len(data):
                        height = int.from_bytes(data[index + 3:index + 5], "big")
                        width = int.from_bytes(data[index + 5:index + 7], "big")
                        return width, height
                if segment < 2:
                    break
                index += segment
        if data[:2] == b"BM" and len(data) >= 26:
            width = int.from_bytes(data[18:22], "little", signed=True)
            height = abs(int.from_bytes(data[22:26], "little", signed=True))
            if width > 0 and height > 0:
                return width, height
    except (IndexError, ValueError, struct.error):
        pass
    return None


def _clean_html_tag(match):
    tag = match.group(0)
    lower = tag.lower()
    if lower.startswith(("<http://", "<https://", "<@", "<qqbot-")):
        return tag
    return ""


def normalize_qq_markdown(text, image_sizer=None):
    """Convert markdown constructs QQ doesn't render into QQ-friendly equivalents.

    - GFM task checkboxes -> Unicode boxes
    - inline HTML tags -> markdown equivalents or stripped
    - footnotes -> superscript number references and a blockquote footer
      (QQ has no native footnote rendering)
    - markdown images -> add #Wpx #Hpx hints, or degrade to links when the
      image size cannot be probed
    """
    value = str(text or "")
    for pattern, repl in HTML_PAIR_RES:
        value = pattern.sub(repl, value)
    value = HTML_BR_RE.sub("\n", value)
    value = HTML_TAG_RE.sub(_clean_html_tag, value)

    def task_repl(match):
        box = "\u2611" if match.group(2).lower() == "x" else "\u2610"
        return match.group(1) + box + " "
    value = TASK_ITEM_RE.sub(task_repl, value)

    def footnote_def(match):
        label = match.group(1).strip()
        content = match.group(2).strip()
        return "> [{}]{}".format(label, (" " + content) if content else "")

    def footnote_ref(match):
        label = match.group(1).strip()
        if label.isdigit():
            return label.translate(SUPERSCRIPT_DIGITS)
        return "[{}]".format(label)

    value = FOOTNOTE_DEF_RE.sub(footnote_def, value)
    value = FOOTNOTE_REF_RE.sub(footnote_ref, value)

    def image_repl(match):
        alt, url = match.group(1), match.group(2)
        if IMAGE_SIZE_RE.search(alt):
            return match.group(0)
        clean_alt = re.sub(r"#\d+(?:\.\d+)?px", "", alt).strip() or "图片"
        size = None
        if image_sizer is not None:
            try:
                size = image_sizer(url)
            except Exception:
                size = None
        if size and len(size) == 2 and size[0] and size[1]:
            return "![{} #{}px #{}px]({})".format(clean_alt, int(size[0]), int(size[1]), url)
        return "[{}]({})".format(clean_alt, url)
    return MD_IMAGE_RE.sub(image_repl, value)


def looks_like_markdown(text):
    """Heuristic: does this reply use markdown syntax worth native rendering?"""
    value = str(text or "")
    return any(pattern.search(value) for pattern in MARKDOWN_HINTS)


def split_markdown(text, limit=MAX_CHUNK):
    """Split markdown text into <= limit chunks, keeping code fences balanced."""
    text = str(text or "")
    if len(text) <= limit:
        return [text]
    chunks, current, current_len = [], [], 0
    in_fence = False
    fence_open = "```"
    for raw_line in text.splitlines(keepends=True):
        line = raw_line if raw_line.endswith("\n") else raw_line + "\n"
        stripped = line.strip()
        is_fence = stripped.startswith("```")
        closing = in_fence and stripped == "```"
        pieces = [line[i:i + limit] for i in range(0, len(line), limit)] or [line]
        for piece in pieces:
            if current_len + len(piece) > limit and current:
                if in_fence and not closing:
                    current.append("```\n")
                    chunks.append("".join(current).rstrip("\n"))
                    current = [fence_open + "\n"]
                    current_len = len(current[0])
                else:
                    chunks.append("".join(current).rstrip("\n"))
                    current, current_len = [], 0
                    if closing:
                        in_fence = False
                        fence_open = "```"
            current.append(piece)
            current_len += len(piece)
        if is_fence and not closing:
            in_fence = True
            fence_open = stripped.split()[0] if stripped else "```"
        elif closing:
            in_fence = False
            fence_open = "```"
    if in_fence and current:
        current.append("```\n")
    if current:
        chunks.append("".join(current).rstrip("\n"))
    return [chunk for chunk in chunks if chunk.strip()] or [text[:limit]]
MEDIA_EXT = {
    "image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp",
    "audio/mpeg": ".mp3", "audio/wav": ".wav", "audio/ogg": ".ogg", "audio/silk": ".silk",
    "video/mp4": ".mp4", "video/quicktime": ".mov",
}
BLOB_CHUNK = 512 * 1024


def safe_file_name(value, default="attachment"):
    """Return a bare file name (no directories, no control chars, <= 200 bytes)."""
    text = str(value or "").replace("\\", "/").split("/")[-1]
    text = CONTROL_CHARS.sub("", text).strip().strip(".")
    if not text:
        text = default
    if len(text.encode("utf-8")) > 200:
        stem, ext = os.path.splitext(text)
        ext = ext[:32]
        budget = max(1, 200 - len(ext.encode("utf-8")))
        stem = stem.encode("utf-8")[:budget].decode("utf-8", "ignore")
        text = (stem or "file") + ext
    return text


def valid_media_type(value):
    """Validate the core's media type rule (type/subtype, lowercase ASCII tokens)."""
    text = str(value or "").strip().lower()
    if not text or len(text) > 127 or "/" not in text:
        return None
    kind, sub = text.split("/", 1)
    allowed = set("abcdefghijklmnopqrstuvwxyz0123456789!#$&^_.+-")
    if not kind or not sub or any(ch not in allowed for ch in kind) or any(ch not in allowed for ch in sub):
        return None
    return text

INTENTS_DEFAULT = 1107296259  # GUILDS | GUILD_MEMBERS | GROUP_AND_C2C_EVENT | PUBLIC_GUILD_MESSAGES


def clean_words(value, limit=64):
    """Trim, drop control characters and cap length; return None when empty."""
    if value is None:
        return None
    text = CONTROL_CHARS.sub("", str(value)).strip()
    if not text:
        return None
    return text[:limit]


def platform_id(value, limit=128):
    """Return a venue platform id (non-empty, no control chars, <= limit).

    Long values (for example QQ attachment URLs) are replaced by a stable
    short hash, since the core rejects ids over 128 characters.
    """
    if value is None:
        return None
    text = CONTROL_CHARS.sub("", str(value)).strip()
    if not text:
        return None
    if len(text) > limit:
        return "qqmedia:" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:40]
    return text


def qq_timestamp(value):
    """Convert a QQ timestamp to Miyu's 24-char UTC form (2026-09-25T07:04:05.123Z).

    QQ gateway payloads carry ISO 8601 strings such as
    `2026-12-25T01:39:22+08:00`; the core's `venue.sent` only accepts the
    24-character UTC format and answers `bad_params` otherwise.
    """
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 1e11:
            seconds /= 1000.0
        try:
            dt = datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + "{:03d}Z".format(dt.microsecond // 1000)


class Bridge:
    def __init__(self, ext, config, log=None):
        self.ext = ext
        self.config = dict(config or {})
        self.log = log or (lambda msg: None)
        self.api = QQApi(
            self.config.get(SETTINGS_PREFIX + "app_id", ""),
            self.config.get(SETTINGS_PREFIX + "app_secret", ""),
            self.config.get(SETTINGS_PREFIX + "env", "prod"),
            log=self.log,
        )
        self.plugins = PluginManager(self)
        self.gateway = None
        self.webhook = None
        self._lock = threading.RLock()
        self._sessions = {}        # venue -> session id
        self._subscribed = {}      # session id -> last seq seen
        self._by_session = {}      # session id -> venue
        self._reply_ctx = {}       # session id -> {"msg_id", "seq", "at", "kind", "target"}
        self._last_message = {}    # venue -> time.monotonic() of the last message
        self._quotes = {}          # venue -> OrderedDict(msg_id -> {"ref", "name", "bot"})
        self._pending_quotes = {}  # session -> {"ref", "msg", "venue", "name", "at"}
        self._image_sizes = {}     # markdown image URL -> (width, height)
        self._dedup = OrderedDict()
        self._disabled = False
        self._started = False
        self.pair_session = None
        self._load_quotes()
        self.apply_saved_credentials()

    def apply_saved_credentials(self):
        """Fall back to credentials obtained via QR pairing if settings are empty."""
        if self.api.app_id and self.api.app_secret:
            return False
        saved = load_credentials()
        if not saved:
            return False
        self.api.app_id = saved["app_id"]
        self.api.app_secret = saved["app_secret"]
        self.log("using credentials from {}".format(saved.get("bound_at") and "QR pairing"))
        return True

    def apply_pair_result(self, result):
        """Use freshly scanned credentials and start the gateway."""
        if not result:
            return False
        self.api.app_id = result["app_id"]
        self.api.app_secret = result["app_secret"]
        self.api._token = None
        self.api._expires_at = 0.0
        # Mirror the AppID into the settings screen (non-secret, best effort);
        # the AppSecret stays in credentials.json.
        self.config[SETTINGS_PREFIX + "app_id"] = str(result["app_id"])
        try:
            self._core("config.set", {"changes": [
                {"key": SETTINGS_PREFIX + "app_id", "value": str(result["app_id"])}
            ]}, timeout=10.0)
        except Exception as error:
            self.log("could not write {}app_id to settings: {}".format(SETTINGS_PREFIX, error))
        # Hold the lock across stop + start so a concurrent extension.config
        # push cannot start a second transport in between.
        with self._lock:
            if self.gateway:
                self.gateway.stop()
                self.gateway = None
            if self.webhook:
                self.webhook.stop()
                self.webhook = None
            self._started = False
            return self.start()

    def start_pair(self, timeout=600.0):
        """Start (or return the active) background QR pairing session."""
        if self.pair_session is None:
            self.pair_session = PairSession(log=self.log)
        info = self.pair_session.start(timeout=timeout)
        if not info.get("qr_svg"):
            time.sleep(0.1)
            info = self.pair_session.info(include_qr=True)
        # Watch for completion and auto-start the gateway (once per worker thread).
        thread = self.pair_session.thread
        if thread and thread.is_alive() and getattr(self.pair_session, "_watched_thread", None) is not thread:
            self.pair_session._watched_thread = thread

            def watch():
                thread.join()
                if thread is self.pair_session.thread and self.pair_session.result:
                    self.apply_pair_result(self.pair_session.result)

            threading.Thread(target=watch, name="qbot-pair-watch", daemon=True).start()
        return info

    def refresh_credentials_after_config(self, changed=None):
        """Re-read credentials after a miyu-qbot.app_id / .app_secret change.

        QR pairing mirrors only the AppID into settings, so a saved credential
        for that same AppID keeps its paired AppSecret instead of an older
        secret that may still be sitting in the settings secret field.
        """
        changed = changed or {}
        settings_id = str(self.setting("app_id", "") or "")
        settings_secret = str(self.setting("app_secret", "") or "")
        saved = load_credentials()
        if SETTINGS_PREFIX + "app_secret" in changed and str(changed.get(SETTINGS_PREFIX + "app_secret") or ""):
            # The secret was edited explicitly: settings win.
            self.api.app_id, self.api.app_secret = settings_id, settings_secret
            return "settings"
        changed_id = changed.get(SETTINGS_PREFIX + "app_id")
        if changed_id and saved and str(saved.get("app_id")) == str(changed_id):
            self.api.app_id, self.api.app_secret = saved["app_id"], saved["app_secret"]
            return "paired"
        if settings_id and settings_secret:
            self.api.app_id, self.api.app_secret = settings_id, settings_secret
            return "settings"
        if saved:
            self.api.app_id, self.api.app_secret = saved["app_id"], saved["app_secret"]
            return "paired"
        self.api.app_id, self.api.app_secret = settings_id, settings_secret
        return "partial" if settings_id else "none"

    # Config helpers ----------------------------------------------------

    def setting(self, key, default=None):
        return self.config.get(SETTINGS_PREFIX + key, default)

    @property
    def allowed(self):
        raw = str(self.setting("allowed", "") or "")
        return {item.strip() for item in re.split(r"[,;\n]", raw) if item.strip()}

    def is_allowed(self, venue):
        targets = self.allowed
        if not targets:
            return True
        parts = venue.split(":")
        return venue in targets or (len(parts) >= 3 and parts[2] in targets)

    # Startup -----------------------------------------------------------

    def transport(self):
        value = str(self.setting("transport", "websocket") or "websocket").lower()
        return value if value in ("websocket", "webhook") else "websocket"

    def start(self):
        with self._lock:
            if self._started:
                return bool(self.gateway or self.webhook)
            self._started = True
        self._load_plugins()
        if not self.api.app_id or not self.api.app_secret:
            self.log("not starting: set {}app_id and {}app_secret first".format(SETTINGS_PREFIX, SETTINGS_PREFIX))
            self._started = False
            return False
        try:
            self.api.token()
        except Exception as error:
            self.log("cannot obtain access_token: {}".format(error))
            self._started = False
            return False
        if self.transport() == "webhook":
            return self._start_webhook()
        return self._start_websocket()

    def _start_websocket(self):
        intents = self.setting("intents", INTENTS_DEFAULT)
        try:
            intents = int(intents)
        except (TypeError, ValueError):
            intents = INTENTS_DEFAULT
        self.gateway = GatewayClient(
            self.api, intents, self.on_dispatch, on_ready=self.on_ready, log=self.log
        )
        threading.Thread(target=self.gateway.run, name="qbot-gateway", daemon=True).start()
        return True

    def _start_webhook(self):
        host = str(self.setting("webhook_host", "0.0.0.0") or "0.0.0.0")
        try:
            port = int(self.setting("webhook_port", 8080) or 8080)
        except (TypeError, ValueError):
            port = 8080
        path = str(self.setting("webhook_path", "/qbot/webhook") or "/qbot/webhook")
        cert = self.setting("webhook_cert") or None
        key = self.setting("webhook_key") or None
        try:
            self.webhook = WebhookServer(
                self.api.app_secret, host, port, path, self.on_dispatch,
                log=self.log, certfile=cert, keyfile=key, on_ready=lambda: self.on_ready({}),
            ).start()
        except Exception as error:
            self.log("webhook start failed: {}".format(error))
            self.webhook = None
            self._started = False
            return False
        return True

    def stop(self):
        if self.gateway:
            self.gateway.stop()
            self.gateway = None
        if self.webhook:
            self.webhook.stop()
            self.webhook = None
        self.plugins.unload()
        self._started = False

    def _load_plugins(self):
        paths = []
        app_dir = os.environ.get("MIYU_APP_DIR")
        config_dir = os.environ.get("MIYU_CONFIG_DIR")
        if app_dir:
            paths.append(os.path.join(app_dir, "plugins"))
        if config_dir:
            paths.append(os.path.join(config_dir, "plugins"))
        self.plugins.load(paths)

    def refresh_tools(self):
        """Re-register built-in tools plus tools contributed by plugins."""
        specs = list(getattr(self.ext, "_tools", None) or BUILTIN_TOOLS)
        handlers = getattr(self.ext, "_tool_handlers", None)
        for item in self.plugins.tools():
            spec = {k: v for k, v in item.items() if not k.startswith("_")}
            spec.setdefault("access", "read")
            spec.setdefault("venues", ["local"])
            specs.append(spec)
            name = spec.get("name")
            if name and handlers is not None:
                handlers[name] = (lambda nm: lambda args, call: self.plugins.call_tool(nm, args, call))(name)
        try:
            self.ext.call("provide", {"tools": specs}, timeout=15.0)
        except Exception as error:
            self.log("provide failed: {}".format(error))

    # Venue helpers -----------------------------------------------------

    def venue_from_event(self, event, d=None):
        """Map a QQ gateway event to (venue, kind, peer, text, msg_id, sender, meta)."""
        d = d if d is not None else {}
        if event == "C2C_MESSAGE_CREATE":
            author = d.get("author") or {}
            peer = author.get("user_openid") or author.get("id")
            return ("qbot:private:" + str(peer), "private", "qbot:" + str(peer),
                    d.get("content") or "", d.get("id"),
                    {"id": "qbot:" + str(peer), "name": author.get("username") or "", "role": "member"},
                    d)
        if event in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
            group = d.get("group_openid") or d.get("group_id")
            author = d.get("author") or {}
            member = author.get("member_openid") or author.get("id")
            role = author.get("member_role") or "member"
            return ("qbot:group:" + str(group), "group", None,
                    d.get("content") or "", d.get("id"),
                    {"id": "qbot:" + str(member), "name": author.get("member_nickname") or author.get("username") or "",
                     "role": "manager" if role in ("owner", "admin") else "member", "member_role": role},
                    d)
        if event in ("AT_MESSAGE_CREATE", "MESSAGE_CREATE"):
            channel = d.get("channel_id")
            author = d.get("author") or {}
            return ("qbot:channel:" + str(channel), "group", None,
                    d.get("content") or "", d.get("id"),
                    {"id": "qbot:" + str(author.get("id") or ""), "name": author.get("username") or "", "role": "member"},
                    d)
        if event == "DIRECT_MESSAGE_CREATE":
            author = d.get("author") or {}
            peer = author.get("id")
            return ("qbot:private:" + str(peer), "private", "qbot:" + str(peer),
                    d.get("content") or "", d.get("id"),
                    {"id": "qbot:" + str(peer), "name": author.get("username") or "", "role": "member"},
                    d)
        return None

    def _core(self, method, params, timeout=15.0):
        return self.ext.call(method, params, timeout=timeout)

    def session_for_venue(self, venue):
        with self._lock:
            return self._sessions.get(venue)

    def session_idle_minutes(self):
        """Idle minutes before a venue starts a new chat session (0 = never)."""
        try:
            minutes = int(self.setting("session_idle_minutes", 0) or 0)
        except (TypeError, ValueError):
            minutes = 0
        return max(0, minutes)

    def _session_for_message(self, venue, kind, peer):
        """Return the session for this venue, opening a fresh one after idle time.

        `session_idle_minutes = 0` (the default) keeps every QQ group / private
        chat in one single Miyu chat session. With a positive value, a message
        arriving after that many minutes without messages starts a new Miyu
        chat session for the venue; the old session stays in Miyu's list.
        """
        now = time.monotonic()
        idle_minutes = self.session_idle_minutes()
        with self._lock:
            previous = self._last_message.get(venue)
            self._last_message[venue] = now
            current = self._sessions.get(venue)
        if (idle_minutes > 0 and previous is not None and current
                and now - previous >= idle_minutes * 60):
            self.log("starting a new Miyu chat session for {} after {} minute(s) idle".format(
                venue, idle_minutes))
            self._forget_session(venue, current)
            return self.ensure_session(venue, kind, peer, fresh=True)
        return self.ensure_session(venue, kind, peer)

    def ensure_session(self, venue, kind, peer, fresh=False):
        """Return the Miyu chat session for a QQ venue, creating it on first contact.

        One Miyu session per QQ group / private chat. Every message checks
        with the core (`venue.session`): an existing session is reused, while
        a session deleted by a human head is replaced by a new one. The
        mapping is also recovered from `venue.sessions` on restart. Pass
        `fresh=True` to force a new session (used for idle resets or when the
        old one is unreadable).
        """
        with self._lock:
            cached = self._sessions.get(venue)
        params = {"venue": venue, "kind": kind}
        if kind == "private":
            params["peer"] = peer
        sandbox = self.setting("sandbox", False)
        if sandbox is False:
            params["sandbox"] = False
        if fresh:
            params["fresh"] = True
        try:
            result = self._core("venue.session", params) or {}
        except Exception as error:
            self.log("venue.session failed for {}: {}".format(venue, error))
            # The core is unreachable/refused: keep using the cached session
            # if there is one, otherwise the message cannot be delivered.
            return cached
        session = result.get("session")
        if session:
            if cached and cached != session:
                self._forget_session(venue, cached)
            with self._lock:
                self._sessions[venue] = session
                self._by_session[session] = venue
            if result.get("created") or (cached and cached != session):
                self.log("new Miyu chat session {} for venue {}".format(session, venue))
            self._subscribe(session)
        return session or cached

    def _forget_session(self, venue, session):
        """Drop cached venue->session mapping (e.g. after the session was deleted)."""
        with self._lock:
            if self._sessions.get(venue) == session:
                self._sessions.pop(venue, None)
            self._by_session.pop(session, None)
            self._subscribed.pop(session, None)
            self._reply_ctx.pop(session, None)

    def _subscribe(self, session):
        if session in self._subscribed:
            return
        try:
            self._core("subscribe", {"stream": "events", "session": session})
            self._subscribed[session] = 0
        except Exception as error:
            self.log("subscribe {} failed: {}".format(session, error))

    def subscribe_existing(self):
        try:
            result = self._core("venue.sessions", {}) or {}
        except Exception as error:
            self.log("venue.sessions failed: {}".format(error))
            return
        for item in result.get("sessions") or []:
            venue, session = item.get("venue"), item.get("session")
            if venue and session and str(venue).startswith(PLATFORM + ":"):
                with self._lock:
                    self._sessions[venue] = session
                    self._by_session[session] = venue
                self._subscribe(session)

    # Incoming ----------------------------------------------------------

    def on_ready(self, data):
        bot_id = self.gateway.bot_id if self.gateway else None
        self.log("{} ready, id={}, loading existing venue sessions".format(self.transport(), bot_id))
        threading.Thread(target=self.subscribe_existing, daemon=True).start()

    def on_dispatch(self, event, data, message):
        if event and "MESSAGE" in event and not event.startswith("MESSAGE_AUDIT"):
            self.on_message_event(event, data or {}, message)
        else:
            ctx = {"event": event, "data": data, "bot_id": self.gateway.bot_id if self.gateway else None}
            self.plugins.dispatch_event(ctx)

    def on_message_event(self, event, data, message):
        mapped = self.venue_from_event(event, data)
        if not mapped:
            return
        venue, kind, peer, text, msg_id, sender, raw = mapped
        if not self.is_allowed(venue):
            return
        msg_id = clean_words(msg_id, 128)
        if not msg_id:
            self.log("dropping {} without a platform message id".format(event))
            return
        # Dedup by platform message id (+ sequence if present)
        key = "{}#{}#{}".format(venue, msg_id, raw.get("msg_seq") or "")
        with self._lock:
            if key in self._dedup:
                return
            self._dedup[key] = time.time()
            if len(self._dedup) > MAX_DEDUP:
                self._dedup.popitem(last=False)
        ctx = {
            "event": event, "venue": venue, "kind": "private" if kind == "private" else "group",
            "sender": sender, "text": text, "msg_id": msg_id, "data": raw,
            "bot_id": self.gateway.bot_id if self.gateway else None,
            "reply": lambda body, **kw: self.send_to_venue(venue, body, msg_id=msg_id, **kw),
        }
        action, reply_text, pass_through = self.plugins.dispatch_message(ctx)
        if action == "ignore":
            return
        if action == "reply" and reply_text:
            self.send_to_venue(venue, reply_text, msg_id=msg_id)
            if not pass_through:
                return
        self._remember_incoming(venue, raw, sender)
        session = self._session_for_message(venue, kind, peer)
        if not session:
            self.log("no session for venue {}".format(venue))
            return
        with self._lock:
            self._reply_ctx[session] = {
                "msg_id": msg_id, "seq": 1, "at": time.time(), "venue": venue,
                "target": self._target(venue), "kind": kind, "to": [sender["id"]],
            }
        attachments, attached_urls, notes = self._fetch_attachments(raw, event, session, msg_id)
        reply_to, quoted, quoted_items = self._inbound_quote(venue, raw)
        if quoted_items:
            quoted_attachments, _, quoted_notes = self._fetch_attachment_items(
                quoted_items, session, msg_id)
            attachments.extend(quoted_attachments)
            notes.extend("引用消息中的{}".format(item) for item in quoted_notes)
        message_text = text
        if notes:
            note = "（附件说明：{}）".format("；".join(notes))
            message_text = (message_text + "\n" + note).strip() if message_text else note
        if not message_text and not attachments:
            message_text = "[{}]".format(event.lower())
        body = self._venue_body(event, raw, sender, message, attached_urls)
        if reply_to:
            body["reply_to"] = reply_to
            if quoted:
                body["quoted"] = quoted
        params = {
            "session": session,
            "text": message_text,
            "as": {
                "external": sender["id"],
                "role": sender.get("role", "member"),
                "trusted": False,
            },
            "venue": body,
        }
        if attachments:
            params["attachments"] = attachments
        try:
            self._core("session.send", params)
        except Exception as error:
            reason = getattr(error, "reason", None)
            if reason in ("session_not_found", "session_read_only"):
                # The session was deleted or its log is broken: forget the
                # mapping and create a new chat session for this venue.
                self.log("chat session {} unavailable ({}), creating a new one for {}".format(
                    session, reason, venue))
                self._forget_session(venue, session)
                session = self.ensure_session(venue, kind, peer, fresh=(reason == "session_read_only"))
                if session:
                    with self._lock:
                        self._reply_ctx[session] = {
                            "msg_id": msg_id, "seq": 1, "at": time.time(), "venue": venue,
                            "target": self._target(venue), "kind": kind, "to": [sender["id"]],
                        }
                    params["session"] = session
                    try:
                        self._core("session.send", params)
                    except Exception as retry_error:
                        self.log("session.send retry failed for {}: {}".format(venue, retry_error))
            else:
                self.log("session.send failed for {}: {}".format(venue, error))

    def _venue_body(self, event, raw, sender, message, attached_urls=None):
        attached_urls = attached_urls or set()
        body = {"msg": platform_id(raw.get("id"), 128) or ""}
        name = clean_words(sender.get("name"), 64)
        if name:
            body["name"] = name
        sent = qq_timestamp(raw.get("timestamp"))
        if sent:
            body["sent"] = sent
        if event in ("GROUP_AT_MESSAGE_CREATE", "AT_MESSAGE_CREATE"):
            body["mentions_me"] = True
        elif event in ("GROUP_MESSAGE_CREATE", "MESSAGE_CREATE"):
            mentions = raw.get("mentions") or []
            body["mentions_me"] = any(
                (m.get("is_you") or (self.gateway and m.get("id") == self.gateway.bot_id))
                for m in mentions
            )
            people = []
            for m in mentions:
                who = platform_id(m.get("member_openid") or m.get("id"), 100)
                if who:
                    people.append("qbot:" + who)
            if people:
                body["mentions"] = people
        media = []
        for item in raw.get("attachments") or []:
            content_type = str(item.get("content_type") or "")
            lower = content_type.lower()
            kind = ("image" if lower.startswith("image") else
                    "voice" if lower.startswith(("voice", "audio")) else
                    "video" if lower.startswith("video") else "file")
            url = str(item.get("url") or "")
            media_id = platform_id(url or item.get("filename"), 128)
            if not media_id:
                continue
            entry = {"kind": kind, "id": media_id}
            if url and url in attached_urls:
                entry["shown"] = True
            file_name = clean_words(item.get("filename"), 200)
            if file_name:
                entry["name"] = file_name
            try:
                size = int(item.get("size"))
            except (TypeError, ValueError):
                size = None
            if size is not None and size >= 0:
                entry["size"] = size
            media.append(entry)
        if media:
            body["media"] = media
        return body

    # Incoming media (QQ message attachments -> Miyu blobs) ---------------

    def _attachment_media_type(self, content_type, filename):
        value = str(content_type or "").strip().lower()
        guessed = valid_media_type(mimetypes.guess_type(str(filename or ""))[0])
        if value in ("voice", "audio"):
            return "audio/silk"
        if value == "application/octet-stream" or value in ("", "file", "image", "video"):
            return guessed or ("application/octet-stream" if value == "application/octet-stream" else None)
        return valid_media_type(value) or guessed

    def _attachment_name(self, filename, media_type):
        name = safe_file_name(filename, default="")
        if not name:
            stem = ("image" if (media_type or "").startswith("image/")
                    else "voice" if (media_type or "").startswith("audio/")
                    else "video" if (media_type or "").startswith("video/") else "file")
            name = stem + MEDIA_EXT.get(media_type or "", "")
        return name

    def _open_attachment(self, url):
        """Open a QQ attachment URL (signed; falls back to bot auth on 401/403)."""
        headers = {"User-Agent": "miyu-qbot/1.2.8"}
        tried_auth = False
        while True:
            request = urllib.request.Request(url, headers=headers)
            try:
                return urllib.request.urlopen(request, timeout=30)
            except urllib.error.HTTPError as error:
                if error.code in (401, 403) and not tried_auth:
                    tried_auth = True
                    headers["Authorization"] = "QQBot " + self.api.token()
                    continue
                raise

    def _download_attachment(self, url):
        """Download a QQ attachment into memory (at most 20 MiB)."""
        response = self._open_attachment(url)
        try:
            length = response.headers.get("Content-Length")
            if length and int(length) > SHOWN_MAX_BYTES:
                raise ValueError("attachment larger than 20 MiB")
            data = response.read(SHOWN_MAX_BYTES + 1)
            if len(data) > SHOWN_MAX_BYTES:
                raise ValueError("attachment larger than 20 MiB")
            return data
        finally:
            response.close()

    def _download_attachment_to_file(self, url, dest):
        """Stream a QQ attachment to a file (at most LARGE_ATTACHMENT_LIMIT)."""
        response = self._open_attachment(url)
        tmp = dest + ".part"
        try:
            length = response.headers.get("Content-Length")
            if length and int(length) > LARGE_ATTACHMENT_LIMIT:
                raise ValueError("attachment larger than 200 MiB")
            total = 0
            with open(tmp, "wb") as handle:
                while True:
                    chunk = response.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > LARGE_ATTACHMENT_LIMIT:
                        raise ValueError("attachment larger than 200 MiB")
                    handle.write(chunk)
            os.replace(tmp, dest)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            raise
        finally:
            response.close()

    def _workspace_dir(self, session):
        """Session workspace where the AI runs its tools (null when unknown)."""
        safe_session = re.sub(r"[^A-Za-z0-9_.-]", "", str(session or ""))
        if not safe_session:
            return None
        home = os.environ.get("MIYU_HOME")
        if home:
            return os.path.join(home, "root", "workspace", safe_session)
        # Standalone/test fallback: never write into the real data root blindly.
        return os.path.join(tempfile.gettempdir(), "miyu-qbot-workspace", safe_session)

    def _save_incoming_file(self, session, msg_id, name, data=None, url=None):
        """Save an oversized/failed attachment into the session workspace.

        Returns the workspace-relative path (e.g. incoming/<msg>/<name>) or
        None when it could not be saved.
        """
        workspace = self._workspace_dir(session)
        if not workspace:
            return None
        folder_name = safe_file_name(msg_id, default="msg")[:64]
        folder = os.path.join(workspace, "incoming", folder_name)
        dest = os.path.join(folder, name)
        try:
            os.makedirs(folder, exist_ok=True)
            if os.path.exists(dest):
                stem, ext = os.path.splitext(name)
                index = 2
                while os.path.exists(dest):
                    dest = os.path.join(folder, "{}-{}{}".format(stem, index, ext))
                    index += 1
            if url is not None:
                self._download_attachment_to_file(url, dest)
            else:
                with open(dest, "wb") as handle:
                    handle.write(data or b"")
        except Exception as error:
            self.log("save incoming file {} failed: {}".format(name, error))
            try:
                if os.path.exists(dest):
                    os.remove(dest)
            except OSError:
                pass
            return None
        rel = os.path.join("incoming", folder_name, os.path.basename(dest))
        return rel.replace(os.sep, "/")

    def put_blob(self, name, data, media_type=None):
        """Store bytes in the core as a blob via blob.open/write/close."""
        params = {"name": name, "size": len(data)}
        if media_type:
            params["media_type"] = media_type
        opened = self._core("blob.open", params, timeout=30.0) or {}
        upload = opened.get("upload")
        if not upload:
            raise RuntimeError("blob.open returned no upload id")
        offset = 0
        for start in range(0, len(data), BLOB_CHUNK):
            chunk = data[start:start + BLOB_CHUNK]
            self._core("blob.write", {
                "upload": upload, "offset": offset,
                "data": base64.b64encode(chunk).decode("ascii"),
            }, timeout=30.0)
            offset += len(chunk)
        return self._core("blob.close", {"upload": upload}, timeout=60.0) or {}

    def _fetch_attachments(self, raw, event, session=None, msg_id=""):
        return self._fetch_attachment_items(raw.get("attachments") or [], session, msg_id)

    def _fetch_attachment_items(self, items, session=None, msg_id=""):
        """Download QQ attachment items and store them as Miyu blobs.

        Attachments over 20 MiB and ones the core refuses to store as blobs
        are saved into the session workspace and mentioned by path, so the
        AI can still read them with its tools.

        Returns (attachments, attached_urls, notes): the session.send
        `attachments` list, the URLs that were attached (for venue.media
        `shown`), and notes for the ones that were not attached as blobs.
        """
        attachments, attached, notes = [], set(), []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            content_type = str(item.get("content_type") or "")
            filename = item.get("filename")
            venue_url = str(item.get("url") or "")
            url = venue_url
            media_type = self._attachment_media_type(content_type, filename)
            if media_type == "audio/silk":
                wav_url = str(item.get("voice_wav_url") or "")
                if wav_url:
                    url = wav_url
                    media_type = "audio/wav"
                    filename = (os.path.splitext(str(filename))[0] if filename else "voice") + ".wav"
            name = self._attachment_name(filename, media_type)
            if not url:
                notes.append("{}（缺少下载地址）".format(name))
                continue
            try:
                size = int(item.get("size")) if item.get("size") is not None else None
            except (TypeError, ValueError):
                size = None
            if size is not None and size > LARGE_ATTACHMENT_LIMIT:
                notes.append("{}（{} 字节，超过 {} MiB 上限）".format(
                    name, size, LARGE_ATTACHMENT_LIMIT // (1024 * 1024)))
                continue
            if size is not None and size > SHOWN_MAX_BYTES:
                rel = self._save_incoming_file(session, msg_id, name, url=url)
                if rel:
                    notes.append("{}（超过 20 MiB，已保存到会话工作目录 {}）".format(name, rel))
                else:
                    notes.append("{}（超过 20 MiB，保存到会话工作目录失败）".format(name))
                continue
            try:
                data = self._download_attachment(url)
            except Exception as error:
                self.log("download attachment {} failed: {}".format(name, error))
                notes.append("{}（下载失败）".format(name))
                continue
            if not data:
                notes.append("{}（内容为空）".format(name))
                continue
            if len(data) > SHOWN_MAX_BYTES:
                rel = self._save_incoming_file(session, msg_id, name, data=data)
                if rel:
                    notes.append("{}（超过 20 MiB，已保存到会话工作目录 {}）".format(name, rel))
                else:
                    notes.append("{}（超过 20 MiB，保存到会话工作目录失败）".format(name))
                continue
            try:
                stored = self.put_blob(name, data, media_type)
            except Exception as error:
                self.log("store attachment {} failed: {}".format(name, error))
                rel = self._save_incoming_file(session, msg_id, name, data=data)
                if rel:
                    notes.append("{}（无法附加，已保存到会话工作目录 {}）".format(name, rel))
                else:
                    notes.append("{}（无法附加）".format(name))
                continue
            blob = stored.get("blob")
            if not blob:
                rel = self._save_incoming_file(session, msg_id, name, data=data)
                if rel:
                    notes.append("{}（无法附加，已保存到会话工作目录 {}）".format(name, rel))
                else:
                    notes.append("{}（无法附加）".format(name))
                continue
            attachments.append({
                "blob": blob,
                "name": stored.get("name") or name,
                "media_type": stored.get("media_type") or media_type or "application/octet-stream",
            })
            if venue_url:
                attached.add(venue_url)
            attached.add(url)
        return attachments, attached, notes

    # Quote references --------------------------------------------------

    def _quotes_path(self):
        state_dir = os.environ.get("MIYU_STATE_DIR")
        if not state_dir:
            state_dir = os.path.join(os.path.expanduser("~"), ".miyu", "var", "lib", "miyu-qbot")
        return os.path.join(state_dir, "quotes.json")

    def _load_quotes(self):
        try:
            with open(self._quotes_path(), encoding="utf-8") as handle:
                raw = json.load(handle)
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for venue, items in raw.items():
            if not isinstance(items, dict):
                continue
            book = OrderedDict()
            for msg_id, entry in items.items():
                if isinstance(entry, dict) and entry.get("ref"):
                    book[str(msg_id)] = {
                        "ref": str(entry["ref"]),
                        "name": clean_words(entry.get("name"), 64) or "",
                        "bot": bool(entry.get("bot")),
                    }
            if book:
                self._quotes[str(venue)] = book

    def _save_quotes(self):
        data = {venue: dict(book) for venue, book in self._quotes.items()}
        path = self._quotes_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError as error:
            self.log("save quote index failed: {}".format(error))

    def _remember_quote(self, venue, msg_id, ref, name="", bot=False):
        """Remember the QQ quote index (REFIDX) for a platform message id."""
        msg_id = platform_id(msg_id, 128)
        ref = clean_words(ref, 128)
        if not venue or not msg_id or not ref:
            return
        with self._lock:
            book = self._quotes.get(venue)
            if book is None:
                book = OrderedDict()
                self._quotes[venue] = book
            if msg_id in book:
                book.move_to_end(msg_id)
            book[msg_id] = {"ref": ref, "name": clean_words(name, 64) or "", "bot": bool(bot)}
            while len(book) > 500:
                book.popitem(last=False)
            self._save_quotes()

    def _remember_sent(self, venue, result):
        """Record the quote index returned by QQ for a message the bot sent."""
        if not isinstance(result, dict):
            return
        msg_id = result.get("id")
        ext = result.get("ext_info")
        ref = ext.get("ref_idx") if isinstance(ext, dict) else None
        if msg_id and ref:
            self._remember_quote(venue, str(msg_id), str(ref), name="Miyu", bot=True)

    def _scene_ext(self, raw):
        scene = raw.get("message_scene")
        result = {}
        if isinstance(scene, dict):
            for item in scene.get("ext") or []:
                if isinstance(item, str) and "=" in item:
                    key, value = item.split("=", 1)
                    result[key.strip()] = value.strip()
        return result

    def _remember_incoming(self, venue, raw, sender):
        ext = self._scene_ext(raw)
        msg_id = clean_words(raw.get("id"), 128)
        index = clean_words(ext.get("msg_idx"), 128)
        if msg_id and index:
            self._remember_quote(venue, msg_id, index, name=sender.get("name") or "", bot=False)

    def _msg_id_for_ref(self, venue, ref):
        with self._lock:
            for msg_id, entry in (self._quotes.get(venue) or {}).items():
                if entry.get("ref") == ref:
                    return msg_id
        return None

    def _find_quote(self, venue, msg):
        msg = str(msg or "").strip()
        if not msg:
            return None
        with self._lock:
            book = self._quotes.get(venue) or {}
            entry = book.get(msg)
            if entry:
                return {"msg": msg, **entry}
            for msg_id, item in book.items():
                if item.get("ref") == msg:
                    return {"msg": msg_id, **item}
        return None

    def _inbound_quote(self, venue, raw):
        """Return (reply_to, quoted, quoted_attachments) parsed from a QQ quote-reply message."""
        ext = self._scene_ext(raw)
        is_quote = raw.get("message_type") == 103 or bool(ext.get("ref_msg_idx"))
        if not is_quote:
            return None, None, []
        elements = [e for e in (raw.get("msg_elements") or []) if isinstance(e, dict)]
        ref = clean_words(ext.get("ref_msg_idx"), 128)
        element = next((e for e in elements if ref and e.get("msg_idx") == ref), elements[0] if elements else {})
        if not ref:
            ref = clean_words(element.get("msg_idx"), 128)
        if not ref:
            return None, None, []
        known = self._msg_id_for_ref(venue, ref)
        reply_to = platform_id(known or ref, 128)
        if not reply_to:
            return None, None, []
        author = element.get("author") if isinstance(element.get("author"), dict) else {}
        name = (clean_words(author.get("username"), 64)
                or clean_words(author.get("member_openid"), 64)
                or clean_words(author.get("user_openid") or author.get("id"), 64))
        if not name:
            entry = self._find_quote(venue, known or ref)
            name = (entry.get("name") if entry else None) or "QQ 用户"
        quoted_items = [item for item in (element.get("attachments") or []) if isinstance(item, dict)]
        text = str(element.get("content") or "")
        if not text:
            kinds = []
            for item in quoted_items:
                ctype = str(item.get("content_type") or "").lower()
                kinds.append("图片" if ctype.startswith("image")
                             else "语音" if ctype.startswith(("voice", "audio"))
                             else "视频" if ctype.startswith("video") else "文件")
            text = "、".join("[" + kind + "]" for kind in kinds) or "[引用的消息]"
        if len(text) > 2000:
            text = text[:2000]
        return reply_to, {"name": name, "text": text}, quoted_items

    def set_pending_quote(self, session, msg):
        """Set (validated in `session`'s QQ chat) that the next outgoing message quotes `msg`."""
        with self._lock:
            venue = self._by_session.get(session)
        if not venue:
            return False, "qbot_quote can only be used inside a QQ chat session."
        entry = self._find_quote(venue, msg)
        if not entry:
            return False, "Message {} was not found in this QQ chat (unknown or expired quote index).".format(msg)
        with self._lock:
            self._pending_quotes[session] = {
                "ref": entry["ref"], "msg": entry["msg"], "venue": venue,
                "name": entry.get("name") or "", "at": time.time(),
            }
        return True, entry

    def clear_pending_quote(self, session):
        with self._lock:
            self._pending_quotes.pop(session, None)

    def _take_pending_quote(self, session):
        with self._lock:
            pending = self._pending_quotes.pop(session, None)
        if not pending or time.time() - pending.get("at", 0) > 600:
            return None
        return pending

    # Outgoing (Miyu event push -> QQ) ----------------------------------

    def on_event(self, params):
        """Handle the `event` notification pushed by the Miyu core."""
        session = params.get("session")
        event = params.get("event") or {}
        if not session or not event or self._disabled:
            return
        kind = event.get("kind")
        if kind == "message.assistant":
            body = event.get("body") or {}
            blocks = body.get("blocks") or []
            texts = [b.get("text") for b in blocks if b.get("type") == "text" and b.get("text")]
            if texts:
                self._deliver(session, "\n".join(texts), session, event.get("turn"))
            # Forward images the AI produced (e.g. via render / image tools) to QQ.
            for block in blocks:
                if block.get("type") == "image" and block.get("blob"):
                    self._deliver_blob(session, block["blob"], session, event.get("turn"),
                                       block.get("media_type"))
        elif kind == "turn.ended":
            self.clear_pending_quote(session)
            with self._lock:
                ctx = self._reply_ctx.get(session)
                if ctx and time.time() - ctx["at"] > 3600:
                    self._reply_ctx.pop(session, None)
        elif kind == "tool.result":
            self._forward_tool_media(session, event)

    def _target(self, venue):
        parts = str(venue).split(":")
        if len(parts) >= 3:
            return (parts[1], parts[2])
        return (None, None)

    def send_to_venue(self, venue, text, msg_id=None, msg_seq=None, **kwargs):
        kind, target = self._target(venue)
        if not target:
            raise ValueError("bad venue: " + str(venue))
        return self._send_chunked(kind, target, text, msg_id=msg_id, msg_seq=msg_seq, **kwargs)

    def markdown_enabled(self, text):
        """Whether to try native QQ markdown (msg_type=2) for this text."""
        mode = str(self.setting("markdown", "auto") or "auto").strip().lower()
        if mode == "always":
            return True
        if mode == "off":
            return False
        return looks_like_markdown(text)

    def _image_url_size(self, url):
        """Probe a markdown image URL's pixel size (for QQ's `#Wpx #Hpx` hint)."""
        with self._lock:
            cached = self._image_sizes.get(url)
        if cached:
            return cached
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "miyu-qbot/1.2.8"})
            with urllib.request.urlopen(request, timeout=5) as response:
                data = response.read(262144)
        except Exception as error:
            self.log("markdown image size probe failed for {}: {}".format(url, error))
            return None
        size = image_dimensions(data)
        if size and size[0] and size[1]:
            with self._lock:
                if len(self._image_sizes) > 100:
                    self._image_sizes.clear()
                self._image_sizes[url] = size
            return size
        return None

    def _send_one(self, kind, target, chunk, msg_id, seq, is_wakeup, reference, markdown):
        if kind == "channel":
            return self.api.send_channel(target, chunk, msg_id=msg_id)
        if markdown:
            if kind == "group":
                return self.api.send_group(target, "", msg_id=msg_id, msg_seq=seq if msg_id else None,
                                           msg_type=2, markdown={"content": chunk},
                                           message_reference=reference)
            return self.api.send_user(target, "", msg_id=msg_id, msg_seq=seq if msg_id else None,
                                      msg_type=2, markdown={"content": chunk}, is_wakeup=is_wakeup,
                                      message_reference=reference)
        if kind == "group":
            return self.api.send_group(target, chunk, msg_id=msg_id, msg_seq=seq if msg_id else None,
                                       message_reference=reference)
        return self.api.send_user(target, chunk, msg_id=msg_id, msg_seq=seq if msg_id else None,
                                  is_wakeup=is_wakeup, message_reference=reference)

    def _send_chunked(self, kind, target, text, msg_id=None, msg_seq=None, is_wakeup=False,
                      message_reference=None):
        text = str(text or "")
        if not text.strip():
            return []
        use_markdown = kind in ("group", "private") and self.markdown_enabled(text)
        if use_markdown:
            chunks = split_markdown(normalize_qq_markdown(text, self._image_url_size), MAX_CHUNK)
        else:
            chunks = [text[i:i + MAX_CHUNK] for i in range(0, len(text), MAX_CHUNK)]
        results = []
        seq = msg_seq or 1
        reference = message_reference
        for chunk in chunks:
            result = None
            if use_markdown:
                try:
                    result = self._send_one(kind, target, chunk, msg_id, seq, is_wakeup, reference, True)
                except ApiError as error:
                    self.log("markdown send to {}:{} failed ({}), falling back to plain text".format(
                        kind, target, error))
                    result = None
            if result is None:
                try:
                    result = self._send_one(kind, target, chunk, msg_id, seq, is_wakeup, reference, False)
                except ApiError as error:
                    self.log("send to {}:{} failed: {}".format(kind, target, error))
                    break
            results.append(result)
            reference = None
            seq += 1
        return results

    def _deliver(self, session, text, line, turn):
        with self._lock:
            ctx = self._reply_ctx.get(session)
            venue = self._by_session.get(session)
        if not ctx or not venue:
            return
        kind, target = self._target(venue)
        if not target:
            return
        # Passive reply only while within 60 min and under the per-message limit
        now = time.time()
        use_msg_id = ctx.get("msg_id") and now - ctx["at"] <= 3600 and ctx["seq"] <= MAX_REPLY_SEQ
        pending = self._take_pending_quote(session)
        if pending:
            reference = {"message_id": pending["ref"]}
            with self._lock:
                ctx["auto_quoted_turn"] = turn
        elif kind == "group" and ctx.get("auto_quoted_turn") != turn:
            # Like the official im bridge, group replies automatically quote
            # the triggering message once per turn unless qbot_quote chose
            # another message.
            entry = self._find_quote(venue, ctx.get("msg_id"))
            if entry:
                reference = {"message_id": entry["ref"]}
                with self._lock:
                    ctx["auto_quoted_turn"] = turn
            else:
                reference = None
        else:
            reference = None
        results = self._send_chunked(
            kind, target, text,
            msg_id=ctx["msg_id"] if use_msg_id else None,
            msg_seq=ctx["seq"] if use_msg_id else None,
            message_reference=reference,
        )
        for result in results:
            self._remember_sent(venue, result)
        if use_msg_id:
            with self._lock:
                ctx["seq"] += len(results) + 1
        sent_id = None
        if results and isinstance(results[0], dict):
            sent_id = results[0].get("id")
        try:
            self._core("events.append", {
                "session": session,
                "kind": "venue.delivered",
                "body": {
                    "line": line,
                    "turn": turn,
                    "to": ctx.get("to") or [venue],
                    "msg": sent_id or "",
                    "text": text[:4000],
                },
            })
        except Exception as error:
            self.log("events.append venue.delivered failed: {}".format(error))

    # Rich media --------------------------------------------------------

    def _reply_state(self, session):
        """Return (kind, target, ctx, use_msg_id) for a session, or None."""
        with self._lock:
            ctx = self._reply_ctx.get(session)
            venue = self._by_session.get(session)
        if not ctx or not venue:
            return None
        kind, target = self._target(venue)
        if not target:
            return None
        use_msg_id = (ctx.get("msg_id") and time.time() - ctx["at"] <= 3600
                      and ctx["seq"] <= MAX_REPLY_SEQ)
        return (kind, target, ctx, use_msg_id)

    def _deliver_blob(self, session, blob, line, turn, media_type=None):
        """Read a Miyu blob and forward it to QQ as a rich media message."""
        state = self._reply_state(session)
        if not state:
            return
        kind, target, ctx, use_msg_id = state
        api_kind = "user" if kind == "private" else kind
        if api_kind not in ("group", "user"):
            return
        try:
            data = self.read_blob(blob, session)
            if not data:
                return
            ext = ".png" if (media_type or "").endswith("png") else ".jpg"
            self.send_media(
                api_kind, target, data=data, file_name="image" + ext,
                file_type=1,
                msg_id=ctx["msg_id"] if use_msg_id else None,
                msg_seq=ctx["seq"] if use_msg_id else None,
            )
            if use_msg_id:
                with self._lock:
                    ctx["seq"] += 1
        except Exception as error:
            self.log("forward image blob failed: {}".format(error))

    def _forward_tool_media(self, session, event):
        """Send images the AI produced/displayed in this turn to the QQ chat.

        Tools report outgoing images either in `body.sent` (stickers, voice)
        or as `file.shown` effects from the `show` tool; both belong to the
        user on QQ even when no Miyu head is open to display them.
        """
        body = event.get("body") or {}
        turn = event.get("turn")
        for item in body.get("sent") or []:
            if isinstance(item, dict) and item.get("blob"):
                self._forward_sent_item(session, item, turn)
        for effect in body.get("effects") or []:
            if isinstance(effect, dict) and effect.get("kind") == "file.shown":
                self._forward_shown_file(session, effect, turn)

    def _forward_sent_item(self, session, item, turn):
        blob = str(item.get("blob") or "")
        media_type = str(item.get("media_type") or "")
        name = str(item.get("name") or item.get("alt") or "").strip()
        sticker = bool(item.get("sticker"))
        is_voice = bool(item.get("voice")) or media_type.startswith("audio/")
        extension = MEDIA_EXT.get(media_type, "")
        if not name:
            name = ("voice" if is_voice else "sticker" if sticker else "image") + extension
        elif "." not in os.path.basename(name):
            name += extension
        try:
            data = self.read_blob(blob, session)
        except Exception as error:
            self.log("read sent blob {} failed: {}".format(blob, error))
            return
        if not data:
            self.log("sent blob {} is empty".format(blob))
            return
        file_type = detect_file_type(name, media_type)
        if sticker and file_type == 4:
            file_type = 1
        self._send_media_reply(session, data, name, file_type, turn, images=[blob])

    def _forward_shown_file(self, session, effect, turn):
        path = str(effect.get("path") or "")
        if not path:
            return
        name = str(effect.get("name") or os.path.basename(path) or "file")
        media_type = str(effect.get("media_type") or "")
        try:
            size = int(effect.get("size")) if effect.get("size") is not None else os.path.getsize(path)
        except (OSError, TypeError, ValueError):
            self.log("shown file is unreadable: {}".format(name))
            return
        if size <= 0 or size > SHOWN_MAX_BYTES:
            self.log("shown file skipped ({} bytes): {}".format(size, name))
            return
        try:
            with open(path, "rb") as handle:
                data = handle.read(SHOWN_MAX_BYTES + 1)
        except OSError as error:
            self.log("shown file read failed for {}: {}".format(name, error))
            return
        if len(data) > SHOWN_MAX_BYTES:
            self.log("shown file too large: {}".format(name))
            return
        self._send_media_reply(session, data, name, detect_file_type(name, media_type), turn)

    def _send_media_reply(self, session, data, file_name, file_type, turn, text="", images=None):
        """Upload media to QQ as a reply for this venue session and log venue.delivered."""
        state = self._reply_state(session)
        if not state:
            return False
        kind, target, ctx, use_msg_id = state
        api_kind = "user" if kind == "private" else kind
        if api_kind not in ("group", "user"):
            return False
        with self._lock:
            venue = self._by_session.get(session)
        pending = self._take_pending_quote(session)
        reference = {"message_id": pending["ref"]} if pending else None

        def _send(kind_of_file):
            return self.send_media(
                api_kind, target, data=data, file_name=file_name, file_type=kind_of_file,
                msg_id=ctx["msg_id"] if use_msg_id else None,
                msg_seq=ctx["seq"] if use_msg_id else None,
                message_reference=reference,
            )

        try:
            result = _send(file_type)
        except Exception as error:
            lower = file_name.lower()
            if file_type == 1 and not lower.endswith((".png", ".jpg", ".jpeg", ".gif")):
                # QQ may refuse uncommon image formats (webp/bmp) as images:
                # fall back to sending them as a file attachment.
                try:
                    result = _send(4)
                except Exception as retry_error:
                    self.log("send media to {}:{} failed: {}".format(kind, target, retry_error))
                    return False
            else:
                self.log("send media to {}:{} failed: {}".format(kind, target, error))
                return False
        if use_msg_id:
            with self._lock:
                ctx["seq"] += 1
        if venue:
            self._remember_sent(venue, result)
        sent_id = result.get("id") if isinstance(result, dict) else None
        # Only log venue.delivered when there is something to render (text or
        # image hashes) and the platform returned a message id; shown files
        # have no blob hash and are not logged as empty deliveries.
        if (text or images) and sent_id and turn is not None:
            body = {
                "line": session,
                "turn": turn,
                "to": ctx.get("to") or [],
                "msg": str(sent_id),
                "text": text,
            }
            if images:
                body["images"] = images
            try:
                self._core("events.append", {"session": session, "kind": "venue.delivered", "body": body})
            except Exception as error:
                self.log("events.append venue.delivered (media) failed: {}".format(error))
        return True

    def read_blob(self, blob, session=None):
        """Read a Miyu blob in chunks via blob.get, return raw bytes."""
        chunks = []
        offset = 0
        while True:
            result = self._core("blob.get", {
                "blob": blob, "session": session,
                "offset": offset, "length": 524288,
            }) or {}
            part = base64.b64decode(result.get("data") or "") if result.get("data") else b""
            if not part:
                break
            chunks.append(part)
            offset += len(part)
            size = result.get("size")
            if size is not None and offset >= int(size):
                break
        return b"".join(chunks)

    def send_media(self, kind, target, url=None, data=None, file_name=None,
                   file_type=None, msg_id=None, msg_seq=None, srv_send_msg=False,
                   force_chunked=False, file_info=None, message_reference=None):
        """Upload (if needed) and send a rich media message to a QQ group or user."""
        if not file_info:
            uploaded = self.api.upload_media(
                kind, target, url=url, data=data, file_name=file_name,
                file_type=file_type, srv_send_msg=srv_send_msg, force_chunked=force_chunked,
            ) or {}
            if srv_send_msg:
                return uploaded
            file_info = uploaded.get("file_info")
            if not file_info:
                raise ApiError(40093001, "upload returned no file_info")
        return self.api.send_media(kind, target, file_info, msg_id=msg_id, msg_seq=msg_seq,
                                   message_reference=message_reference)

    def send_media_to_venue(self, venue, **kwargs):
        """Upload and send media to a venue id like qbot:group:<id> / qbot:private:<id>."""
        kind, target = self._target(venue)
        api_kind = "user" if kind == "private" else kind
        if api_kind not in ("group", "user") or not target:
            raise ValueError("rich media requires qbot:group:<id> or qbot:private:<id>")
        return self.send_media(api_kind, target, **kwargs)


BUILTIN_TOOLS = [
    {
        "name": "qbot_status",
        "description": "Show QQ official bot gateway status and active venues.",
        "input_schema": {"type": "object", "properties": {}},
        "access": "read",
        "venues": ["local"],
        "clicall": True,
        "display_name": {"en": "QQ Bot status", "zh": "QQ 机器人状态"},
    },
    {
        "name": "qbot_send",
        "description": "Proactively send a message to a QQ group or user via the official bot API.",
        "input_schema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Venue qbot:group:<id> / qbot:private:<id>, or a bare openid."},
                "text": {"type": "string", "description": "Message text."},
                "is_private": {"type": "boolean", "description": "Treat a bare openid as a user (default group)."},
            },
            "required": ["target", "text"],
        },
        "access": "outbound",
        "venues": ["local"],
        "display_name": {"en": "Send QQ message", "zh": "发送 QQ 消息"},
        "subject": "target",
    },
    {
        "name": "qbot_send_media",
        "description": "Upload and send an image, video, voice or file to the current QQ chat (or a specified one). Use this to send pictures, stickers or files to the QQ user; provide exactly one of url, data (absolute local file path or base64), or file_info.",
        "input_schema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Optional; defaults to the current QQ chat inside a QQ conversation. Venue qbot:group:<id> / qbot:private:<id>, or a bare openid."},
                "url": {"type": "string", "description": "Public http(s) URL of the media (platform downloads it)."},
                "data": {"type": "string", "description": "Absolute local file path or base64 bytes."},
                "file_info": {"type": "string", "description": "Existing file_info from a previous upload."},
                "file_name": {"type": "string", "description": "File name, used to guess media type."},
                "file_type": {"type": "integer", "description": "1=image, 2=video, 3=voice, 4=file; guessed from file_name if omitted."},
                "is_private": {"type": "boolean", "description": "Treat a bare openid as a user (default group)."},
                "force_chunked": {"type": "boolean", "description": "Force chunked upload for local data."},
            },
        },
        "access": "outbound",
        "venues": ["local", "private", "group"],
        "display_name": {"en": "Send QQ media", "zh": "发送 QQ 富媒体"},
        "subject": "target",
    },
    {
        "name": "qbot_quote",
        "description": "Quote a message in the next reply: the next outgoing message in the current QQ chat quotes the message with platform id `msg` (shown as [msg=…] in chat history).",
        "input_schema": {
            "type": "object",
            "properties": {
                "msg": {"type": "string", "description": "Platform message id of the message to quote in the current QQ chat."},
            },
            "required": ["msg"],
        },
        "access": "outbound",
        "venues": ["private", "group"],
        "display_name": {"en": "Quote QQ message", "zh": "引用 QQ 消息"},
        "subject": "msg",
    },
    {
        "name": "qbot_pair",
        "description": "Start QQ QR-code scan-to-bind pairing to obtain AppID and AppSecret automatically. Returns a QR SVG and connect URL; poll with qbot_pair_status.",
        "input_schema": {"type": "object", "properties": {}},
        "access": "read",
        "venues": ["local"],
        "display_name": {"en": "QR pair QQ bot", "zh": "扫码绑定 QQ 机器人"},
    },
    {
        "name": "qbot_pair_status",
        "description": "Check the QR pairing state, or cancel an in-progress pairing.",
        "input_schema": {
            "type": "object",
            "properties": {
                "cancel": {"type": "boolean", "description": "Cancel the current pairing session."},
                "qr": {"type": "boolean", "description": "Include the QR SVG and ASCII art."},
            },
        },
        "access": "read",
        "venues": ["local"],
        "display_name": {"en": "QR pairing status", "zh": "扫码绑定状态"},
    },
    {
        "name": "qbot_reload_plugins",
        "description": "Reload miyu-qbot user plugins from the config directory.",
        "input_schema": {"type": "object", "properties": {}},
        "access": "read",
        "venues": ["local"],
        "display_name": {"en": "Reload plugins", "zh": "重载插件"},
    },
]
