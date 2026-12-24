"""QQ Official Bot API v2 HTTP client (Python standard library only).

Docs: https://bot.q.qq.com/wiki/develop/api-v2/
"""

import json
import threading
import time
import urllib.error
import urllib.request

PROD_API = "https://api.bot.qq.com"
SANDBOX_API = "https://sandbox.api.sgroup.qq.com"
TOKEN_URL = "https://api.bot.qq.com/app/getAppAccessToken"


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
                  msg_type=0, markdown=None, media=None, keyboard=None, is_wakeup=False):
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
