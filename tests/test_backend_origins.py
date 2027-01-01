"""Exercise the development API over loopback without contacting a provider."""
import http.client
import importlib
import json
import socket
import threading
import time
import unittest
from unittest.mock import patch

import uvicorn

from backend import app as backend


EXTENSION = "chrome-extension://" + "a" * 32
PAGE = "http://localhost:5173"
PREFLIGHT = {
    "Access-Control-Request-Method": "POST",
    "Access-Control-Request-Headers": "content-type",
    "Access-Control-Request-Private-Network": "true",
}


class OriginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict("os.environ", {"ECHO360_ALLOWED_ORIGINS": f"{EXTENSION}, {PAGE}"}):
            importlib.reload(backend)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.port = sock.getsockname()[1]
        cls.server = uvicorn.Server(uvicorn.Config(backend.app, log_level="error", lifespan="off"))
        cls.thread = threading.Thread(target=cls.server.run, kwargs={"sockets": [sock]}, daemon=True)
        cls.thread.start()
        for _ in range(200):
            if cls.server.started:
                return
            time.sleep(0.01)
        raise RuntimeError("Local test server failed to start")

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(timeout=5)
        importlib.reload(backend)

    def request(self, method, origin=None, **headers):
        if origin is not None:
            headers["Origin"] = origin
        body = None
        if method == "POST":
            headers["Content-Type"] = "application/json"
            body = json.dumps({"provider": "google-web", "vtt_text": "WEBVTT"})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request(method, "/health" if method == "GET" else "/translate", body, headers)
            response = conn.getresponse()
            response.read()
            return response.status, response.headers
        finally:
            conn.close()

    def test_untrusted_requests_never_reach_translation(self):
        with patch.object(backend, "run_translation") as translate:
            for origin in ("https://example.invalid", "null", PAGE + ".invalid", "chrome-extension://" + "b" * 32):
                for method in ("GET", "POST", "OPTIONS"):
                    with self.subTest(origin=origin, method=method):
                        status, headers = self.request(method, origin, **(PREFLIGHT if method == "OPTIONS" else {}))
                        self.assertEqual(status, 403)
                        self.assertNotIn("Access-Control-Allow-Origin", headers)
                        self.assertNotIn("Access-Control-Allow-Private-Network", headers)
            translate.assert_not_called()

    def test_allowed_origins_and_local_clients(self):
        with patch.object(backend, "run_translation", return_value=("ok", [], False)) as translate:
            for origin in (EXTENSION, PAGE, "http://127.0.0.1:8765"):
                status, headers = self.request("OPTIONS", origin, **PREFLIGHT)
                self.assertEqual(status, 200)
                self.assertEqual(headers["Access-Control-Allow-Origin"], origin)
                self.assertEqual(headers["Access-Control-Allow-Private-Network"], "true")
                status, headers = self.request("POST", origin)
                self.assertEqual(status, 200)
                self.assertEqual(headers["Access-Control-Allow-Origin"], origin)
            self.assertEqual(self.request("POST")[0], 200)
            self.assertEqual(translate.call_count, 4)

    def test_invalid_preflights(self):
        for changes in ({"Access-Control-Request-Method": "PUT"}, {"Access-Control-Request-Headers": "X-Unknown"}):
            status, headers = self.request("OPTIONS", PAGE, **{**PREFLIGHT, **changes})
            self.assertEqual(status, 400)
            self.assertNotIn("Access-Control-Allow-Private-Network", headers)

    def test_wildcard_is_rejected(self):
        with patch.dict("os.environ", {"ECHO360_ALLOWED_ORIGINS": "*"}):
            with self.assertRaises(ValueError):
                backend.allowed_origins()
