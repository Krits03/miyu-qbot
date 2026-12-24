"""QQ Official Bot API v2 HTTP client (Python standard library only).

Docs: https://bot.q.qq.com/wiki/develop/api-v2/
"""

import base64
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request

PROD_API = "https://api.bot.qq.com"
SANDBOX_API = "https://sandbox.api.sgroup.qq.com"
TOKEN_URL = "https://api.bot.qq.com/app/getAppAccessToken"

DIRECT_LIMIT = 5 * 1024 * 1024   # binary direct upload <= 5 MiB
MD5_10M_BYTES = 10002432         # prefix used for instant-upload detection


def detect_file_type(name, content_type=None):
    """Guess QQ file_type (1=image, 2=video, 3=voice, 4=file) from name or MIME."""
    ext = os.path.splitext(str(name or ""))[1].lower()
    if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
        return 1
    if ext == ".mp4":
        return 2
    if ext in (".silk", ".mp3", ".wav", ".flac", ".ogg"):
        return 3
    mime = str(content_type or "").lower()
    if mime.startswith("image/"):
        return 1
    if mime.startswith("video/"):
        return 2
    if mime.startswith("audio/"):
        return 3
    return 4


def file_hashes(data):
    """Return (md5, sha1, md5_10m) hex digests for the chunked upload prepare."""
    return (
        hashlib.md5(data).hexdigest(),
        hashlib.sha1(data).hexdigest(),
        hashlib.md5(data[:MD5_10M_BYTES]).hexdigest(),
    )


class ApiError(Exception):
    """A QQ OpenAPI call failed."""

    def __init__(self, code, message, trace_id=None):
        self.code = code
        self.message = message
        self.trace_id = trace_id
        super().__init__("QQ API error {} ({}): {}".format(code, trace_id, message))


class QQApi:
    """Handles access_token lifecycle and OpenAPI calls."""

    def __init__(self, app_id, app_secret, env="prod", timeout=15.0, log=None):
        self.app_id = app_id
        self.app_secret = app_secret
        self.env = env
        self.base = SANDBOX_API if env == "sandbox" else PROD_API
        self.timeout = timeout
        self.log = log or (lambda msg: None)
        self._token = None
        self._expires_at = 0.0
        self._lock = threading.Lock()

    def token(self, force=False):
        """Return a valid access token, refreshing ~60s before expiry."""
        if not self.app_id or not self.app_secret:
            raise ApiError(100016, "AppID or AppSecret is not configured")
        with self._lock:
            now = time.time()
            if not force and self._token and now < self._expires_at - 60:
                return self._token
            payload = json.dumps({
                "appId": self.app_id,
                "clientSecret": self.app_secret,
            }).encode("utf-8")
            req = urllib.request.Request(
                TOKEN_URL,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
            except (urllib.error.URLError, ValueError) as error:
                raise ApiError(100001, "getAppAccessToken failed: {}".format(error)) from error
            if "code" in body:
                raise ApiError(body.get("code"), body.get("message", ""), body.get("trace_id"))
            self._token = body.get("access_token")
            try:
                ttl = int(body.get("expires_in") or 7200)
            except (TypeError, ValueError):
                ttl = 7200
            self._expires_at = now + ttl
            self.log("access_token refreshed, ttl={}s".format(ttl))
            return self._token

    def call(self, method, path, body=None, params=None, auth=True, retry=True):
        """Perform one OpenAPI HTTP call; returns parsed JSON or None on empty body."""
        url = self.base + path
        if params:
            from urllib.parse import urlencode
            url += "?" + urlencode(params)
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if auth:
            headers["Authorization"] = "QQBot " + self.token()
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", "replace")
            try:
                result = json.loads(raw)
            except ValueError:
                result = {}
            code = result.get("err_code", error.code)
            if error.code == 401 and auth and retry:
                self.token(force=True)
                return self.call(method, path, body, params, auth=True, retry=False)
            raise ApiError(code, result.get("message") or raw[:200],
                           result.get("trace_id") or error.headers.get("X-Tps-trace-ID"))
        except urllib.error.URLError as error:
            raise ApiError(12002, "network error: {}".format(error))

    # Gateway -----------------------------------------------------------

    def gateway(self, bot=True):
        """GET /gateway or /gateway/bot -> wss url (and shard advice)."""
        return self.call("GET", "/gateway/bot" if bot else "/gateway")

    # Messaging ---------------------------------------------------------

    def send_group(self, group_openid, text, msg_id=None, msg_seq=None,
                   msg_type=0, markdown=None, media=None, keyboard=None,
                   message_reference=None, card=None):
        body = {"msg_type": msg_type}
        if msg_type == 0:
            body["content"] = text
        elif msg_type == 2:
            body["markdown"] = markdown or {"content": text}
        elif msg_type == 7:
            body["media"] = media
        elif msg_type == 8:
            body["card"] = card
        if msg_id:
            body["msg_id"] = msg_id
        if msg_seq is not None:
            body["msg_seq"] = msg_seq
        if keyboard:
            body["keyboard"] = keyboard
        if message_reference:
            body["message_reference"] = message_reference
        return self.call("POST", "/v2/groups/{}/messages".format(group_openid), body)

    def send_user(self, user_openid, text, msg_id=None, event_id=None, msg_seq=None,
                  msg_type=0, markdown=None, media=None, keyboard=None, is_wakeup=False,
                  message_reference=None):
        body = {"msg_type": msg_type}
        if msg_type == 0:
            body["content"] = text
        elif msg_type == 2:
            body["markdown"] = markdown or {"content": text}
        elif msg_type == 7:
            body["media"] = media
        if msg_id:
            body["msg_id"] = msg_id
        if event_id:
            body["event_id"] = event_id
        if msg_seq is not None:
            body["msg_seq"] = msg_seq
        if keyboard:
            body["keyboard"] = keyboard
        if is_wakeup:
            body["is_wakeup"] = True
        if message_reference:
            body["message_reference"] = message_reference
        return self.call("POST", "/v2/users/{}/messages".format(user_openid), body)

    def send_channel(self, channel_id, text, msg_id=None, msg_type=0, markdown=None):
        body = {"msg_type": msg_type}
        if msg_type == 0:
            body["content"] = text
        elif msg_type == 2:
            body["markdown"] = markdown or {"content": text}
        if msg_id:
            body["msg_id"] = msg_id
        return self.call("POST", "/channels/{}/messages".format(channel_id), body)

    def recall_group(self, group_openid, message_id):
        return self.call("DELETE", "/v2/groups/{}/messages/{}".format(group_openid, message_id))

    def recall_user(self, user_openid, message_id):
        return self.call("DELETE", "/v2/users/{}/messages/{}".format(user_openid, message_id))

    def me(self):
        return self.call("GET", "/users/@me")

    # Rich media upload -------------------------------------------------

    @staticmethod
    def _media_paths(kind, target):
        """Return (files_path, prepare_path, part_finish_path) for a venue kind."""
        if kind == "group":
            base = "/v2/groups/{}".format(target)
        elif kind == "user":
            base = "/v2/users/{}".format(target)
        else:
            raise ValueError("rich media supports only group and user, got " + str(kind))
        return (base + "/files", base + "/upload_prepare", base + "/upload_part_finish")

    def _put_presigned(self, url, chunk, timeout=None):
        """PUT one chunk to a COS presigned URL (no QQBot auth header)."""
        req = urllib.request.Request(url, data=chunk, method="PUT")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                resp.read()
                return True
        except urllib.error.HTTPError as error:
            raise ApiError(error.code, error.read().decode("utf-8", "replace")[:200])
        except urllib.error.URLError as error:
            raise ApiError(850027, "presigned PUT failed: {}".format(error))

    def upload_files(self, kind, target, body):
        """POST /files: URL upload, binary direct upload, or chunked merge."""
        path = self._media_paths(kind, target)[0]
        return self.call("POST", path, body)

    def upload_url(self, kind, target, url, file_type=None, srv_send_msg=False):
        """Upload a media resource by public URL, returns file_info."""
        body = {"url": url, "srv_send_msg": srv_send_msg}
        if file_type is not None:
            body["file_type"] = file_type
        return self.upload_files(kind, target, body)

    def upload_data(self, kind, target, data, file_name, file_type=None, srv_send_msg=False):
        """Upload raw bytes (<= 5 MiB) via base64 file_data, returns file_info."""
        if isinstance(data, str):
            raw = base64.b64decode(data)
        else:
            raw = bytes(data)
        if len(raw) > DIRECT_LIMIT:
            raise ApiError(850031, "binary direct upload exceeds 5 MiB; use chunked upload")
        body = {
            "file_type": file_type if file_type is not None else detect_file_type(file_name),
            "file_name": file_name,
            "file_data": base64.b64encode(raw).decode("ascii"),
            "srv_send_msg": srv_send_msg,
        }
        return self.upload_files(kind, target, body)

    def upload_chunked(self, kind, target, data, file_name, file_type=None, timeout=None):
        """Full chunked upload: prepare -> PUT parts -> part_finish -> merge."""
        if isinstance(data, str):
            raw = base64.b64decode(data)
        else:
            raw = bytes(data)
        _, prepare_path, finish_path = self._media_paths(kind, target)
        md5, sha1, md5_10m = file_hashes(raw)
        prepared = self.call("POST", prepare_path, {
            "file_type": file_type if file_type is not None else detect_file_type(file_name),
            "file_name": file_name,
            "file_size": str(len(raw)),
            "md5": md5,
            "sha1": sha1,
            "md5_10m": md5_10m,
        }) or {}
        upload_id = prepared.get("upload_id")
        parts = sorted(prepared.get("parts") or [], key=lambda p: int(p.get("index", 0)))
        if not upload_id:
            raise ApiError(40093001, "upload_prepare returned no upload_id")
        default_size = int(prepared.get("block_size") or 5 * 1024 * 1024)
        offset = 0
        for part in parts:
            index = int(part.get("index", 0))
            size = int(part.get("block_size") or default_size)
            chunk = raw[offset:offset + size]
            offset += size
            self._put_presigned(part["presigned_url"], chunk, timeout=timeout)
            self.call("POST", finish_path, {
                "upload_id": upload_id,
                "part_index": index,
                "block_size": str(len(chunk)),
                "md5": hashlib.md5(chunk).hexdigest(),
            })
        return self.upload_files(kind, target, {
            "file_type": file_type if file_type is not None else detect_file_type(file_name),
            "file_name": file_name,
            "upload_id": upload_id,
            "srv_send_msg": False,
        })

    def send_media(self, kind, target, file_info, msg_id=None, msg_seq=None,
                   is_wakeup=False, message_reference=None):
        """Send a msg_type=7 rich media message using an uploaded file_info."""
        media = {"file_info": file_info}
        if kind == "group":
            return self.send_group(target, "", msg_id=msg_id, msg_seq=msg_seq,
                                   msg_type=7, media=media, message_reference=message_reference)
        if kind == "user":
            return self.send_user(target, "", msg_id=msg_id, msg_seq=msg_seq,
                                  msg_type=7, media=media, is_wakeup=is_wakeup,
                                  message_reference=message_reference)
        raise ValueError("rich media messages support only group and user, got " + str(kind))

    def upload_media(self, kind, target, url=None, data=None, file_name=None,
                     file_type=None, srv_send_msg=False, force_chunked=False):
        """Unified upload entry: url, raw bytes/base64, or file path on disk.

        Returns the upload response dict containing `file_info` (and `ttl`,
        `raw_url` where applicable). Selects URL upload, direct binary upload
        (<= 5 MiB), or chunked upload automatically.
        """
        if url:
            return self.upload_url(kind, target, url, file_type, srv_send_msg)
        if data is None:
            raise ApiError(12002, "upload_media requires url or data")
        if isinstance(data, str) and os.path.isfile(data):
            path = data
            with open(path, "rb") as handle:
                raw = handle.read()
            file_name = file_name or os.path.basename(path)
        elif isinstance(data, str):
            raw = base64.b64decode(data)
        else:
            raw = bytes(data)
        file_name = file_name or "file"
        guessed = file_type if file_type is not None else detect_file_type(file_name)
        if (force_chunked or len(raw) > DIRECT_LIMIT) and not srv_send_msg:
            return self.upload_chunked(kind, target, raw, file_name, guessed)
        return self.upload_data(kind, target, raw, file_name, guessed, srv_send_msg)
