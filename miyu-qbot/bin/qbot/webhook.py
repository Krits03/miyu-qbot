"""QQ official bot Webhook (HTTP callback) transport, standard library only.

Protocol (https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/event-emit/webhook.html):
    - Platform POSTs JSON payloads to an HTTPS callback address.
    - Every request carries X-Signature-Ed25519 (hex) and X-Signature-Timestamp;
      signature is Ed25519 over timestamp + raw body, seeded from AppSecret.
    - op=13: callback URL validation -> reply {"plain_token", "signature"},
      where signature = hex(Ed25519(event_ts + plain_token)).
    - op=0 : event dispatch -> reply {"op": 12, "d": 0} (d=1 asks for retry).
    - op=1 : heartbeat -> reply {"op": 11, "d": seq}.
"""

import json
import queue
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .crypto import webhook_sign, webhook_verify

MAX_BODY = 1024 * 1024  # 1 MiB; webhook payloads are far smaller


class WebhookServer:
    """Threaded HTTP(S) server receiving QQ webhook callbacks."""

    def __init__(self, secret, host, port, path, on_dispatch, log=None,
                 certfile=None, keyfile=None, on_ready=None):
        self.secret = secret
        self.host = host
        self.port = int(port)
        self.path = path if path.startswith("/") else "/" + path
        self.on_dispatch = on_dispatch
        self.on_ready = on_ready or (lambda: None)
        self.log = log or (lambda msg: None)
        self.certfile = certfile or None
        self.keyfile = keyfile or None
        self._httpd = None
        self._thread = None
        self._events = queue.Queue()
        self._worker = None
        self._stop = threading.Event()
        self._seen = set()
        self._seen_order = []

    # Lifecycle ---------------------------------------------------------

    def start(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass  # keep stderr for meaningful logs

            def _send(self, status, payload=None, content_type="application/json; charset=utf-8"):
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if raw:
                    self.wfile.write(raw)

            def do_GET(self):
                if self.path.split("?")[0] == server.path:
                    self._send(200, {"ok": True, "service": "miyu-qbot webhook"})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                if self.path.split("?")[0] != server.path:
                    self._send(404, {"error": "not found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    self._send(400, {"error": "bad content-length"})
                    return
                if length <= 0 or length > MAX_BODY:
                    self._send(413 if length > MAX_BODY else 400, {"error": "bad body size"})
                    return
                body = self.rfile.read(length)
                signature = self.headers.get("X-Signature-Ed25519", "")
                timestamp = self.headers.get("X-Signature-Timestamp", "")
                if not signature or not timestamp or not webhook_verify(server.secret, timestamp, body, signature):
                    server.log("webhook signature verification failed")
                    self._send(401, {"error": "invalid signature"})
                    return
                try:
                    payload = json.loads(body.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    self._send(400, {"error": "invalid json"})
                    return
                op = payload.get("op")
                data = payload.get("d") or {}
                # Callback URL validation (op=13)
                if op == 13:
                    plain = data.get("plain_token") or ""
                    event_ts = data.get("event_ts") or ""
                    sig = webhook_sign(server.secret, (str(event_ts) + str(plain)).encode("utf-8"))
                    self._send(200, {"plain_token": plain, "signature": sig})
                    return
                # Heartbeat (op=1) -> op=11
                if op == 1:
                    seq = data if isinstance(data, (int, float)) else 0
                    self._send(200, {"op": 11, "d": int(seq)})
                    return
                # Event dispatch (op=0) -> HTTP callback ACK (op=12)
                if op == 0:
                    event_id = payload.get("id")
                    if event_id and not server._mark_seen(event_id):
                        self._send(200, {"op": 12, "d": 0})
                        return
                    server._events.put(payload)
                    self._send(200, {"op": 12, "d": 0})
                    return
                self._send(200, {"op": 12, "d": 0})

        try:
            self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
            self._httpd.daemon_threads = True
        except OSError as error:
            raise RuntimeError("webhook listen {}:{} failed: {}".format(self.host, self.port, error)) from error
        if self.certfile and self.keyfile:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=self.certfile, keyfile=self.keyfile)
            self._httpd.socket = ctx.wrap_socket(self._httpd.socket, server_side=True)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="qbot-webhook", daemon=True)
        self._thread.start()
        self._worker = threading.Thread(target=self._worker_loop, name="qbot-webhook-events", daemon=True)
        self._worker.start()
        self.log("webhook listening on {}://{}:{}{}".format(
            "https" if (self.certfile and self.keyfile) else "http", self.host, self.port, self.path))
        try:
            self.on_ready()
        except Exception as error:
            self.log("webhook on_ready error: {}".format(error))
        return self

    def stop(self):
        self._stop.set()
        self._events.put(None)
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        self._thread = None
        self._worker = None

    # Internals ---------------------------------------------------------

    def _mark_seen(self, event_id):
        if event_id in self._seen:
            return False
        self._seen.add(event_id)
        self._seen_order.append(event_id)
        if len(self._seen_order) > 5000:
            old = self._seen_order.pop(0)
            self._seen.discard(old)
        return True

    def _worker_loop(self):
        while not self._stop.is_set():
            try:
                payload = self._events.get(timeout=1.0)
            except queue.Empty:
                continue
            if payload is None:
                break
            try:
                self.on_dispatch(payload.get("t"), payload.get("d") or {}, payload)
            except Exception as error:
                self.log("webhook dispatch error: {}".format(error))

    def status(self):
        return {
            "running": self._httpd is not None,
            "host": self.host,
            "port": self.port,
            "path": self.path,
            "tls": bool(self.certfile and self.keyfile),
            "url": "{}://{}:{}{}".format("https" if (self.certfile and self.keyfile) else "http",
                                         self.host, self.port, self.path),
        }
