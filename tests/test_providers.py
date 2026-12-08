"""Provider and platform adapter tests against a local fake HTTP server (no network, no API keys)."""

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from ctfsolve.adapter import AdapterError, CTFdAdapter, FakeAdapter
from ctfsolve.models import AnthropicProvider, ProviderError


class Recorder:
    def __init__(self):
        self.requests = []   # (method, path, headers, body)
        self.responses = []  # (status, body_dict)

    def queue(self, status, body):
        self.responses.append((status, body))


def serve(recorder):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _handle(self):
            n = int(self.headers.get("content-length", 0))
            raw = self.rfile.read(n) if n else b""
            recorder.requests.append((self.command, self.path,
                                      {k.lower(): v for k, v in self.headers.items()},
                                      json.loads(raw) if raw else None))
            status, body = recorder.responses.pop(0)
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = _handle
        do_POST = _handle

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class AnthropicProviderTest(unittest.TestCase):
    def setUp(self):
        self.rec = Recorder()
        self.srv, self.base = serve(self.rec)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_request_shape_cache_markers_and_usage_parsing(self):
        self.rec.queue(200, {
            "model": "m-test",
            "content": [{"type": "text", "text": "thinking out loud"},
                        {"type": "tool_use", "id": "tu1", "name": "bash", "input": {"cmd": "ls"}}],
            "usage": {"input_tokens": 120, "output_tokens": 40,
                      "cache_read_input_tokens": 900, "cache_creation_input_tokens": 300},
        })
        p = AnthropicProvider("m-test", api_key="k-test", base_url=self.base, prompt_cache=True)
        msgs = [{"role": "user", "content": [{"type": "text", "text": "go"}]}]
        turn = p.turn("SYSTEM", msgs, [{"name": "bash", "description": "d", "input_schema": {}}])

        _, path, headers, body = self.rec.requests[0]
        self.assertEqual(path, "/v1/messages")
        self.assertEqual(headers["x-api-key"], "k-test")
        self.assertNotIn("k-test", json.dumps(body))  # key never leaks into the request body
        self.assertEqual(body["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(body["messages"][-1]["content"][-1]["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("cache_control", msgs[0]["content"][0])  # caller's list is not mutated

        self.assertEqual(turn.text, "thinking out loud")
        self.assertEqual(turn.tool_calls[0].name, "bash")
        self.assertEqual(turn.tool_calls[0].args, {"cmd": "ls"})
        self.assertEqual((turn.usage.input, turn.usage.output, turn.usage.cached,
                          turn.usage.cache_write), (120, 40, 900, 300))
        self.assertEqual(turn.model, "m-test")

    def test_caching_can_be_disabled_for_ablation(self):
        self.rec.queue(200, {"content": [], "usage": {}})
        p = AnthropicProvider("m", api_key="k", base_url=self.base, prompt_cache=False)
        p.turn("S", [{"role": "user", "content": [{"type": "text", "text": "x"}]}], [])
        body = self.rec.requests[0][3]
        self.assertNotIn("cache_control", json.dumps(body))

    def test_client_error_raises_without_retry(self):
        self.rec.queue(400, {"error": "bad"})
        p = AnthropicProvider("m", api_key="k", base_url=self.base, retries=2)
        with self.assertRaises(ProviderError):
            p.turn("S", [], [])
        self.assertEqual(len(self.rec.requests), 1)

    def test_rate_limit_retried_then_succeeds(self):
        self.rec.queue(429, {"error": "slow down"})
        self.rec.queue(200, {"content": [{"type": "text", "text": "ok"}], "usage": {}})
        p = AnthropicProvider("m", api_key="k", base_url=self.base, retries=2)
        with mock.patch("ctfsolve.models.time.sleep"):
            turn = p.turn("S", [], [])
        self.assertEqual(turn.text, "ok")
        self.assertEqual(len(self.rec.requests), 2)

    def test_missing_key_is_an_error(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ProviderError):
                AnthropicProvider("m")


class CTFdAdapterTest(unittest.TestCase):
    def setUp(self):
        self.rec = Recorder()
        self.srv, self.base = serve(self.rec)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_list_and_submit_use_token_auth(self):
        self.rec.queue(200, {"success": True, "data": [{"id": 1, "name": "a"}]})
        self.rec.queue(200, {"success": True, "data": {"status": "correct", "message": "ok"}})
        a = CTFdAdapter(self.base, "tok-123", allowed_hosts=("127.0.0.1",))
        self.assertEqual(a.list_challenges(), [{"id": 1, "name": "a"}])
        self.assertEqual(a.submit("1", "CTF{x}"), "correct")

        _, path, headers, body = self.rec.requests[1]
        self.assertEqual(path, "/api/v1/challenges/attempt")
        self.assertEqual(headers["authorization"], "Token tok-123")
        self.assertEqual(body, {"challenge_id": 1, "submission": "CTF{x}"})

    def test_unexpected_status_maps_to_unknown(self):
        self.rec.queue(200, {"success": True, "data": {"status": "ratelimited"}})
        a = CTFdAdapter(self.base, "t", allowed_hosts=("127.0.0.1",))
        self.assertEqual(a.submit("1", "CTF{x}"), "unknown")

    def test_host_outside_lab_allowlist_is_refused(self):
        with self.assertRaises(AdapterError):
            CTFdAdapter("http://ctfd.example.com", "t", allowed_hosts=("127.0.0.1",))


class FakeAdapterTest(unittest.TestCase):
    def test_statuses_match_platform_vocabulary(self):
        a = FakeAdapter({"c": "CTF{ok}"})
        self.assertEqual(a.submit("c", "CTF{no}"), "incorrect")
        self.assertEqual(a.submit("c", "CTF{ok}"), "correct")
        self.assertEqual(a.submit("c", "CTF{ok}"), "already_solved")


if __name__ == "__main__":
    unittest.main()
