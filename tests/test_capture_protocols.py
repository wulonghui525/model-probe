"""Exercise real HTTP parsing and privacy with offline transports for both wire protocols."""

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
import unittest

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from backend import summarize_token_usage
from capture_response import capture_response
from provider_inventory import Provider, endpoint_reason


def sse(*events):
    """Encode mock upstream events without involving a server or model."""
    return "".join("data: " + (event if isinstance(event, str) else json.dumps(event)) + "\n\n" for event in events).encode()


class CaptureProtocolChecks(unittest.TestCase):
    """Keep raw samples, termination, accounting and credential safety aligned across APIs."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.key = "offline-credential-never-publish"
        self.provider = Provider("p1", "Offline", False, "https://provider.invalid/v1", "test-model",
                                 "chat_completions", api_key=self.key, _known_key=self.key, reasoning_effort="high")
        self.requests = []
        self.index = 0

    def tearDown(self):
        self.temp.cleanup()

    def collect(self, response, **kwargs):
        self.index += 1
        folder = self.root / str(self.index)

        def handle(request):
            self.requests.append(request)
            return response

        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            result = capture_response(self.provider, self.provider.base_url, "original prompt", folder,
                                      client=client, supervised=True, **kwargs)
        return result, folder

    def test_chat_stream_keeps_choice_zero_text_and_usage_trailer_without_reasoning(self):
        result, folder = self.collect(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse(
            {"id": "offline-response", "model": "reported-model", "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "private thinking 999"}}]},
            {"choices": [{"index": 0, "delta": {"content": "3, 4"}}, {"index": 1, "delta": {"content": "ignored 77"}}]},
            {"choices": [{"index": 0, "delta": {"content": ", 5"}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30,
                                        "prompt_tokens_details": {"cached_tokens": 4}, "completion_tokens_details": {"reasoning_tokens": 7}}},
            "[DONE]")))
        self.assertEqual((result["status"], result["response_status"], result["finish_reason"]), ("completed", "completed", "stop"))
        self.assertEqual((folder / "reply.raw.txt").read_text(), "3, 4, 5")
        payload = json.loads(self.requests[0].content)
        self.assertEqual(str(self.requests[0].url), "https://provider.invalid/v1/chat/completions")
        self.assertEqual(payload["messages"], [{"role": "user", "content": "original prompt"}])
        self.assertEqual(payload["reasoning_effort"], "high")
        self.assertNotIn("tools", payload)
        self.assertNotIn("max_tokens", payload)
        usage = summarize_token_usage([{"request_count": 1, "attempts": [result]}])
        self.assertEqual((usage["input_tokens"], usage["output_tokens"], usage["total_tokens"], usage["cached_tokens"], usage["reasoning_tokens"]), (10, 20, 30, 4, 7))
        if os.name != "nt":
            for path in folder.iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_chat_json_uses_full_endpoint_and_preserves_html(self):
        self.provider.base_url += "/chat/completions"
        self.provider.reasoning_effort = None
        html = "<!doctype html><html><body><svg></svg></body></html>"
        result, folder = self.collect(httpx.Response(200, json={"id": "offline-json", "choices": [
            {"index": 0, "message": {"role": "assistant", "content": html}, "finish_reason": "stop"}]}))
        self.assertEqual(result["status"], "completed")
        self.assertEqual((folder / "reply.raw.txt").read_text(), html)
        self.assertTrue(str(self.requests[0].url).endswith("/v1/chat/completions"))
        self.assertNotIn("reasoning_effort", json.loads(self.requests[0].content))
        self.assertIsNone(result["usage"])

    def test_missing_terminal_truncation_refusal_and_tools_never_become_success(self):
        cases = [
            ([{"choices": [{"delta": {"content": "partial 3"}}]}, "[DONE]"], "missing_terminal_status"),
            ([{"choices": [{"delta": {"content": "partial 3"}, "finish_reason": "length"}]}], "response_incomplete"),
            ([{"choices": [{"delta": {}, "finish_reason": "content_filter"}]}], "response_incomplete"),
            ([{"choices": [{"delta": {"refusal": "Cannot comply"}, "finish_reason": "stop"}]}], "response_refusal"),
            ([{"choices": [{"delta": {"tool_calls": [{"type": "function", "function": {"name": "run"}}]}}]}], "unexpected_tool_call"),
        ]
        for events, error in cases:
            with self.subTest(error=error):
                result, folder = self.collect(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse(*events)))
                self.assertEqual((result["status"], result["error_code"]), ("failed", error))

    def test_broken_stream_idle_timeout_total_deadline_and_cancel_preserve_partial_text(self):
        for failure, expected in [(httpx.ReadError("offline broken stream"), "network_error"),
                                  (httpx.ReadTimeout("offline idle"), "idle_or_connect_timeout"),
                                  (KeyboardInterrupt(), "cancelled"), (None, "total_timeout")]:
            class BrokenStream(httpx.SyncByteStream):
                """Raise after a real parsed delta to exercise partial-output preservation."""

                def __iter__(self):
                    yield sse({"choices": [{"delta": {"content": "3, 4"}}]})
                    if failure is not None:
                        raise failure
                    time.sleep(.2)

            result, folder = self.collect(httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=BrokenStream()), timeout=.04)
            self.assertEqual(result["error_code"], expected)
            self.assertTrue(result["partial_reply"])
            self.assertEqual((folder / "reply.raw.txt").read_text(), "3, 4")

    def test_response_stream_reconciles_final_text_without_duplicate_append(self):
        self.provider.api = "responses"
        terminal = {"status": "completed", "id": "offline-response", "output": [{"type": "message", "content": [{"type": "output_text", "text": "3, 4, 5"}]}]}
        result, folder = self.collect(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse(
            {"type": "response.output_text.delta", "delta": "3, 4"}, {"type": "response.completed", "response": terminal})))
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["final_text_reconciled"])
        self.assertEqual((folder / "reply.raw.txt").read_text(), "3, 4, 5")
        payload = json.loads(self.requests[0].content)
        self.assertEqual(payload["reasoning"], {"effort": "high"})
        self.assertEqual(payload["tools"], [])

    def test_error_and_split_reply_credential_echoes_are_redacted_everywhere(self):
        for api in ("responses", "chat_completions"):
            self.provider.api = api
            result, folder = self.collect(httpx.Response(401, json={"error": {"message": "Authorization: Bearer other-offline-header-secret " + self.key}}))
            self.assertEqual(result["http_status"], 401)
            self.assertFalse(result["retryable"])
            self.assertNotIn(self.key, json.dumps(result))
            self.assertNotIn("other-offline-header-secret", json.dumps(result))
            self.assertNotIn(self.key, (folder / "attempt.json").read_text())
        self.provider.api = "chat_completions"
        result, folder = self.collect(httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse(
            {"choices": [{"delta": {"content": self.key[:12]}}]},
            {"choices": [{"delta": {"content": self.key[12:]}, "finish_reason": "stop"}]}, "[DONE]")))
        self.assertEqual(result["error_code"], "credential_echo")
        self.assertTrue(result["redacted"])
        for path in folder.iterdir():
            self.assertNotIn(self.key, path.read_text())

    def test_insecure_or_mismatched_endpoints_are_rejected_before_any_request(self):
        for url in ("http://remote.invalid/v1", "https://" + "user:password@remote.invalid/v1", "https://remote.invalid:bad/v1"):
            self.assertTrue(endpoint_reason(url))
            self.provider.base_url = url
            with self.assertRaises(ValueError):
                self.collect(httpx.Response(200))
        self.provider.base_url = "https://remote.invalid/v1/responses"
        with self.assertRaises(ValueError):
            self.collect(httpx.Response(200))
        self.assertEqual(self.requests, [])
        self.assertEqual(list(self.root.iterdir()), [])
        for url in ("http://localhost:8080/v1", "http://127.0.0.1:8080/v1", "http://[::1]:8080/v1", "https://remote.invalid/v1"):
            self.assertEqual(endpoint_reason(url), "")


if __name__ == "__main__":
    unittest.main()
