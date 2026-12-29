#!/usr/bin/env python3
"""hello-tee HTTP contract: health, page + injected payload, /client, 404."""
from __future__ import annotations

import http.client
import json
import threading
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
