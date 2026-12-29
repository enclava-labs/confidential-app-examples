#!/usr/bin/env python3
"""hello-tee HTTP contract: health, page + injected payload, /client, /stream, /ws, 404."""
from __future__ import annotations

import http.client
import json
import select
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import server


def start() -> tuple[ThreadingHTTPServer, str]:
    # No sidecar on this host → fetch() degrades to {"_error": ...} cards.
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


class Contract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd, cls.base = start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def test_health(self):
        with urllib.request.urlopen(f"{self.base}/health") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.read(), b"ok")

    def test_stream_sends_events_one_at_a_time_then_done(self):
        with urllib.request.urlopen(f"{self.base}/stream?seconds=2", timeout=10) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers["Content-Type"], "text/event-stream")
            started = time.monotonic()
            self.assertEqual(r.fp.read(9), b"data: 0\n\n")
            self.assertLess(time.monotonic() - started, 0.9)  # not held back
            first = time.monotonic()
            self.assertEqual(r.fp.read(9), b"data: 1\n\n")
            self.assertGreater(time.monotonic() - first, 0.5)  # a second apart
            self.assertEqual(r.read(), b"event: done\ndata: done\n\n")

    def _upgrade(self, path: str, **override) -> http.client.HTTPResponse:
        host, port = self.base.removeprefix("http://").split(":")
        conn = http.client.HTTPConnection(host, int(port), timeout=10)
        self.addCleanup(conn.close)
        headers = {"Upgrade": "websocket", "Connection": "keep-alive, Upgrade",
                   "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", "Sec-WebSocket-Version": "13"}
        headers.update(override)
        conn.request("GET", path, headers={k: v for k, v in headers.items() if v is not None})
        r = conn.getresponse()
        r.sock = conn.sock
        return r

    def test_websocket_sends_frames_one_at_a_time_then_close(self):
        r = self._upgrade("/ws?seconds=2")
        self.assertEqual((r.status, r.version), (101, 11))
        self.assertEqual(r.headers["Sec-WebSocket-Accept"], "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
        started = time.monotonic()
        self.assertEqual(r.fp.read(3), b"\x81\x010")
        self.assertLess(time.monotonic() - started, 0.9)  # not held back
        first = time.monotonic()
        self.assertEqual(r.fp.read(3), b"\x81\x011")
        self.assertGreater(time.monotonic() - first, 0.5)  # a second apart
        self.assertEqual(r.fp.read(4), b"\x88\x02\x03\xe8")

    def test_websocket_answers_ping_and_close(self):
        r = self._upgrade("/ws?seconds=30")
        self.assertEqual(r.fp.read(3), b"\x81\x010")
        mask = b"\x01\x02\x03\x04"
        ping = b"\x89\x82" + mask + bytes(c ^ mask[i] for i, c in enumerate(b"hi"))
        # Two pings in one write, then one split across two writes.
        r.sock.sendall(ping + ping + ping[:3])
        self.assertEqual(r.fp.read(8), b"\x8a\x02hi\x8a\x02hi")
        r.sock.sendall(ping[3:])
        self.assertEqual(r.fp.read(4), b"\x8a\x02hi")
        r.sock.sendall(b"\x88\x80" + mask)
        self.assertEqual(r.fp.read(4), b"\x88\x02\x03\xe8")

    def test_websocket_accepts_connection_tokens_on_separate_lines(self):
        host, port = self.base.removeprefix("http://").split(":")
        with socket.create_connection((host, int(port)), timeout=10) as s:
            s.sendall(b"GET /ws?seconds=1 HTTP/1.1\r\nHost: x\r\nConnection: keep-alive\r\n"
                      b"Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
                      b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n")
            self.assertTrue(s.recv(64).startswith(b"HTTP/1.1 101 "))

    def test_websocket_closes_with_1009_on_a_large_frame(self):
        r = self._upgrade("/ws?seconds=30")
        self.assertEqual(r.fp.read(3), b"\x81\x010")
        r.sock.sendall(b"\x81\xfe\x00\x7e" + b"\x00" * 4 + b"x" * 126)
        self.assertEqual(r.fp.read(4), b"\x88\x02\x03\xf1")

    def test_websocket_closes_with_1002_on_an_unmasked_frame(self):
        r = self._upgrade("/ws?seconds=30")
        self.assertEqual(r.fp.read(3), b"\x81\x010")
        r.sock.sendall(b"\x89\x00")
        self.assertEqual(r.fp.read(4), b"\x88\x02\x03\xea")

    def test_websocket_waits_for_the_close_reply(self):
        r = self._upgrade("/ws?seconds=1")
        self.assertEqual(r.fp.read(7), b"\x81\x010\x88\x02\x03\xe8")
        sent = time.monotonic()
        # Nothing arrives and the socket stays open while the server waits.
        self.assertEqual(select.select([r.sock], [], [], 0.5)[0], [])
        r.sock.sendall(b"\x88\x80\x01\x02\x03\x04")
        self.assertEqual(r.fp.read(1), b"")  # then the server closes
        self.assertLess(time.monotonic() - sent, 1.5)

    def test_websocket_refuses_incomplete_upgrades(self):
        for override in ({"Upgrade": None}, {"Connection": "keep-alive"},
                         {"Sec-WebSocket-Version": "8"}, {"Sec-WebSocket-Key": "short"}):
            self.assertEqual(self._upgrade("/ws", **override).status, 400, override)

    def test_slow_answers_only_after_the_wait(self):
        began = time.monotonic()
        with urllib.request.urlopen(self.base + "/slow?seconds=2", timeout=10) as r:
            body = json.loads(r.read())
        self.assertGreaterEqual(time.monotonic() - began, 2)
        self.assertEqual(body, {"waited_seconds": 2})

    def test_streams_beyond_the_limit_get_503(self):
        held = [server.STREAMS.acquire(blocking=False) for _ in range(16)]
        try:
            self.assertTrue(all(held))
            for path in ("/stream", "/ws"):
                self.assertEqual(self._upgrade(path).status, 503, path)
        finally:
            for _ in held:
                server.STREAMS.release()

    def test_page_carries_payload(self):
        with urllib.request.urlopen(f"{self.base}/") as r:
            self.assertEqual(r.status, 200)
            self.assertIn("text/html", r.headers["Content-Type"])
            body = r.read().decode()
            self.assertIn("hello-tee", body)
            # the server injects the sidecar payload; locally it degrades to _error
            payload = json.loads(body.split("const P = ")[1].split(";\n")[0])
            self.assertIn("attestation_info", payload)
            self.assertIn("_error", payload["attestation_info"])  # no sidecar locally

    def get_client(self, headers: dict[str, str]) -> dict:
        req = urllib.request.Request(f"{self.base}/client", headers=headers)
        with urllib.request.urlopen(req) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers["Content-Type"], "application/json")
            self.assertEqual(r.headers["Cache-Control"], "no-store")
            return json.loads(r.read())

    def test_client_with_forwarding_headers(self):
        got = self.get_client({
            "X-Forwarded-For": "203.0.113.7, 198.51.100.2",
            "Forwarded": "for=203.0.113.7",
            "X-Real-IP": "203.0.113.7",
        })
        self.assertEqual(got, {
            "x_forwarded_for": "203.0.113.7, 198.51.100.2",
            "forwarded": "for=203.0.113.7",
            "x_real_ip": "203.0.113.7",
            "peer": "127.0.0.1",
        })

    def test_client_without_forwarding_headers(self):
        self.assertEqual(self.get_client({}), {
            "x_forwarded_for": None,
            "forwarded": None,
            "x_real_ip": None,
            "peer": "127.0.0.1",
        })

    def test_client_joins_repeated_header_lines(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1])
        self.addCleanup(conn.close)
        conn.putrequest("GET", "/client")
        conn.putheader("X-Forwarded-For", "203.0.113.7")
        conn.putheader("X-Forwarded-For", "198.51.100.2")
        conn.endheaders()
        got = json.loads(conn.getresponse().read())
        self.assertEqual(got["x_forwarded_for"], "203.0.113.7, 198.51.100.2")

    def test_client_echoes_no_other_header(self):
        got = self.get_client({
            "Cookie": "session=secret-cookie",
            "Authorization": "Bearer secret-token",
            "X-Other": "secret-other",
        })
        self.assertEqual(set(got), {"x_forwarded_for", "forwarded", "x_real_ip", "peer"})
        self.assertNotIn("secret", json.dumps(got))

    def test_404(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(f"{self.base}/nope")
        self.assertEqual(cm.exception.code, 404)

    def test_fetch_degrades_never_raises(self):
        out = server.fetch("/v1/attestation/info")
        self.assertIsInstance(out, dict)


if __name__ == "__main__":
    unittest.main()
