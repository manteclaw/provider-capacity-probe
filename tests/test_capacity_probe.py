#!/usr/bin/env python3
"""End-to-end tests for capacity-probe.py against a mock gateway.

The mock is a tiny local HTTP server (stdlib http.server) that serves a fake
/models catalog and canned per-model chat-completion responses:

    mock/working               -> 200 completion
    mock/no-capacity           -> 503 {"code": "no_capacity", ...}        (flat shape)
    mock/upstream-unavailable  -> 503 {"error": {"code": "upstream_unavailable"}} (nested shape)
    mock/upstream-error        -> 502 {"error": {"code": "upstream_error"}}

Run:  python3 -m unittest discover -s tests -v
  or: python3 tests/test_capacity_probe.py
"""

import importlib.util
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PROBE_PATH = os.path.join(HERE, "..", "capacity-probe.py")

spec = importlib.util.spec_from_file_location("capacity_probe", PROBE_PATH)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

MODELS = ["mock/working", "mock/no-capacity", "mock/upstream-unavailable", "mock/upstream-error"]

RESPONSES = {
    "mock/working": (200, {
        "id": "chatcmpl-mock",
        "choices": [{"message": {"role": "assistant", "content": "pong"}}],
        "usage": {"total_tokens": 7},
    }),
    # Flat error shape: {"code": ..., "message": ...}
    "mock/no-capacity": (503, {
        "code": "no_capacity",
        "message": "No provider for this model is available at its listed price right now.",
    }),
    # Nested OpenAI-style error shape: {"error": {"code": ..., "message": ...}}
    "mock/upstream-unavailable": (503, {
        "error": {"code": "upstream_unavailable", "message": "Upstream provider unreachable."},
    }),
    "mock/upstream-error": (502, {
        "error": {"code": "upstream_error", "message": "Upstream returned an error."},
    }),
}


class MockGatewayHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep test output clean
        pass

    def _send_json(self, status, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            self._send_json(200, {"object": "list", "data": [{"id": m} for m in MODELS]})
        else:
            self._send_json(404, {"error": {"code": "not_found", "message": "unknown path"}})

    def do_POST(self):
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._send_json(404, {"error": {"code": "not_found", "message": "unknown path"}})
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            payload = {}
        status, obj = RESPONSES.get(payload.get("model"),
                                    (404, {"error": {"code": "model_not_found",
                                                     "message": "unknown model"}}))
        self._send_json(status, obj)


class ClassifyTests(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(probe.classify(200, None), probe.WORKING)
        self.assertEqual(probe.classify(503, "no_capacity"), probe.NO_CAPACITY)
        self.assertEqual(probe.classify(503, "upstream_unavailable"), probe.UPSTREAM_UNAVAILABLE)
        self.assertEqual(probe.classify(502, "upstream_error"), probe.UPSTREAM_ERROR)
        self.assertEqual(probe.classify(502, None), probe.UPSTREAM_ERROR)
        self.assertEqual(probe.classify(401, "invalid_api_key"), probe.OTHER_ERROR)
        self.assertEqual(probe.classify(503, "something_else"), probe.OTHER_ERROR)

    def test_extract_error_shapes(self):
        self.assertEqual(probe._extract_error('{"code": "no_capacity", "message": "m"}'),
                         ("no_capacity", "m"))
        self.assertEqual(probe._extract_error('{"error": {"code": "x", "message": "y"}}'),
                         ("x", "y"))
        self.assertEqual(probe._extract_error("not json"), (None, None))
        self.assertEqual(probe._extract_error(""), (None, None))


class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), MockGatewayHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = "http://127.0.0.1:%d/v1" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_catalog(self):
        models = probe.fetch_models(self.base_url, "test-key", 10)
        self.assertEqual(models, MODELS)

    def test_full_probe_classification(self):
        results, summary = probe.run_probe(self.base_url, "test-key", 10)
        by_model = {r["model"]: r for r in results}

        self.assertEqual(by_model["mock/working"]["status"], probe.WORKING)
        self.assertEqual(by_model["mock/working"]["http_status"], 200)

        self.assertEqual(by_model["mock/no-capacity"]["status"], probe.NO_CAPACITY)
        self.assertEqual(by_model["mock/no-capacity"]["http_status"], 503)
        self.assertEqual(by_model["mock/no-capacity"]["error_code"], "no_capacity")

        self.assertEqual(by_model["mock/upstream-unavailable"]["status"],
                         probe.UPSTREAM_UNAVAILABLE)
        self.assertEqual(by_model["mock/upstream-unavailable"]["http_status"], 503)
        self.assertEqual(by_model["mock/upstream-unavailable"]["error_code"],
                         "upstream_unavailable")

        self.assertEqual(by_model["mock/upstream-error"]["status"], probe.UPSTREAM_ERROR)
        self.assertEqual(by_model["mock/upstream-error"]["http_status"], 502)
        self.assertEqual(by_model["mock/upstream-error"]["error_code"], "upstream_error")

        self.assertEqual(summary["total"], 4)
        self.assertEqual(summary["working"], 1)
        self.assertEqual(summary["failing"], 3)
        self.assertEqual(summary["by_status"][probe.NO_CAPACITY], 1)
        self.assertEqual(summary["by_status"][probe.UPSTREAM_UNAVAILABLE], 1)
        self.assertEqual(summary["by_status"][probe.UPSTREAM_ERROR], 1)

    def test_main_exit_code_and_output(self):
        import io
        from contextlib import redirect_stdout
        old = os.environ.get("PROVIDER_API_KEY")
        os.environ["PROVIDER_API_KEY"] = "test-key"
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = probe.main(["--base-url", self.base_url, "--timeout", "10"])
        finally:
            if old is None:
                os.environ.pop("PROVIDER_API_KEY", None)
            else:
                os.environ["PROVIDER_API_KEY"] = old
        out = buf.getvalue()
        self.assertEqual(rc, 1)  # some models failing -> exit 1
        self.assertIn("mock/working", out)
        self.assertIn("NO_CAPACITY", out)
        self.assertIn('"working": 1', out)
        self.assertNotIn("test-key", out)  # the key is never printed


if __name__ == "__main__":
    unittest.main(verbosity=2)
