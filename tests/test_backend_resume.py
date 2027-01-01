"""Run the real backend/translator with a loopback-only DeepL stand-in."""
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from backend import app as backend

SOURCE = "WEBVTT\n\n" + "\n\n".join(
    f"00:00:0{i}.000 --> 00:00:0{i+1}.000\n{text}"
    for i, text in enumerate(["Alpha", "Bravo", "Charlie"])
)


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.block = threading.Event()
        self.release = threading.Event()
        self.fail = set()
        case = self

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                texts = parse_qs(data.decode())["text"]
                case.calls.extend(texts)
                if texts == ["Alpha"] and case.block.is_set():
                    case.release.wait(15)
                if case.fail.intersection(texts):
                    self.send_error(503)
                    return
                body = json.dumps({"translations": [{"text": "译" + t} for t in texts]}).encode()
                try:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    # The interrupted worker closes its connection.
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.release.set)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)
        cache_patch = patch.object(backend, "CACHE_DIR", self.cache)
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        self.req = backend.TranslateRequest(
            provider="deepl", api_key="dummy-test-key", vtt_text=SOURCE,
            endpoint=f"http://127.0.0.1:{server.server_port}", max_paragraphs=1,
            concurrency=2, retries=0, timeout=20,
        )

    def test_restart_restores_out_of_order_batches(self):
        self.block.set()
        # A separate backend process owns the real translation subprocess.
        script = """
from pathlib import Path
import sys
import json
import threading
from backend import app
app.CACHE_DIR = Path(sys.argv[1])
app.translate_async(app.TranslateRequest(**json.load(sys.stdin)))
threading.Event().wait(25)
"""
        server = subprocess.Popen(
            [sys.executable, "-B", "-c", script, str(self.cache)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        )
        try:
            server.stdin.write(self.req.model_dump_json().encode())
            server.stdin.close()
            deadline = time.monotonic() + 15
            while len(list(self.cache.glob("*.progress/*.json"))) < 2 or "Alpha" not in self.calls:
                self.assertIsNone(server.poll())
                self.assertLess(time.monotonic(), deadline, self.calls)
                time.sleep(0.03)
            for checkpoint in self.cache.glob("*.progress/*.json"):
                self.assertNotIn(self.req.api_key, checkpoint.read_text(encoding="utf-8"))
        finally:
            server.kill()
            server.wait(timeout=5)
            self.block.clear()
            self.release.set()

        self.calls.clear()
        job_id = backend.translate_async(self.req)["job_id"]
        deadline = time.monotonic() + 15
        while True:
            job = backend.translate_async_status(job_id)
            if job["status"] in {"completed", "cancelled", "failed"}:
                break
            self.assertLess(time.monotonic(), deadline, job)
            time.sleep(0.02)
        self.assertEqual(job["status"], "completed", job["error"])
        self.assertEqual(job["progress"]["current"], 3)
        result = job["result"]
        self.assertEqual(self.calls, ["Alpha"])
        self.assertEqual(result["translated_vtt"], SOURCE.replace("Alpha", "译Alpha")
                         .replace("Bravo", "译Bravo").replace("Charlie", "译Charlie"))
        self.assertFalse(list(self.cache.glob("*.progress")))
        self.assertTrue(backend.translate(self.req)["cache_hit"])
        self.assertEqual(self.calls, ["Alpha"])

    def test_simultaneous_reload_waits_for_existing_translation(self):
        self.block.set()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(backend.translate, self.req)
            try:
                deadline = time.monotonic() + 10
                while "Alpha" not in self.calls:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.02)
                reloaded = pool.submit(backend.translate, self.req)
                self.assertFalse(reloaded.done())
            finally:
                self.release.set()
            self.assertFalse(first.result()["cache_hit"])
            self.assertTrue(reloaded.result()["cache_hit"])
        self.assertEqual(Counter(self.calls), Counter(["Alpha", "Bravo", "Charlie"]))

    def test_force_discards_partial_progress(self):
        self.fail.add("Bravo")
        self.assertTrue(backend.translate(self.req)["incomplete"])
        self.fail.clear()
        self.calls.clear()
        self.req.force_refresh = True
        result = backend.translate(self.req)
        self.assertFalse(result["incomplete"])
        self.assertEqual(Counter(self.calls), Counter(["Alpha", "Bravo", "Charlie"]))

    def test_partial_failure_then_retry_and_force(self):
        self.req.concurrency = 1
        self.req.fallback_mode = "deferred"
        self.fail.add("Bravo")
        result = backend.translate(self.req)
        self.assertTrue(result["incomplete"])
        self.assertFalse(list(self.cache.glob("*.vtt")))
        self.fail.clear()
        self.calls.clear()
        self.assertFalse(backend.translate(self.req)["incomplete"])
        self.assertEqual(self.calls, ["Bravo"])
        self.req.force_refresh = True
        self.calls.clear()
        backend.translate(self.req)
        self.assertEqual(self.calls, ["Alpha", "Bravo", "Charlie"])

    def test_corruption_and_settings_isolation(self):
        self.fail.add("Bravo")
        backend.translate(self.req)
        checkpoint = next(self.cache.glob("*.progress/0.json"))
        checkpoint.write_text("{", encoding="utf-8")
        self.fail.clear()
        self.calls.clear()
        self.req.target = "FR"
        backend.translate(self.req)
        self.assertEqual(Counter(self.calls), Counter(["Alpha", "Bravo", "Charlie"]))
        self.req.target = "ZH"
        self.calls.clear()
        backend.translate(self.req)
        self.assertEqual(Counter(self.calls), Counter(["Alpha", "Bravo"]))
