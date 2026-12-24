"""QQ official bot scan-to-bind (QR onboard), standard library only.

Protocol (QQBot Connector 1.2.0 / q.qq.com lite bind task):
    1. Generate a random 32-byte AES-256 key (base64).
    2. POST https://q.qq.com/lite/create_bind_task {"key": <key>} -> task_id
    3. Show QR for https://q.qq.com/qqbot/openclaw/connect.html?task_id=...
    4. Poll POST /lite/poll_bind_result {"task_id": ...} every 2s:
       status 0/1 waiting, 2 completed, 3 expired.
    5. On completion decrypt bot_encrypt_secret (base64 IV(12)||ct||tag(16))
       with the AES-256 key -> AppSecret; response also gives bot_appid and
       user_openid (the scanner).

Scanning only obtains credentials; IP allowlist, intents and permissions still
need to be configured on the QQ Open Platform.
"""

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .crypto import decrypt_bot_secret, generate_bind_key
from .qrcode import encode as qr_encode, to_ascii, to_svg

PORTAL_HOST = os.environ.get("QQ_PORTAL_HOST", "q.qq.com")
CREATE_PATH = "/lite/create_bind_task"
POLL_PATH = "/lite/poll_bind_result"
QR_TEMPLATE = "https://q.qq.com/qqbot/openclaw/connect.html?task_id={task_id}&_wv=2&source=miyu-qbot"

NONE, PENDING, COMPLETED, EXPIRED = 0, 1, 2, 3
POLL_INTERVAL = 2.0
DEFAULT_TIMEOUT = 600.0
MAX_REFRESHES = 3


class OnboardError(Exception):
    pass


def _portal_post(path, payload, timeout=10.0):
    url = "https://" + PORTAL_HOST + path
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={
        "Content-Type": "application/json",
        "Accept": "application/json",  # q.qq.com returns an anti-bot JS page otherwise
        "User-Agent": "miyu-qbot/1.1.2",
    }, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, ValueError) as error:
        raise OnboardError("{} failed: {}".format(path, error)) from error
    if body.get("retcode") not in (0, None):
        raise OnboardError("{}: {}".format(path, body.get("msg") or body))
    return body


def create_bind_task():
    """Return (task_id, aes_key_base64)."""
    key = generate_bind_key()
    body = _portal_post(CREATE_PATH, {"key": key})
    task_id = (body.get("data") or {}).get("task_id")
    if not task_id:
        raise OnboardError("create_bind_task: missing task_id")
    return task_id, key


def poll_bind_result(task_id):
    """Return (status, app_id, encrypted_secret, user_openid)."""
    body = _portal_post(POLL_PATH, {"task_id": task_id})
    data = body.get("data") or {}
    return (int(data.get("status", 0)), str(data.get("bot_appid") or ""),
            data.get("bot_encrypt_secret") or "", str(data.get("user_openid") or ""))


def build_connect_url(task_id):
    return QR_TEMPLATE.format(task_id=urllib.parse.quote(task_id))


def render_qr(url, as_svg=False, scale=8):
    """Return SVG or terminal ASCII for the given connect URL."""
    matrix = qr_encode(url)
    return to_svg(matrix, scale=scale) if as_svg else to_ascii(matrix)


def credentials_path():
    base = os.environ.get("MIYU_CONFIG_DIR")
    if not base:
        base = os.path.join(os.path.expanduser("~"), ".miyu", "etc", "miyu-qbot")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "credentials.json")


def save_credentials(app_id, client_secret, user_openid="", log=None):
    """Persist scanned credentials to MIYU_CONFIG_DIR/credentials.json (0600)."""
    path = credentials_path()
    payload = {"app_id": str(app_id), "app_secret": str(client_secret),
               "user_openid": str(user_openid), "bound_at": time.time()}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    if log:
        log("credentials saved to {}".format(path))
    return path


def load_credentials():
    path = credentials_path()
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if data.get("app_id") and data.get("app_secret"):
            return data
    except (OSError, ValueError):
        pass
    return None


def clear_credentials():
    path = credentials_path()
    if os.path.isfile(path):
        os.remove(path)
        return True
    return False


def pair(timeout=DEFAULT_TIMEOUT, on_qr=None, on_status=None, log=None,
         poll_interval=POLL_INTERVAL, max_refreshes=MAX_REFRESHES, stop_event=None):
    """Run the full QR bind flow synchronously.

    `on_qr(url, task_id)` is called when a QR is ready.
    `on_status(status, message)` is called on progress.
    Returns {"app_id", "app_secret", "user_openid"} or None on failure/expiry.
    """
    log = log or (lambda msg: None)
    on_qr = on_qr or (lambda url, task_id: None)
    on_status = on_status or (lambda status, message: None)
    deadline = time.monotonic() + timeout
    for refresh in range(max_refreshes + 1):
        if stop_event and stop_event.is_set():
            return None
        try:
            task_id, aes_key = create_bind_task()
        except OnboardError as error:
            log("create_bind_task failed: {}".format(error))
            on_status("error", str(error))
            return None
        url = build_connect_url(task_id)
        log("QR ready: {}".format(url))
        on_qr(url, task_id)
        while time.monotonic() < deadline:
            if stop_event and stop_event.is_set():
                return None
            try:
                status, app_id, encrypted, user_openid = poll_bind_result(task_id)
            except OnboardError:
                time.sleep(poll_interval)
                continue
            if status == COMPLETED:
                try:
                    client_secret = decrypt_bot_secret(encrypted, aes_key)
                except (ValueError, TypeError, UnicodeDecodeError) as error:
                    log("decrypt bot_encrypt_secret failed: {}".format(error))
                    on_status("error", "failed to decrypt credentials")
                    return None
                log("QR bound: app_id={}".format(app_id))
                on_status("completed", "AppID {}".format(app_id))
                result = {"app_id": app_id, "app_secret": client_secret, "user_openid": user_openid}
                save_credentials(app_id, client_secret, user_openid, log=log)
                return result
            if status == EXPIRED:
                if refresh >= max_refreshes:
                    on_status("expired", "QR code expired")
                    return None
                log("QR expired, refreshing ({}/{})".format(refresh + 1, max_refreshes))
                on_status("expired", "QR code expired, refreshing")
                break
            time.sleep(poll_interval)
        else:
            on_status("timeout", "QR pairing timed out")
            return None
    return None


class PairSession:
    """Background QR pairing session, usable from an extension tool."""

    def __init__(self, log=None):
        self.log = log or (lambda msg: None)
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.task_id = None
        self.url = None
        self.qr_svg = None
        self.qr_ascii = None
        self.state = "idle"   # idle | waiting | completed | expired | error | cancelled
        self.message = ""
        self.result = None

    def start(self, timeout=DEFAULT_TIMEOUT):
        with self.lock:
            if self.thread and self.thread.is_alive() and self.state != "cancelled":
                return {"state": self.state, "url": self.url, "qr_svg": self.qr_svg}
            # A new generation gets its own stop event: clearing a cancelled
            # session's event would revive the old worker thread.
            self._generation = getattr(self, "_generation", 0) + 1
            generation = self._generation
            stop_event = threading.Event()
            self.stop_event = stop_event
            self.state = "waiting"
            self.message = "waiting for QR scan"
            self.url = None
            self.task_id = None
            self.qr_svg = None
            self.qr_ascii = None
            self.result = None

        def stale():
            return self._generation != generation or stop_event.is_set()

        def on_qr(url, task_id):
            with self.lock:
                if stale():
                    return
                self.url = url
                self.task_id = task_id
                self.qr_svg = render_qr(url, as_svg=True)
                self.qr_ascii = render_qr(url, as_svg=False)
                self.state = "waiting"

        def on_status(status, message):
            with self.lock:
                if stale():
                    return
                self.message = message
                if status in ("expired", "timeout", "error"):
                    self.state = status

        def worker():
            try:
                result = pair(timeout=timeout, on_qr=on_qr, on_status=on_status,
                              log=self.log, stop_event=stop_event)
                with self.lock:
                    if self._generation != generation:
                        return
                    if result:
                        self.result = result
                        self.state = "completed"
                        self.message = "AppID {}".format(result.get("app_id") or "")
            except Exception as error:
                with self.lock:
                    if self._generation == generation and not stop_event.is_set():
                        self.state = "error"
                        self.message = str(error)

        self.thread = threading.Thread(target=worker, name="qbot-pair", daemon=True)
        self.thread.start()
        return self.info()

    def cancel(self):
        with self.lock:
            self.stop_event.set()
            self.state = "cancelled"
            self.message = "cancelled"
        return self.info()

    def info(self, include_qr=False):
        with self.lock:
            data = {"state": self.state, "message": self.message, "url": self.url,
                    "task_id": self.task_id, "app_id": (self.result or {}).get("app_id"),
                    "active": bool(self.thread and self.thread.is_alive())}
            if include_qr:
                data["qr_svg"] = self.qr_svg
                data["qr_ascii"] = self.qr_ascii
            return data
