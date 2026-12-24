"""Minimal RFC 6455 WebSocket client for the QQ official bot gateway.

Standard library only, no third-party dependency. Handles masking, fragmentation,
ping/pong, heartbeat, Identify and Resume.
"""

import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import threading
import time
from urllib.parse import urlparse


class GatewayError(Exception):
    pass


class WebSocket:
    """A tiny blocking WebSocket client over a TLS socket."""

    def __init__(self, url, timeout=20.0):
        parsed = urlparse(url)
        if parsed.scheme not in ("wss", "ws"):
            raise GatewayError("unsupported websocket scheme: " + parsed.scheme)
        self.host = parsed.hostname
        self.port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        self.path = (parsed.path or "/")
        if parsed.query:
            self.path += "?" + parsed.query
        self.secure = parsed.scheme == "wss"
        self.timeout = timeout
        self.sock = None

    def connect(self):
        raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        if self.secure:
            ctx = ssl.create_default_context()
            raw = ctx.wrap_socket(raw, server_hostname=self.host)
        raw.settimeout(self.timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            "GET {} HTTP/1.1\r\n"
            "Host: {}:{}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: {}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).format(self.path, self.host, self.port, key)
        raw.sendall(request.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = raw.recv(4096)
            if not chunk:
                raise GatewayError("websocket handshake closed")
            buf += chunk
        head, rest = buf.split(b"\r\n\r\n", 1)
        lines = head.decode("iso-8859-1").split("\r\n")
        if not lines[0].startswith("HTTP/1.1 101"):
            raise GatewayError("websocket handshake failed: " + lines[0])
        accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        got = ""
        for line in lines[1:]:
            if line.lower().startswith("sec-websocket-accept:"):
                got = line.split(":", 1)[1].strip()
        if got != accept:
            raise GatewayError("websocket accept mismatch")
        self.sock = raw
        self._buf = rest
        return self

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def set_timeout(self, seconds):
        """Change the socket read timeout after the handshake."""
        self.timeout = seconds
        if self.sock is not None:
            self.sock.settimeout(seconds)

    def _read_exact(self, count):
        while len(self._buf) < count:
            chunk = self.sock.recv(max(4096, count - len(self._buf)))
            if not chunk:
                raise GatewayError("websocket closed")
            self._buf += chunk
        out, self._buf = self._buf[:count], self._buf[count:]
        return out

    def send(self, text, opcode=1):
        payload = text.encode("utf-8") if isinstance(text, str) else text
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv(self):
        """Return (opcode, payload). Text frames are reassembled; None on clean close."""
        fragments = []
        frag_opcode = None
        while True:
            first, second = self._read_exact(2)
            fin = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else None
            payload = self._read_exact(length)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:  # Close
                return None, None
            if opcode == 0x9:  # Ping
                self.send(payload, opcode=0xA)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x1, 0x2):
                frag_opcode = opcode
                fragments = [payload]
            elif opcode == 0x0:
                fragments.append(payload)
            else:
                continue
            if fin:
                data = b"".join(fragments)
                return frag_opcode, (data.decode("utf-8", "replace") if frag_opcode == 1 else data)


class GatewayClient:
    """QQ gateway protocol: Hello -> Identify/Resume -> Heartbeat -> Dispatch."""

    def __init__(self, api, intents, on_dispatch, on_ready=None, log=None):
        self.api = api
        self.intents = intents
        self.on_dispatch = on_dispatch
        self.on_ready = on_ready or (lambda data: None)
        self.log = log or (lambda msg: None)
        self._stop = threading.Event()
        self._ws = None
        self.session_id = None
        self.seq = None
        self.bot_id = None
        self.heartbeat_interval = 45.0
        self.ready = threading.Event()

    def stop(self):
        self._stop.set()
        if self._ws is not None:
            self._ws.close()

    def _send(self, op, data, ws=None):
        ws = ws or self._ws
        ws.send(json.dumps({"op": op, "d": data}, ensure_ascii=False))

    def _heartbeat_loop(self, ws):
        while not self._stop.is_set() and self._ws is ws:
            self._stop.wait(self.heartbeat_interval)
            if self._stop.is_set() or self._ws is not ws:
                break
            try:
                self._send(1, self.seq, ws)
            except Exception as error:
                self.log("heartbeat failed: {}".format(error))
                break

    def _read_timeout(self):
        """Socket read timeout: at least two heartbeat intervals plus slack.

        The socket timeout used for the handshake (20 s) is shorter than the
        45 s heartbeat interval, which made recv() time out and reconnect
        every 20 seconds while the connection was healthy.
        """
        return max(self.heartbeat_interval * 2.0 + 15.0, 60.0)

    def run(self):
        delay = 1.0
        while not self._stop.is_set():
            ws = None
            try:
                info = self.api.gateway()
                url = info.get("url")
                if not url:
                    raise GatewayError("gateway returned no url")
                ws = WebSocket(url).connect()
                self._ws = ws
                self.log("connected to gateway")
                self._handshake(ws)
                delay = 1.0
                threading.Thread(target=self._heartbeat_loop, args=(ws,), daemon=True).start()
                while not self._stop.is_set() and self._ws is ws:
                    opcode, text = ws.recv()
                    if text is None:
                        self.log("gateway closed the connection")
                        break
                    try:
                        message = json.loads(text)
                    except ValueError:
                        continue
                    self._handle(message, ws)
            except Exception as error:
                self.log("gateway error: {}".format(error))
            finally:
                if self._ws is ws:
                    self._ws = None
                if ws is not None:
                    ws.close()
            if self._stop.is_set():
                break
            self._stop.wait(delay)
            delay = min(delay * 2, 30.0)

    def _handshake(self, ws):
        opcode, text = ws.recv()
        if opcode != 1 or not text:
            raise GatewayError("expected Hello")
        hello = json.loads(text)
        if hello.get("op") != 10:
            raise GatewayError("expected op 10 Hello, got {}".format(hello.get("op")))
        self.heartbeat_interval = max(1.0, (hello["d"].get("heartbeat_interval") or 45000) / 1000.0)
        if self.session_id and self.seq is not None:
            self.log("resuming session {}".format(self.session_id))
            self._send(6, {
                "token": "QQBot " + self.api.token(),
                "session_id": self.session_id,
                "seq": self.seq,
            }, ws)
        else:
            self.log("identifying with intents {}".format(self.intents))
            self._send(2, {
                "token": "QQBot " + self.api.token(),
                "intents": self.intents,
                "shard": [0, 1],
                "properties": {"$os": "linux", "$browser": "miyu-qbot", "$device": "miyu-qbot"},
            }, ws)
        # Wait for READY / RESUMED / Invalid Session
        deadline = time.time() + 15
        while time.time() < deadline:
            opcode, text = ws.recv()
            if text is None:
                raise GatewayError("closed during handshake")
            message = json.loads(text)
            op = message.get("op")
            if op == 0 and message.get("t") in ("READY", "RESUMED"):
                data = message["d"] or {}
                if message["t"] == "READY":
                    self.session_id = data.get("session_id")
                    user = data.get("user") or {}
                    self.bot_id = user.get("id")
                    self.seq = message.get("s", 1)
                    self.on_ready(data)
                self.ready.set()
                self.log("gateway {} (bot {})".format(message["t"], self.bot_id))
                # The handshake used a short timeout; the read loop must be
                # patient enough for heartbeat intervals.
                ws.set_timeout(self._read_timeout())
                return
            if op == 9:  # Invalid Session
                self.session_id = None
                self.seq = None
                raise GatewayError("invalid session, re-identifying")
            if op == 7:
                raise GatewayError("reconnect requested during handshake")
            self._handle(message, ws)
        raise GatewayError("handshake timed out")

    def _handle(self, message, ws):
        op = message.get("op")
        if op == 0:
            if message.get("s") is not None:
                self.seq = message["s"]
            event = message.get("t")
            data = message.get("d")
            if event == "READY":
                self.session_id = (data or {}).get("session_id")
                self.bot_id = ((data or {}).get("user") or {}).get("id")
                self.on_ready(data or {})
                self.ready.set()
            elif event == "RESUMED":
                self.ready.set()
            if self.ready.is_set():
                try:
                    self.on_dispatch(event, data, message)
                except Exception as error:
                    self.log("dispatch handler error: {}".format(error))
        elif op == 1:
            self._send(1, self.seq, ws)
        elif op == 7:
            self.session_id = None
            self.seq = None
            raise GatewayError("server requested reconnect")
        elif op == 9:
            self.session_id = None
            self.seq = None
            raise GatewayError("invalid session")
        elif op == 11:
            pass
