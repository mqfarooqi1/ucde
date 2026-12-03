import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import threading
import time
from unittest import TestCase
from unittest.mock import patch

from ucde.ollama import OllamaClient, OllamaError


def _reply(status, value, **headers):
    content = json.dumps(value).encode()
    return status, {"Content-Type": "application/json", "Content-Length": str(len(content)), **headers}, content


class _Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        self._respond()

    def do_POST(self):
        self._respond()

    def _respond(self):
        length = int(self.headers.get("Content-Length", "0"))
        data = json.loads(self.rfile.read(length)) if length else None
        self.server.calls.append((self.command, self.path, data))
        status, headers, content = self.server.replies[self.path]
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        try:
            if callable(content):
                content(self.wfile)
            else:
                self.wfile.write(content)
        except OSError:
            pass

    def log_message(self, *args):
        pass


class OllamaBoundaryTests(TestCase):
    def test_only_numeric_http_loopback_is_accepted(self):
        for url in (
            "https://127.0.0.1", "http://192.0.2.9", "http://localhost", "http://127.1",
            "http://2130706433", "http://127.0.0.1@192.0.2.9", "http://account@127.0.0.1",
            "http://127.0.0.1/api", "http://127.0.0.1?", "http://127.0.0.1#x",
            " http://127.0.0.1", "http://[fe80::1]", "http://127.0.0.1:0",
        ):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "loopback"):
                OllamaClient(url)
        OllamaClient("http://[::1]:11434")

    def test_explicit_cloud_references_fail_before_connecting(self):
        client = OllamaClient()
        for model in ("demo:cloud", "demo:8b:cloud", "demo-cloud"):
            with self.subTest(model=model), self.assertRaisesRegex(ValueError, "cloud"):
                client.generate(model, "private prompt")

    def test_timeout_must_be_positive_and_finite(self):
        for timeout in (0, -1, float("inf"), float("nan"), True):
            with self.subTest(timeout=timeout), self.assertRaisesRegex(ValueError, "timeout"):
                OllamaClient(timeout=timeout)


class OllamaHttpTests(TestCase):
    def setUp(self):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), _Fixture)
        except PermissionError as exc:
            self.skipTest(f"cannot bind local HTTP test fixture: {exc}")
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.server = server
        self.server.calls = []
        self.server.replies = {
            "/api/show": _reply(200, {"model_info": {}, "capabilities": ["completion", "embedding"]}),
            "/api/tags": _reply(200, {"models": [{"name": "demo:latest", "digest": "fixture"}]}),
        }
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.client = OllamaClient(self.url)

    def test_generation_uses_native_unstreamed_api_and_ignores_proxy_environment(self):
        self.server.replies["/api/generate"] = _reply(
            200, {"model": "demo:latest", "response": "hello", "done": True, "eval_count": 1},
        )
        proxy = "http://192.0.2.77:8080"
        with patch.dict(os.environ, {"ALL_PROXY": proxy, "HTTP_PROXY": proxy, "NO_PROXY": ""}):
            self.assertEqual(self.client.list_models()[0]["digest"], "fixture")
            result = self.client.generate("demo:latest", "explicit prompt")
        self.assertEqual(result["response"], "hello")
        self.assertEqual(result["eval_count"], 1)
        self.assertEqual(self.server.calls, [
            ("GET", "/api/tags", None),
            ("POST", "/api/show", {"model": "demo:latest"}),
            ("POST", "/api/generate", {"model": "demo:latest", "prompt": "explicit prompt", "stream": False}),
        ])

    def test_show_detects_cloud_alias_before_transmitting_prompt(self):
        self.server.replies["/api/show"] = _reply(
            200, {"model_info": {}, "remote_host": "https://ollama.com", "remote_model": "remote"},
        )
        with self.assertRaisesRegex(OllamaError, "remote model"):
            self.client.generate("alias", "sensitive input")
        self.assertEqual(self.server.calls, [("POST", "/api/show", {"model": "alias"})])

    def test_http_error_is_reported_without_exposing_returned_data(self):
        self.server.replies["/api/show"] = _reply(404, {"error": "secret vendor diagnostics"})
        with self.assertRaisesRegex(OllamaError, "404") as error:
            self.client.generate("demo", "sample")
        self.assertNotIn("secret", str(error.exception))

    def test_redirect_to_separate_route_is_rejected(self):
        self.server.replies["/api/tags"] = _reply(302, {}, Location=f"{self.url}/api/show")
        with self.assertRaisesRegex(OllamaError, "302"):
            self.client.list_models()
        self.assertEqual(self.server.calls, [("GET", "/api/tags", None)])

    def test_incomplete_generation_is_a_protocol_error(self):
        self.server.replies["/api/generate"] = _reply(200, {"response": "partial", "done": False})
        with self.assertRaisesRegex(OllamaError, "generation response"):
            self.client.generate("demo", "sample")

    def test_embed_is_explicit_ordered_and_disables_input_truncation(self):
        self.server.replies["/api/embed"] = _reply(200, {"embeddings": [[1, 0], [0, 1]]})
        self.assertEqual(self.client.embed("demo", ["first", "second"]), [[1.0, 0.0], [0.0, 1.0]])
        self.assertEqual(self.server.calls[-1], (
            "POST", "/api/embed", {"model": "demo", "input": ["first", "second"], "truncate": False},
        ))

    def test_embed_rejects_wrong_count_dimension_nonnumeric_and_zero_vectors(self):
        for vectors in ([[1, 0]], [[1, 0], [1]], [[True, 0], [1, 1]], [[0, 0], [1, 1]], [[1e309], [1]]):
            with self.subTest(vectors=vectors):
                self.server.replies["/api/embed"] = _reply(200, {"embeddings": vectors})
                with self.assertRaises(OllamaError):
                    self.client.embed("demo", ["first", "second"])

    def test_oversized_response_is_rejected(self):
        self.server.replies["/api/tags"] = _reply(200, {}, **{"Content-Length": str(32 * 1024 * 1024)})
        with self.assertRaisesRegex(OllamaError, "too large"):
            self.client.list_models()

    def test_slow_drip_cannot_extend_the_request_deadline(self):
        def drip(output):
            for byte in b'{"models": []}':
                output.write(bytes((byte,)))
                output.flush()
                time.sleep(0.08)

        self.server.replies["/api/tags"] = 200, {"Content-Type": "application/json"}, drip
        started = time.monotonic()
        with self.assertRaisesRegex(OllamaError, "timed out"):
            OllamaClient(self.url, timeout=0.3).list_models()
        self.assertLess(time.monotonic() - started, 0.9)
