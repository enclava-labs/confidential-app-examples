#!/usr/bin/env python3
"""hello-tee — the smallest Enclava app.

One page, `/health`, and the in-pod attestation sidecar's verified claims
rendered server-side, plus two streaming endpoints (`/stream`, `/ws`) for
checking long-lived connections. No storage, no secrets — just enough to prove the loop:
build → sign → create → deploy → claim → serve.

The sidecar (http://127.0.0.1:8081 inside the guest) is reachable only from the
workload, so the page fetches it server-side. What the page shows is a CLAIM;
the proof is `enclava verify <origin> --policy <yours>` — see the README.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import select
import socket
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

PORT = int(os.environ.get("PORT", "8080"))
PROXY = os.environ.get("ATTESTATION_PROXY", "http://127.0.0.1:8081")
HERE = Path(__file__).resolve().parent
INDEX = HERE / "index.html"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_STREAM_SECONDS = 3600
WS_CLOSE_NORMAL = bytes([0x88, 2]) + (1000).to_bytes(2, "big")
# Each stream holds a thread; beyond this many the endpoints answer 503, so
# streams cannot starve /health.
STREAMS = threading.BoundedSemaphore(16)
WRITE_TIMEOUT = 10


def fetch(path: str, timeout: float = 2.0):
    """GET <proxy><path> as JSON. Never raises — {"_error": ...} degrades the
    card gracefully (e.g. no sidecar when running locally, /status 404s in
    auto-unlock mode)."""
    try:
        with urllib.request.urlopen(f"{PROXY}{path}", timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as e:  # one net for all failures; demo only.
        return {"_error": f"{type(e).__name__}: {e}"}


def take_frames(pending: bytearray) -> list[tuple[int, bytes]]:
    """Remove the complete client frames from `pending` and return them as
    (opcode, payload); an incomplete frame stays for the next call. Client
    frames must be masked and, here, at most 125 bytes."""
    frames = []
    while len(pending) >= 2:
        length = pending[1] & 0x7F
        if not pending[1] & 0x80:
            raise ValueError(1002)  # protocol error: client frames are masked
        if length > 125:
            raise ValueError(1009)  # too big for this endpoint
        if len(pending) < 6 + length:
            break
        mask, data = pending[2:6], pending[6 : 6 + length]
        frames.append((pending[0] & 0x0F, bytes(c ^ mask[i % 4] for i, c in enumerate(data))))
        del pending[: 6 + length]
    return frames


class H(BaseHTTPRequestHandler):
    server_version = "hello-tee"

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/health":
            self._send(200, b"ok", "text/plain")
        elif path == "/":
            payload = {
                "attestation_info": fetch("/v1/attestation/info"),
                "ownership_status": fetch("/status"),
                "guest": {"hostname": socket.gethostname()},
            }
            page = INDEX.read_text().replace("__PAYLOAD__", json.dumps(payload))
            self._send(200, page.encode(), "text/html; charset=utf-8")
        elif path == "/client":
            # Only these four keys — never echo other headers or cookies.
            seen = {
                "x_forwarded_for": self._header("X-Forwarded-For"),
                "forwarded": self._header("Forwarded"),
                "x_real_ip": self._header("X-Real-IP"),
                "peer": self.client_address[0],
            }
            self._send(200, json.dumps(seen).encode(), "application/json", "no-store")
        elif path == "/stream":
            self._stream_events(self._seconds())
        elif path == "/ws":
            self._stream_websocket(self._seconds())
        elif path == "/slow":
            self._slow(self._seconds())
        else:
            self._send(404, b"not found", "text/plain")

    def _seconds(self) -> int:
        try:
            wanted = int(parse_qs(urlsplit(self.path).query).get("seconds", ["30"])[0])
        except ValueError:
            wanted = 30
        return max(1, min(wanted, MAX_STREAM_SECONDS))

    def _slow(self, seconds: int) -> None:
        """Sends nothing for `seconds`, then a complete response."""
        if not STREAMS.acquire(blocking=False):
            self._send(503, b"too many streams", "text/plain")
            return
        try:
            time.sleep(seconds)
            body = json.dumps({"waited_seconds": seconds}).encode()
            self._send(200, body, "application/json", "no-store")
        except OSError:
            pass  # the client went away
        finally:
            STREAMS.release()

    def _stream_events(self, seconds: int) -> None:
        """Server-sent events: one numbered event a second, then `done`."""
        if not STREAMS.acquire(blocking=False):
            self._send(503, b"too many streams", "text/plain")
            return
        try:
            self.connection.settimeout(WRITE_TIMEOUT)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            for n in range(seconds):
                self.wfile.write(f"data: {n}\n\n".encode())
                self.wfile.flush()
                time.sleep(1)
            self.wfile.write(b"event: done\ndata: done\n\n")
            self.wfile.flush()
        except OSError:
            pass  # the client went away or stopped reading
        finally:
            STREAMS.release()

    def _websocket_accept(self) -> str | None:
        """The Sec-WebSocket-Accept value, or None if this is not a valid
        version 13 upgrade request."""
        key = self.headers.get("Sec-WebSocket-Key", "")
        tokens = [t.strip().lower() for t in (self._header("Connection") or "").split(",")]
        try:
            key_ok = len(base64.b64decode(key, validate=True)) == 16
        except ValueError:
            key_ok = False
        if (
            self.headers.get("Upgrade", "").lower() != "websocket"
            or "upgrade" not in tokens
            or self.headers.get("Sec-WebSocket-Version") != "13"
            or not key_ok
        ):
            return None
        return base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()

    def _stream_websocket(self, seconds: int) -> None:
        """WebSocket: one numbered text frame a second, then a close frame (status 1000).
        Pings are answered; any other frame from the client is ignored."""
        accept = self._websocket_accept()
        if accept is None:
            self._send(400, b"websocket upgrade required", "text/plain")
            return
        if not STREAMS.acquire(blocking=False):
            self._send(503, b"too many streams", "text/plain")
            return
        self.close_connection = True
        sock = self.connection
        try:
            sock.settimeout(WRITE_TIMEOUT)
            # Written by hand: the handler's default status line is HTTP/1.0.
            self.wfile.write(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept.encode() + b"\r\n\r\n"
            )
            self.wfile.flush()
            # Client bytes are read from the socket into one buffer; anything
            # the request parser already buffered comes first.
            sock.setblocking(False)
            try:
                pending = bytearray(self.rfile.read1(65536) or b"")
            except BlockingIOError:
                pending = bytearray()
            sock.settimeout(WRITE_TIMEOUT)
            for n in range(seconds):
                text = str(n).encode()
                sock.sendall(bytes([0x81, len(text)]) + text)
                until = time.monotonic() + 1
                while True:
                    for opcode, payload in take_frames(pending):
                        if opcode == 0x9:  # ping -> pong
                            sock.sendall(bytes([0x8A, len(payload)]) + payload)
                        elif opcode == 0x8:  # close -> close, and stop
                            sock.sendall(WS_CLOSE_NORMAL)
                            return
                    left = until - time.monotonic()
                    if left <= 0 or not select.select([sock], [], [], left)[0]:
                        break
                    data = sock.recv(4096)
                    if not data:
                        return
                    pending += data
            sock.sendall(WS_CLOSE_NORMAL)
            # Closing handshake: give the client up to two seconds to answer
            # with its own close frame before the socket is closed.
            until = time.monotonic() + 2
            while (left := until - time.monotonic()) > 0 and select.select([sock], [], [], left)[0]:
                data = sock.recv(4096)
                if not data:
                    break
                pending += data
                if any(opcode == 0x8 for opcode, _ in take_frames(pending)):
                    break
        except ValueError as refused:
            # A frame this endpoint does not take: close with its status code.
            try:
                sock.sendall(bytes([0x88, 2]) + int(refused.args[0]).to_bytes(2, "big"))
            except OSError:
                pass
        except OSError:
            pass  # the client went away or stopped reading
        finally:
            STREAMS.release()

    def _header(self, name: str) -> str | None:
        # A proxy may add a second header line instead of appending to the
        # first; join them all so none is hidden.
        values = self.headers.get_all(name)
        return ", ".join(values) if values else None

    def _send(self, code: int, body: bytes, ctype: str, cache: str | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if cache:
            self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # enclava relays logs encrypted; keep stderr quiet.
        pass


if __name__ == "__main__":
    print(f"hello-tee listening on 0.0.0.0:{PORT} (proxy={PROXY})", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
