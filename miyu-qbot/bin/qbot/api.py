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
from concurrent.futures import ThreadPoolExecutor, as_completed

PROD_API = "https://api.bot.qq.com"
SANDBOX_API = "https://sandbox.api.sgroup.qq.com"
TOKEN_URL = "https://api.bot.qq.com/app/getAppAccessToken"

DIRECT_LIMIT = 5 * 1024 * 1024   # binary direct upload <= 5 MiB
MD5_10M_BYTES = 10002432         # prefix used for instant-upload detection
# QQ rich-media rules: formats and soft limits per file_type (1 image, 2 video,
# 3 voice, 4 file). Above a soft limit QQ downgrades the upload to a file (4);
# above the 200 MB hard limit the request fails.
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
VOICE_EXTS = (".silk", ".mp3", ".wav", ".ogg")
IMAGE_MIMES = ("image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp",
               "image/bmp", "image/x-ms-bmp")
VOICE_MIMES = ("audio/silk", "audio/x-silk", "audio/mpeg", "audio/mp3", "audio/wav",
               "audio/x-wav", "audio/wave", "audio/ogg")
SOFT_LIMITS = {1: 20 * 1024 * 1024, 2: 30 * 1024 * 1024, 3: 20 * 1024 * 1024}
HARD_LIMIT = 200 * 1024 * 1024


def detect_file_type(name, content_type=None):
    """Guess QQ file_type (1=image, 2=video, 3=voice, 4=file) from name or MIME.

    QQ only treats mp4 as video and silk/mp3/wav/ogg as voice; other formats
    (mov, flac, svg, ...) fall back to the generic file type (4).
    """
    ext = os.path.splitext(str(name or ""))[1].lower()
    if ext in IMAGE_EXTS:
        return 1
    if ext == ".mp4":
        return 2
    if ext in VOICE_EXTS:
        return 3
    mime = str(content_type or "").strip().lower()
    if mime in IMAGE_MIMES:
        return 1
    if mime == "video/mp4":
        return 2
    if mime in VOICE_MIMES:
        return 3
    return 4


def fit_file_type(file_type, size=None):
    """Apply QQ soft/hard limits: downgrade oversized media to file, reject > 200 MB."""
    if file_type not in (1, 2, 3, 4):
        file_type = 4
    if size is not None:
        if size > HARD_LIMIT:
            raise ApiError(850032, "file exceeds the 200 MB rich-media hard limit")
        limit = SOFT_LIMITS.get(file_type)
        if limit is not None and size > limit:
            return 4
    return file_type


# Chunked upload retry defaults from QQ's `upload_config` (upload_prepare reply).
UPLOAD_CONCURRENCY_DEFAULT = 1
UPLOAD_CONCURRENCY_MAX = 8
RETRY_TIMEOUT_DEFAULT = 300.0
RETRY_DELAY_DEFAULT = 1.0
# Errors worth retrying: network/refresh failures, upload timeouts, QQ-side
# 5xx, or the generic "file upload failed, please retry" business codes.
RETRYABLE_CODES = {12002, 100001, 850027, 40093001}
NON_RETRYABLE_CODES = {10000, 850018, 850019, 850031, 850032, 40093002}


def is_retryable_error(error):
    """Whether an upload error is transient enough to retry."""
    if isinstance(error, ApiError):
        code = error.code
        if code in NON_RETRYABLE_CODES:
            return False
        if code in RETRYABLE_CODES:
            return True
        if isinstance(code, int):
            return code >= 500 or code in (408, 429) or 50000000 <= code < 60000000
        return False
    return isinstance(error, (OSError, TimeoutError))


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
        resolved = file_type if file_type is not None else detect_file_type(file_name)
        body = {
            "file_type": fit_file_type(resolved, len(raw)),
            "file_name": file_name,
            "file_data": base64.b64encode(raw).decode("ascii"),
            "srv_send_msg": srv_send_msg,
        }
        return self.upload_files(kind, target, body)

    def _with_retry(self, action, description, retry_timeout=RETRY_TIMEOUT_DEFAULT,
                    retry_delay=RETRY_DELAY_DEFAULT, max_attempts=100):
        """Run `action`, retrying transient failures until retry_timeout elapses."""
        deadline = time.monotonic() + max(0.0, float(retry_timeout or 0))
        delay = max(0.05, float(retry_delay or 0))
        attempts = 0
        while True:
            attempts += 1
            try:
                return action()
            except Exception as error:
                if not is_retryable_error(error) or attempts >= max_attempts:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                self.log("retry {} (attempt {}, {})".format(description, attempts, error))
                time.sleep(min(delay, remaining))

    def upload_chunked(self, kind, target, data, file_name, file_type=None, timeout=None):
        """Full chunked upload: prepare -> PUT parts (concurrent per upload_config) -> part_finish -> merge."""
        if isinstance(data, str):
            raw = base64.b64decode(data)
        else:
            raw = bytes(data)
        _, prepare_path, finish_path = self._media_paths(kind, target)
        resolved = fit_file_type(
            file_type if file_type is not None else detect_file_type(file_name), len(raw))
        md5, sha1, md5_10m = file_hashes(raw)
        prepared = self._with_retry(
            lambda: self.call("POST", prepare_path, {
                "file_type": resolved,
                "file_name": file_name,
                "file_size": str(len(raw)),
                "md5": md5,
                "sha1": sha1,
                "md5_10m": md5_10m,
            }) or {},
            "upload prepare {}".format(file_name),
        ) or {}
        upload_id = prepared.get("upload_id")
        parts = sorted(prepared.get("parts") or [], key=lambda p: int(p.get("index", 0)))
        if not upload_id:
            raise ApiError(40093001, "upload_prepare returned no upload_id")
        config = prepared.get("upload_config") if isinstance(prepared.get("upload_config"), dict) else {}
        try:
            concurrency = int(config.get("concurrency") or UPLOAD_CONCURRENCY_DEFAULT)
        except (TypeError, ValueError):
            concurrency = UPLOAD_CONCURRENCY_DEFAULT
        concurrency = max(1, min(concurrency, UPLOAD_CONCURRENCY_MAX))
        try:
            retry_timeout = float(config["retry_timeout"]) if config.get("retry_timeout") is not None else RETRY_TIMEOUT_DEFAULT
        except (TypeError, ValueError):
            retry_timeout = RETRY_TIMEOUT_DEFAULT
        try:
            retry_delay = float(config["retry_delay"]) if config.get("retry_delay") is not None else RETRY_DELAY_DEFAULT
        except (TypeError, ValueError):
            retry_delay = RETRY_DELAY_DEFAULT
        part_timeout = max(float(timeout or 0), float(self.timeout or 0), 30.0)
        default_size = int(prepared.get("block_size") or 5 * 1024 * 1024)
        jobs = []
        offset = 0
        for part in parts:
            index = int(part.get("index", 0))
            size = int(part.get("block_size") or default_size)
            chunk = raw[offset:offset + size]
            offset += size
            jobs.append((index, chunk, part["presigned_url"]))

        def upload_part(job):
            index, chunk, presigned_url = job
            part_md5 = hashlib.md5(chunk).hexdigest()
            self._with_retry(
                lambda: self._put_presigned(presigned_url, chunk, timeout=part_timeout),
                "part {} upload".format(index), retry_timeout, retry_delay)
            self._with_retry(
                lambda: self.call("POST", finish_path, {
                    "upload_id": upload_id,
                    "part_index": index,
                    "block_size": str(len(chunk)),
                    "md5": part_md5,
                }),
                "part {} finish".format(index), retry_timeout, retry_delay)
            return index

        if concurrency == 1 or len(jobs) <= 1:
            for job in jobs:
                upload_part(job)
        else:
            pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="qbot-upload")
            failed = False
            futures = []
            try:
                futures = [pool.submit(upload_part, job) for job in jobs]
                for future in as_completed(futures):
                    future.result()
            except Exception:
                failed = True
                raise
            finally:
                if failed:
                    for future in futures:
                        future.cancel()
                pool.shutdown(wait=not failed, cancel_futures=True)
        return self._with_retry(
            lambda: self.upload_files(kind, target, {
                "file_type": resolved,
                "file_name": file_name,
                "upload_id": upload_id,
                "srv_send_msg": False,
            }),
            "upload merge {}".format(file_name), retry_timeout, retry_delay)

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
        guessed = fit_file_type(guessed, len(raw))
        if (force_chunked or len(raw) > DIRECT_LIMIT) and not srv_send_msg:
            return self.upload_chunked(kind, target, raw, file_name, guessed)
        return self.upload_data(kind, target, raw, file_name, guessed, srv_send_msg)
