"""Offline checks for the actual queue, budget, history and scheduler; no provider traffic."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from backend import Backend, PELICAN_PROMPT, summarize_token_usage


class Detector:
    """Return a deterministic score after verifying all three unmodified samples."""

    def __init__(self, captured):
        self.captured = captured

    def analyze(self, samples, strict):
        assert strict and len(samples) == 3
        self.captured.extend(samples)
        return {"decision": "scored", "prediction_name": "offline-candidate", "probability": 0.75,
                "results": [{"display_name": "offline-candidate", "probability": 0.75}]}


class TokenUsageChecks(unittest.TestCase):
    """Keep billed-request coverage separate from the upstream values actually available."""

    def test_retries_and_failed_requests_include_usage_without_double_counting_subsets(self):
        fingerprint = {"request_count": 4, "attempts": [
            {"request_count": 1, "status": "failed", "usage": {"input_tokens": 10, "output_tokens": 20,
             "total_tokens": 35, "input_tokens_details": {"cached_tokens": 6},
             "output_tokens_details": {"reasoning_tokens": 8}}},
            *[{"request_count": 1, "usage": {"input_tokens": 10, "output_tokens": 20}} for _ in range(3)],
        ]}
        pelican = {"request_count": 1, "attempts": [
            {"request_count": 1, "usage": {"input_tokens": 100, "output_tokens": 200, "total_tokens": 300}}]}
        usage = summarize_token_usage([fingerprint, pelican])
        self.assertEqual(usage, {"input_tokens": 140, "output_tokens": 280, "total_tokens": 425,
                                 "cached_tokens": 6, "reasoning_tokens": 8, "request_count": 5,
                                 "reported_requests": 5, "complete": True})

    def test_missing_malformed_and_unsent_usage_stays_unknown(self):
        unknowns = [None, [], {}, {"input_tokens": True, "output_tokens": -2, "total_tokens": "5"},
                    {"input_tokens": 1.0, "output_tokens": 2.0, "total_tokens": False}]
        job = {"request_count": 6, "attempts": [{"request_count": 1, "usage": usage} for usage in unknowns]}
        job["attempts"].append({"request_count": 0, "usage": {"total_tokens": 999}})
        usage = summarize_token_usage([job])
        self.assertIsNone(usage["total_tokens"])
        self.assertIsNone(usage["input_tokens"])
        self.assertIsNone(usage["output_tokens"])
        self.assertEqual(usage["request_count"], 6)
        self.assertEqual(usage["reported_requests"], 0)
        self.assertFalse(usage["complete"])
        self.assertFalse(summarize_token_usage([])["complete"])

    def test_partial_usage_preserves_zero_and_exposes_missing_coverage(self):
        usage = summarize_token_usage([{"request_count": 3, "attempts": [
            {"request_count": 1, "usage": {"input_tokens": 0, "output_tokens": 0}},
            {"request_count": 1, "usage": {"total_tokens": 7}},
            {"request_count": 1, "usage": None},
        ]}])
        self.assertEqual(usage["total_tokens"], 7)
        self.assertEqual(usage["input_tokens"], 0)
        self.assertEqual(usage["output_tokens"], 0)
        self.assertIsNone(usage["cached_tokens"])
        self.assertEqual(usage["reported_requests"], 2)
        self.assertEqual(usage["request_count"], 3)
        self.assertFalse(usage["complete"])


class BackendChecks(unittest.TestCase):
    """Exercise the first-version product flow with an isolated source database and collector."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.source = self.path / "source.db"
        connection = sqlite3.connect(self.source)
        connection.execute("CREATE TABLE providers(id TEXT, name TEXT, app_type TEXT, is_current INT, settings_config TEXT, sort_index INT)")
        config = {"auth": {"OPENAI_API_KEY": "offline-key-never-export-this"}, "config":
                  'model = "test-model"\nmodel_provider = "test"\n[model_providers.test]\nbase_url = "https://offline.invalid/v1"\nwire_api = "responses"\n'}
        connection.execute("INSERT INTO providers VALUES (?,?,?,?,?,?)", ("p1", "测试供应商", "codex", 1, json.dumps(config), 0))
        connection.commit()
        connection.close()
        self.calls = []
        self.request_settings = []
        self.analyzed = []
        self.mode = "success"
        self.app = Backend(self.path / "data", self.source, collector=self.collect,
                           detector_factory=lambda: Detector(self.analyzed),
                           challenge_factory=lambda: [{"prompt": f"original-{i}", "expected_count": 3} for i in range(3)],
                           start_scheduler=False)

    def tearDown(self):
        self.app.close()
        self.temp.cleanup()

    def collect(self, provider, prompt, out_dir, cancelled, job_id):
        self.calls.append(prompt)
        self.request_settings.append((provider.model, provider.reasoning_effort))
        out_dir.mkdir()
        if prompt == PELICAN_PROMPT:
            text = "<!doctype html><html><body><svg></svg></body></html>"
        elif self.mode == "near-valid" and prompt == "original-0":
            text = "3, 4"
        else:
            text = "3, 4, 5"
        (out_dir / "reply.raw.txt").write_text(text)
        return {"status": "failed" if self.mode == "403" else "completed", "request_count": 1,
                "http_status": 403 if self.mode == "403" else 200, "retryable": False,
                "error": "access denied" if self.mode == "403" else None, "response_status": "completed"}

    def finish(self, timeout=3):
        deadline = time.monotonic() + timeout
        while any(j["status"] in {"queued", "running"} for j in self.app.jobs.values()):
            if time.monotonic() > deadline:
                self.fail("offline job did not finish")
            time.sleep(0.01)

    def enable(self):
        self.app.set_enabled({"ids": ["p1"], "enabled": True})

    def configure_effort(self, effort, provider_id="p1"):
        """Change the isolated source to verify inheritance without touching CCSwitch."""
        with sqlite3.connect(self.source) as connection:
            raw = connection.execute("SELECT settings_config FROM providers WHERE id=?", (provider_id,)).fetchone()[0]
            settings = json.loads(raw)
            lines = [line for line in settings["config"].splitlines() if not line.startswith("model_reasoning_effort")]
            if effort is not None:
                lines.insert(0, "model_reasoning_effort = " + json.dumps(effort))
            settings["config"] = "\n".join(lines) + "\n"
            connection.execute("UPDATE providers SET settings_config=? WHERE id=?", (json.dumps(settings), provider_id))

    def test_inherited_settings_are_distinct_per_provider_in_a_batch(self):
        self.configure_effort("high")
        with sqlite3.connect(self.source) as connection:
            connection.execute("INSERT INTO providers SELECT 'p2','第二供应商',app_type,0,settings_config,1 FROM providers WHERE id='p1'")
        self.configure_effort(None, "p2")
        self.app.set_enabled({"ids": ["p1", "p2"], "enabled": True})
        result = self.app.start({"provider_ids": ["p1", "p2"], "kinds": ["fingerprint", "pelican"]})
        self.finish()
        self.assertEqual(len(self.request_settings), 8)
        self.assertEqual(self.request_settings.count(("test-model", "high")), 4)
        self.assertEqual(self.request_settings.count(("test-model", None)), 4)
        for job_id in result["job_ids"]:
            job = self.app.detail({"id": job_id})["job"]
            self.assertEqual(job["reasoning_effort"], "high" if job["provider_id"] == "p1" else None)
            self.assertEqual((job["model_source"], job["reasoning_source"]), ("ccswitch", "ccswitch"))

    def test_overrides_are_frozen_in_queue_shared_by_both_checks_and_do_not_change_source(self):
        self.configure_effort("high")
        self.enable()
        block = self.app.provider_locks.setdefault("p1", threading.Lock())
        block.acquire()
        params = {"provider_ids": ["p1"], "kinds": ["fingerprint", "pelican"],
                  "model_override": "  chosen-model  ", "reasoning_effort": "xhigh"}
        try:
            result = self.app.start(params)
            params.update(model_override="changed-after-submit", reasoning_effort="low")
            self.assertEqual(self.calls, [])
            queued = self.app.detail({"id": result["job_ids"][0]})["job"]
            self.assertEqual((queued["model"], queued["reasoning_effort"]), ("chosen-model", "xhigh"))
        finally:
            block.release()
        self.finish()
        self.assertEqual(self.request_settings, [("chosen-model", "xhigh")] * 4)
        item = self.app.snapshot()["providers"][0]
        self.assertEqual((item["model"], item["reasoning_effort"]), ("test-model", "high"))
        self.assertTrue(item["latest_round"]["config_current"])
        self.assertNotEqual(item["assessment"]["code"], "config_changed")
        for job_id in result["job_ids"]:
            job = self.app.detail({"id": job_id})["job"]
            self.assertEqual((job["configured_model"], job["configured_reasoning_effort"]), ("test-model", "high"))
            self.assertEqual((job["model_source"], job["reasoning_source"]), ("override", "override"))
        self.configure_effort("low")
        self.assertEqual(self.app.snapshot()["providers"][0]["assessment"]["code"], "config_changed")

    def test_server_default_omits_configured_effort_and_unsupported_request_is_not_retried(self):
        self.configure_effort("high")
        self.enable()
        result = self.app.start({"provider_ids": ["p1"], "kinds": ["pelican"], "reasoning_effort": "default"})
        self.finish()
        job = self.app.jobs[result["job_ids"][0]]
        self.assertEqual(self.request_settings, [("test-model", None)])
        self.assertEqual(job["reasoning_source"], "default")

        def unsupported(provider, prompt, out_dir, cancelled, job_id):
            out_dir.mkdir()
            self.request_settings.append((provider.model, provider.reasoning_effort))
            return {"status": "failed", "request_count": 1, "http_status": 400, "retryable": False,
                    "error": "Unsupported reasoning effort"}

        self.app.collector = unsupported
        result = self.app.start({"provider_ids": ["p1"], "kinds": ["fingerprint"], "reasoning_effort": "xhigh"})
        self.finish()
        job = self.app.jobs[result["job_ids"][0]]
        self.assertEqual((job["request_count"], job["retry_count"], job["error"]), (1, 0, "Unsupported reasoning effort"))
        self.assertEqual(self.request_settings[-1], ("test-model", "xhigh"))

    def test_recent_evidence_separates_requested_models_and_known_unknown_efforts(self):
        self.enable()
        old = self.app.start({"provider_ids": ["p1"], "kinds": ["fingerprint"]})["job_ids"][0]
        self.finish()
        # Old history lacks the field and must not be treated as a known server default.
        self.app.jobs[old].pop("reasoning_effort")
        for model, effort in (("chosen-model", "low"), ("other-model", "high"), ("chosen-model", "high")):
            self.app.start({"provider_ids": ["p1"], "kinds": ["fingerprint"],
                            "model_override": model, "reasoning_effort": effort})
            self.finish()
        item = self.app.snapshot()["providers"][0]
        self.assertTrue(item["latest_round"]["config_current"])
        self.assertEqual(len(item["fingerprint_recent"]), 1)
        recent = self.app.jobs[item["fingerprint_recent"][0]["job_id"]]
        self.assertEqual((recent["model"], recent["reasoning_effort"]), ("chosen-model", "high"))
        self.app.start({"provider_ids": ["p1"], "kinds": ["fingerprint"], "reasoning_effort": "default"})
        self.finish()
        self.assertEqual(len(self.app.snapshot()["providers"][0]["fingerprint_recent"]), 1)

    def test_plan_parameters_persist_and_inheritance_resolves_on_each_execution(self):
        self.configure_effort("high")
        self.enable()
        plan = self.app.save_plan({"name": "指定参数", "kinds": ["pelican"], "provider_ids": ["p1"],
                                   "model_override": "chosen-model", "reasoning_effort": "low"})
        saved = json.loads(self.app.connection.execute("SELECT data FROM plans WHERE id=?", (plan["id"],)).fetchone()[0])
        self.assertEqual((saved["model_override"], saved["reasoning_effort"]), ("chosen-model", "low"))
        self.assertEqual(self.calls, [])
        self.app.run_plan({"id": plan["id"]})
        self.finish()
        self.assertEqual(self.request_settings[-1], ("chosen-model", "low"))
        self.app.save_plan({**plan, "model_override": None, "reasoning_effort": "inherit"})
        self.app.run_plan({"id": plan["id"]})
        self.finish()
        self.assertEqual(self.request_settings[-1], ("test-model", "high"))
        self.configure_effort("xhigh")
        self.app.run_plan({"id": plan["id"]})
        self.finish()
        self.assertEqual(self.request_settings[-1], ("test-model", "xhigh"))

    def test_invalid_overrides_create_no_jobs_requests_or_plans(self):
        self.enable()
        for settings in ({"model_override": []}, {"model_override": "x\nmodel"}, {"model_override": "x" * 201},
                         {"reasoning_effort": []}, {"reasoning_effort": "unsupported"}):
            with self.subTest(settings=settings):
                with self.assertRaises(ValueError):
                    self.app.start({"provider_ids": ["p1"], "kinds": ["pelican"], **settings})
                with self.assertRaises(ValueError):
                    self.app.save_plan({"name": "invalid", "kinds": ["pelican"], **settings})
        self.assertEqual((self.calls, self.app.jobs, self.app.plans), ([], {}, {}))

    def test_worker_stdin_carries_frozen_settings_without_credentials_in_arguments(self):
        self.configure_effort("high")
        provider = self.app._inventory()[0]
        provider.model = "chosen-model"
        provider.reasoning_effort = "xhigh"
        child = mock.Mock()
        child.communicate.return_value = (json.dumps({"status": "completed", "request_count": 1}), None)
        with mock.patch("backend.subprocess.Popen", return_value=child) as spawn:
            self.app._collect_process(provider, "original", self.path / "unused", threading.Event(), "offline")
        payload = json.loads(child.communicate.call_args.args[0])
        self.assertEqual((payload["provider"]["model"], payload["provider"]["reasoning_effort"]), ("chosen-model", "xhigh"))
        self.assertEqual(payload["provider"]["api_key"], provider.api_key)
        self.assertNotIn(provider.api_key, str(spawn.call_args))

    def test_supplier_choices_survive_restart_and_drive_batches_and_provider_plans(self):
        with sqlite3.connect(self.source) as connection:
            connection.execute("INSERT INTO providers SELECT 'p2','第二供应商',app_type,0,settings_config,1 FROM providers WHERE id='p1'")
        self.app.set_enabled({"ids": ["p1", "p2"], "enabled": True})
        choices = {"p1": {"model_override": "model-a", "reasoning_effort": "high"},
                   "p2": {"model_override": "model-b", "reasoning_effort": "low"}}
        self.app.start({"provider_ids": ["p1", "p2"], "kinds": ["pelican"], "provider_options": choices})
        self.finish()
        choices["p1"]["model_override"] = "edited-after-submit"
        self.assertEqual(self.app.provider_settings["p1"]["model_override"], "model-a")
        self.app.close()
        self.app = Backend(self.path / "data", self.source, collector=self.collect,
                           detector_factory=lambda: Detector(self.analyzed), start_scheduler=False)
        inventory = self.app.snapshot()["providers"]
        self.assertEqual(inventory[0]["monitor_settings"], {"model_override": "model-a", "reasoning_effort": "high"})
        self.assertEqual(inventory[1]["monitor_settings"], {"model_override": "model-b", "reasoning_effort": "low"})
        self.request_settings.clear()
        self.app.start({"provider_ids": ["p1", "p2"], "kinds": ["pelican"]})
        self.finish()
        self.assertCountEqual(self.request_settings, [("model-a", "high"), ("model-b", "low")])
        plan = self.app.save_plan({"name": "使用各家参数", "kinds": ["pelican"], "use_provider_settings": True})
        self.request_settings.clear()
        self.app.run_plan({"id": plan["id"]})
        self.finish()
        self.assertCountEqual(self.request_settings, [("model-a", "high"), ("model-b", "low")])
        plan = self.app.save_plan({**plan, "use_provider_settings": False,
                                   "model_override": "plan-only", "reasoning_effort": "medium"})
        self.app.run_plan({"id": plan["id"]})
        self.finish()
        self.assertEqual(self.app.snapshot()["providers"][0]["monitor_settings"]["model_override"], "model-a")

    def test_discovery_uses_selected_supplier_models_endpoint_and_never_starts_generation(self):
        self.app._get_detector()  # Keep reference metadata independent of the host SDK cache.
        import httpx
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={"data": [{"id": "model-a", "supported_reasoning_efforts": ["low", "high"]}]})

        client = httpx.Client(transport=httpx.MockTransport(handle))
        with mock.patch("httpx.Client", return_value=client):
            result = self.app.provider_models({"provider_id": "p1"})
        self.assertEqual(str(requests[0].url), "https://offline.invalid/v1/models")
        self.assertEqual(requests[0].method, "GET")
        self.assertEqual(result["models"], [{"id": "model-a", "label": "model-a", "efforts": ["low", "high"], "reference": "unknown"}])
        self.assertEqual(result["source"], "api")
        self.assertNotIn("offline-key-never-export-this", json.dumps(result))
        self.assertEqual((self.calls, self.app.jobs, self.app.provider_settings), ([], {}, {}))

    def test_discovery_prefers_supplier_config_and_falls_back_without_other_supplier_models(self):
        self.app._get_detector()  # Keep reference metadata independent of the host SDK cache.
        import httpx
        with sqlite3.connect(self.source) as connection:
            raw = json.loads(connection.execute("SELECT settings_config FROM providers WHERE id='p1'").fetchone()[0])
            raw["modelCatalog"] = {"models": [{"model": "local-model", "displayName": "Local model", "baseInstructions": "never expose this"}]}
            connection.execute("UPDATE providers SET settings_config=? WHERE id='p1'", (json.dumps(raw),))
        with mock.patch("httpx.Client") as client:
            result = self.app.provider_models({"provider_id": "p1"})
            client.assert_not_called()
        self.assertEqual(result["models"], [{"id": "local-model", "label": "Local model", "efforts": [], "reference": "unknown"}])
        self.assertNotIn("never expose this", json.dumps(result))
        client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(403)))
        with mock.patch("httpx.Client", return_value=client):
            result = self.app.provider_models({"provider_id": "p1", "refresh": True})
        self.assertEqual(result["source"], "ccswitch")
        with sqlite3.connect(self.source) as connection:
            raw.pop("modelCatalog")
            connection.execute("UPDATE providers SET settings_config=? WHERE id='p1'", (json.dumps(raw),))
        client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
        with mock.patch("httpx.Client", return_value=client):
            result = self.app.provider_models({"provider_id": "p1"})
        self.assertEqual(result["source"], "local")
        self.assertEqual([model["id"] for model in result["models"]], ["test-model"])
        self.assertEqual(self.calls, [])

    def test_rejected_duplicate_does_not_replace_remembered_supplier_choice(self):
        self.enable()
        block = self.app.provider_locks.setdefault("p1", threading.Lock())
        block.acquire()
        try:
            self.app.start({"provider_ids": ["p1"], "kinds": ["pelican"],
                            "provider_options": {"p1": {"model_override": "accepted", "reasoning_effort": "high"}}})
            with self.assertRaises(ValueError):
                self.app.start({"provider_ids": ["p1"], "kinds": ["pelican"],
                                "provider_options": {"p1": {"model_override": "rejected", "reasoning_effort": "low"}}})
            self.assertEqual(self.app.provider_settings["p1"]["model_override"], "accepted")
        finally:
            block.release()
        self.finish()

    def test_inventory_enable_and_full_saved_flow(self):
        snapshot = self.app.snapshot()
        self.assertFalse(snapshot["providers"][0]["enabled"])
        self.assertNotIn("offline-key-never-export-this", json.dumps(snapshot))
        with self.assertRaises(ValueError):
            self.app.start({"provider_ids": ["p1"], "kinds": ["fingerprint"]})
        self.enable()
        result = self.app.start({"provider_ids": ["p1"], "kinds": ["fingerprint", "pelican"]})
        self.finish()
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.calls[:3], ["original-0", "original-1", "original-2"])
        self.assertEqual(self.calls[3], PELICAN_PROMPT)
        history = self.app.history()
        self.assertEqual(history["stats"]["completed"], 2)
        self.assertEqual(history["stats"]["request_count"], 4)
        job = next(j for j in history["items"] if j["kind"] == "pelican")
        artifact = self.app.artifact({"job_id": job["id"]})
        self.assertTrue(Path(artifact["path"]).is_file())
        detail = self.app.detail({"id": result["job_ids"][0]})
        self.assertEqual(len(detail["replies"]), 3)
        self.assertEqual(detail["analysis"]["prediction_name"], "offline-candidate")
        self.assertNotIn("offline-key-never-export-this", json.dumps(self.app.snapshot()))

    def test_chat_worker_completes_numeric_and_pelican_jobs_against_a_local_stub(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            """Serve deterministic Chat replies only on a loopback test socket."""

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, payload))
                prompt = payload["messages"][0]["content"]
                reply = "<!doctype html><html><body><svg></svg></body></html>" if prompt == PELICAN_PROMPT else "3, 4, 5"
                body = json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
                                   "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                """Keep mock request headers and bodies out of test output."""

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sqlite3.connect(self.source) as connection:
                settings = json.loads(connection.execute("SELECT settings_config FROM providers WHERE id='p1'").fetchone()[0])
                settings["config"] = settings["config"].replace("https://offline.invalid/v1", f"http://127.0.0.1:{server.server_port}/v1").replace('wire_api = "responses"', 'wire_api = "chat"')
                connection.execute("UPDATE providers SET settings_config=? WHERE id='p1'", (json.dumps(settings),))
            self.enable()
            self.app.collector = self.app._collect_process
            # The isolated stub must bypass developer proxy configuration as well.
            with mock.patch.dict("os.environ", {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
                result = self.app.start({"provider_ids": ["p1"], "kinds": ["fingerprint", "pelican"], "reasoning_effort": "high"})
                self.finish(timeout=12)
            jobs = [self.app.detail({"id": job_id})["job"] for job_id in result["job_ids"]]
            self.assertEqual([job["status"] for job in jobs], ["completed", "completed"])
            self.assertEqual(len(received), 4)
            self.assertTrue(all(path == "/v1/chat/completions" and body["reasoning_effort"] == "high" for path, body in received))
            self.assertEqual(self.app.snapshot()["providers"][0]["latest_round"]["usage"]["total_tokens"], 12)
            self.assertTrue(jobs[1]["has_html"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_reference_metadata_distinguishes_exact_grouped_and_unlisted_models(self):
        from types import SimpleNamespace
        self.app.detector = SimpleNamespace(_scorer=SimpleNamespace(models=[
            ("gpt-6-astra", "gpt-6-astra/6.1-sol", "gpt", "GPT"),
            ("other-model", "other-model", "other", "Other")]))
        result = self.app.reference_status()
        self.assertTrue(result["ready"])
        self.assertEqual(result["models"]["gpt-6.1-sol"], "grouped")
        self.assertEqual(result["models"]["other-model"], "listed")
        self.assertNotIn("unlisted-model", result["models"])

    def test_inflight_round_keeps_its_reference_after_an_update(self):
        self.enable()
        entered, release = threading.Event(), threading.Event()
        original = self.app.collector

        def collect(*args):
            entered.set()
            self.assertTrue(release.wait(3))
            return original(*args)

        self.app.collector = collect
        try:
            result = self.app.start({"provider_ids": ["p1"], "kinds": ["fingerprint"]})
            self.assertTrue(entered.wait(3))
            self.app.detector = mock.Mock()
            self.app.detector.analyze.side_effect = AssertionError("unexpected new scorer")
        finally:
            release.set()
        self.finish()
        job = self.app.jobs[result["job_ids"][0]]
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["analysis"]["prediction_name"], "offline-candidate")

    def test_inflight_request_is_visible_before_the_collector_returns(self):
        entered = threading.Event()
        release = threading.Event()

        def streaming(provider, prompt, out_dir, cancelled, job_id):
            out_dir.mkdir()
            (out_dir / "reply.raw.txt").write_text("3, 4")
            (out_dir / "attempt.json").write_text(json.dumps({
                "status": "running", "request_count": 1, "http_status": 200, "usage": None}))
            entered.set()
            if not release.wait(3):
                raise RuntimeError("offline stream was not released")
            (out_dir / "reply.raw.txt").write_text("3, 4, 5")
            return {"status": "completed", "request_count": 1, "http_status": 200,
                    "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30}}

        self.app.collector = streaming
        self.enable()
        result = self.app.start({"provider_ids": ["p1"], "kinds": ["fingerprint"]})
        try:
            self.assertTrue(entered.wait(2))
            job_id = result["job_ids"][0]
            before = self.app.connection.execute("SELECT data FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
            detail = self.app.detail({"id": job_id})
            self.assertEqual(detail["job"]["request_count"], 1)
            self.assertEqual(detail["attempts"][0]["http_status"], 200)
            self.assertEqual(detail["attempts"][0]["status"], "running")
            self.assertEqual(detail["replies"][0]["text"], "3, 4")
            self.assertEqual(detail["usage"]["request_count"], 1)
            self.assertIsNone(detail["usage"]["total_tokens"])
            snapshot = self.app.snapshot()
            self.assertEqual(snapshot["providers"][0]["latest_round"]["fingerprint"]["request_count"], 1)
            self.assertEqual(snapshot["jobs"][0]["request_count"], 1)
            self.assertEqual(snapshot["stats"]["request_count"], 1)
            history = self.app.history({"kind": "fingerprint"})
            self.assertEqual(history["items"][0]["attempts"][0]["http_status"], 200)
            self.assertEqual(history["stats"]["usage"]["request_count"], 1)
            self.assertEqual(self.app.jobs[job_id]["attempts"], [])
            self.assertEqual(self.app.jobs[job_id]["request_count"], 0)
            self.assertEqual(before, self.app.connection.execute(
                "SELECT data FROM jobs WHERE id=?", (job_id,)).fetchone()[0])

            folder = self.app.root / "runs" / job_id / "sample-1-attempt-1"
            (folder / "reply.raw.txt").write_bytes(b"\xe9\xb9")
            self.assertEqual(self.app.detail({"id": job_id})["replies"][0]["text"], "回复正在写入，请稍后查看")
            (folder / "attempt.json").write_text('{"status":')
            self.assertEqual(self.app.detail({"id": job_id})["attempts"], [])
        finally:
            release.set()
        self.finish()
        finished = self.app.detail({"id": result["job_ids"][0]})
        self.assertEqual(finished["job"]["request_count"], 3)
        self.assertEqual(len(finished["attempts"]), 3)
        self.assertEqual(finished["usage"]["total_tokens"], 90)

    def test_live_retry_overlay_preserves_saved_validation_and_ignores_unsafe_files(self):
        provider = self.app.snapshot()["providers"][0]
        first = {"relative_dir": "runs/live-retry/sample-1-attempt-1", "sample": 1, "attempt": 1,
                 "label": "样本 1 · 尝试 1", "request_count": 1, "status": "failed",
                 "validation": {"valid": False}, "usage": {"total_tokens": 30}}
        job = {"id": "live-retry", "batch_id": "live", "provider_id": "p1", "provider_name": "测试供应商",
               "base_url": provider["base_url"], "model": provider["model"], "api": provider["api"],
               "kind": "fingerprint", "status": "running", "request_count": 1, "retry_count": 0,
               "created_at": "2026-11-18T10:00:00+08:00", "attempts": [first], "replies": []}
        self.app.jobs[job["id"]] = job
        self.app.cancelled[job["id"]] = threading.Event()
        self.app._save("jobs", job)
        for number in (1, 2):
            directory = self.app.root / "runs/live-retry" / f"sample-1-attempt-{number}"
            directory.mkdir(parents=True)
            (directory / "attempt.json").write_text(json.dumps({
                "status": "running", "request_count": 1, "http_status": 200}))
            (directory / "reply.raw.txt").write_text("")
        outside = self.path / "outside-attempt.json"
        outside.write_text(json.dumps({"request_count": 999, "usage": {"total_tokens": 999}}))
        unsafe = self.app.root / "runs/live-retry/sample-2-attempt-1"
        unsafe.mkdir()
        (unsafe / "attempt.json").symlink_to(outside)

        before = self.app.connection.execute("SELECT data FROM jobs WHERE id=?", (job["id"],)).fetchone()[0]
        for _ in range(2):
            detail = self.app.detail({"id": job["id"]})
            self.assertEqual(detail["job"]["request_count"], 2)
            self.assertEqual(detail["job"]["retry_count"], 1)
            self.assertEqual(len(detail["attempts"]), 2)
            self.assertEqual(detail["attempts"][0], first)
            self.assertEqual(detail["usage"]["total_tokens"], 30)
            self.assertEqual(detail["usage"]["request_count"], 2)
            self.assertFalse(detail["usage"]["complete"])
        self.assertEqual(job["request_count"], 1)
        self.assertEqual(before, self.app.connection.execute(
            "SELECT data FROM jobs WHERE id=?", (job["id"],)).fetchone()[0])

    def test_provider_rounds_do_not_mix_latest_results_from_different_batches(self):
        provider = self.app.snapshot()["providers"][0]
        base = {"provider_id": "p1", "provider_name": "测试供应商", "model": provider["model"],
                "base_url": provider["base_url"], "api": provider["api"], "status": "completed",
                "created_at": "2026-11-17T10:00:00+08:00", "finished_at": "2026-11-17T10:01:00+08:00"}
        older = {**base, "id": "old-fp", "batch_id": "older", "kind": "fingerprint"}
        latest = {**base, "id": "new-pelican", "batch_id": "newer", "kind": "pelican", "has_html": True,
                  "created_at": "2026-11-18T10:00:00+08:00"}
        self.app.jobs = {j["id"]: j for j in (older, latest)}
        result = self.app.snapshot()["providers"][0]
        self.assertEqual(result["latest_round"]["id"], "newer")
        self.assertIsNone(result["latest_round"]["fingerprint"])
        self.assertEqual(result["latest_round"]["pelican"]["job_id"], "new-pelican")
        self.assertEqual(result["assessment"]["label"], "本轮未测指纹")
        self.assertEqual(result["latest_fingerprint"]["job_id"], "old-fp")

    def test_saved_usage_is_read_through_round_history_and_detail_without_rewriting_jobs(self):
        self.enable()
        original = self.app.collector

        def with_usage(*args):
            result = original(*args)
            return {**result, "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30,
                                       "input_tokens_details": {"cached_tokens": 5},
                                       "output_tokens_details": {"reasoning_tokens": 7}}}

        self.app.collector = with_usage
        result = self.app.start({"provider_ids": ["p1"], "kinds": ["fingerprint", "pelican"]})
        self.finish()
        before = self.app.connection.execute("SELECT id,data FROM jobs ORDER BY id").fetchall()
        snapshot = self.app.snapshot()
        latest = snapshot["providers"][0]["latest_round"]
        self.assertEqual(latest["usage"]["total_tokens"], 120)
        self.assertEqual(latest["usage"]["request_count"], 4)
        self.assertEqual(latest["fingerprint"]["usage"]["total_tokens"], 90)
        self.assertEqual(latest["pelican"]["usage"]["total_tokens"], 30)
        self.assertEqual(snapshot["stats"]["usage"]["total_tokens"], 120)
        self.assertTrue(all(job["usage"]["complete"] for job in snapshot["jobs"]))
        history = self.app.history({"kind": "fingerprint"})
        self.assertEqual(history["stats"]["usage"]["total_tokens"], 90)
        self.assertEqual(history["items"][0]["usage"]["input_tokens"], 30)
        detail = self.app.detail({"id": result["job_ids"][0]})
        self.assertEqual(detail["usage"]["total_tokens"], 90)
        self.assertEqual(detail["job"]["usage"], detail["usage"])
        self.assertNotIn("usage", self.app.jobs[result["job_ids"][0]])
        self.assertEqual(before, self.app.connection.execute("SELECT id,data FROM jobs ORDER BY id").fetchall())
        self.assertEqual(len(self.calls), 4)

    def test_latest_round_usage_excludes_other_batches_and_keeps_missing_history_unknown(self):
        provider = self.app.snapshot()["providers"][0]
        base = {"provider_id": "p1", "provider_name": "测试供应商", "model": provider["model"],
                "base_url": provider["base_url"], "api": provider["api"], "status": "completed",
                "created_at": "2026-11-17T10:00:00+08:00", "kind": "pelican", "request_count": 1}
        older = {**base, "id": "old-usage", "batch_id": "older",
                 "attempts": [{"request_count": 1, "usage": {"total_tokens": 999}}]}
        latest = {**base, "id": "new-usage", "batch_id": "newer", "created_at": "2026-11-18T10:00:00+08:00",
                  "attempts": [{"request_count": 1, "usage": None}]}
        self.app.jobs = {j["id"]: j for j in (older, latest)}
        for job in self.app.jobs.values():
            self.app._save("jobs", job)
        snapshot = self.app.snapshot()
        self.assertIsNone(snapshot["providers"][0]["latest_round"]["usage"]["total_tokens"])
        self.assertEqual(snapshot["stats"]["usage"]["total_tokens"], 999)
        self.assertFalse(snapshot["stats"]["usage"]["complete"])
        self.assertIsNone(self.app.history({"date_from": "2026-11-18"})["stats"]["usage"]["total_tokens"])
        self.assertEqual(self.calls, [])

    def test_current_configuration_and_failed_latest_preserve_historical_evidence(self):
        provider = self.app.snapshot()["providers"][0]
        analysis = {"decision": "scored", "used_outputs": 3,
                    "results": [{"model": "gpt-5.6-luna", "probability": .999},
                                {"model": "test-model", "probability": .001}]}
        base = {"provider_id": "p1", "provider_name": "测试供应商", "model": provider["model"],
                "base_url": provider["base_url"], "api": provider["api"], "kind": "fingerprint",
                "status": "completed", "analysis": analysis}
        jobs = [{**base, "id": f"fp-{index}", "batch_id": f"batch-{index}",
                 "created_at": f"2026-11-18T10:0{index}:00+08:00"} for index in range(7)]
        jobs[-1].update(status="failed", error="HTTP 403", analysis=None)
        self.app.jobs = {j["id"]: j for j in jobs}
        for job in jobs:
            self.app._save("jobs", job)
        result = self.app.snapshot()["providers"][0]
        self.assertEqual(result["assessment"]["code"], "error")
        self.assertIsNone(result["assessment"]["score"])
        self.assertEqual(len(result["fingerprint_recent"]), 5)
        self.assertEqual(result["fingerprint_recent"][1]["score"], 99.9)
        self.assertEqual(result["fingerprint_recent"][0]["job_id"], "fp-6")
        jobs[-1]["model"] = "changed-model"
        result = self.app.snapshot()["providers"][0]
        self.assertEqual(result["assessment"]["code"], "config_changed")
        self.assertIsNone(result["assessment"]["score"])
        self.assertFalse(result["latest_round"]["config_current"])
        self.assertNotIn("fp-6", [item["job_id"] for item in result["fingerprint_recent"]])
        self.assertEqual(self.app.history()["items"][1]["assessment"]["code"], "mismatch")

    def test_imported_utc_and_local_records_are_ordered_by_actual_time(self):
        provider = self.app.snapshot()["providers"][0]
        base = {"provider_id": "p1", "provider_name": "测试供应商", "model": provider["model"],
                "base_url": provider["base_url"], "api": provider["api"], "status": "completed"}
        utc = {**base, "id": "utc", "batch_id": "utc-round", "kind": "fingerprint",
               "created_at": "2026-11-18T10:00:00+00:00", "started_at": "2026-11-18T10:00:00+00:00",
               "finished_at": "2026-11-18T10:02:00+00:00"}
        local = {**base, "id": "local", "batch_id": "local-round", "kind": "pelican",
                 "created_at": "2026-11-18T17:59:00+08:00", "started_at": "2026-11-18T17:59:00+08:00",
                 "finished_at": "2026-11-18T18:01:00+08:00"}
        self.app.jobs = {j["id"]: j for j in (utc, local)}
        for job in (utc, local):
            self.app._save("jobs", job)
        self.assertEqual(self.app.snapshot()["providers"][0]["latest_round"]["id"], "utc-round")
        self.assertEqual(self.app.history()["items"][0]["id"], "utc")
        local["batch_id"] = "utc-round"
        combined = self.app.snapshot()["providers"][0]["latest_round"]
        self.assertEqual(combined["created_at"], local["created_at"])
        self.assertEqual(combined["started_at"], local["started_at"])
        self.assertEqual(combined["finished_at"], utc["finished_at"])

    def test_raw_replies_go_to_fingerprint_engine_without_exact_count_retry(self):
        self.mode = "near-valid"
        self.enable()
        self.app.start({"provider_ids": ["p1"], "kinds": ["fingerprint"]})
        self.finish()
        self.assertEqual(self.calls, ["original-0", "original-1", "original-2"])
        fingerprint = self.app.history()["items"][0]
        self.assertEqual(fingerprint["status"], "completed")
        self.assertEqual(fingerprint["retry_count"], 0)
        self.assertEqual(len(fingerprint["attempts"]), 3)
        self.assertNotIn("validation", fingerprint["attempts"][0])
        self.assertEqual(self.analyzed[0], {"text": "3, 4", "expected_count": 3})
        self.assertEqual(self.app.detail({"id": fingerprint["id"]})["analysis"]["prediction_name"],
                         "offline-candidate")

    def test_forbidden_stops_provider_with_no_retry(self):
        self.mode = "403"
        self.enable()
        self.app.start({"provider_ids": ["p1"], "kinds": ["fingerprint", "pelican"]})
        self.finish()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.app.history()["stats"]["request_count"], 1)
        self.assertEqual(sorted(j["status"] for j in self.app.jobs.values()), ["failed", "skipped"])

    def test_plan_save_does_not_request_and_manual_run_respects_switch(self):
        plan = self.app.save_plan({"name": "每小时", "mode": "interval", "interval_minutes": 60,
                                   "enabled": True, "provider_ids": ["p1"], "kinds": ["pelican"]})
        self.assertGreater(plan["next_run"], time.time())
        self.assertEqual(self.calls, [])
        skipped = self.app.run_plan({"id": plan["id"]})
        self.assertEqual(self.app.jobs[skipped["job_ids"][0]]["status"], "skipped")
        self.assertEqual(self.calls, [])
        self.enable()
        future = plan["next_run"]
        self.app.run_plan({"id": plan["id"]})
        self.finish()
        self.assertEqual(self.app.plans[plan["id"]]["next_run"], future)
        self.assertEqual(self.calls, [PELICAN_PROMPT])
        self.app.delete_plan({"id": plan["id"]})
        self.assertEqual(len(self.app.snapshot()["plans"]), 0)
        self.assertEqual(self.app.history()["stats"]["total"], 2)

    def test_artifact_traversal_and_cancel_queued(self):
        with self.assertRaises(ValueError):
            self.app._inside("../source.db")
        with self.assertRaises(ValueError):
            self.app.artifact({"job_id": "missing"})
        self.enable()
        block = self.app.provider_locks.setdefault("p1", __import__("threading").Lock())
        block.acquire()
        try:
            self.app.start({"provider_ids": ["p1"], "kinds": ["pelican"]})
            self.app.cancel()
            self.assertTrue(all(j["status"] == "cancelled" for j in self.app.jobs.values()))
        finally:
            block.release()
        self.finish()
        self.assertEqual(self.calls, [])

    def test_due_enabled_schedule_dispatches_once_and_pause_stops_future(self):
        self.enable()
        plan = self.app.save_plan({"name": "定时验证", "enabled": True, "mode": "interval",
                                   "interval_minutes": 15, "kinds": ["pelican"], "provider_ids": []})
        self.app.plans[plan["id"]]["next_run"] = time.time() - 1
        self.app.scheduler = threading.Thread(target=self.app._schedule_loop, daemon=True)
        self.app.scheduler.start()
        deadline = time.monotonic() + 3
        while not self.calls and time.monotonic() < deadline:
            time.sleep(0.01)
        self.finish()
        self.assertEqual(self.calls, [PELICAN_PROMPT])
        self.assertGreater(self.app.plans[plan["id"]]["next_run"], time.time())
        self.app.save_plan({**self.app.plans[plan["id"]], "enabled": False})
        self.assertIsNone(self.app.plans[plan["id"]]["next_run"])

    def test_late_schedule_after_sleep_is_missed_without_request(self):
        self.enable()
        plan = self.app.save_plan({"name": "休眠验证", "enabled": True, "mode": "interval",
                                   "interval_minutes": 15, "kinds": ["pelican"], "provider_ids": []})
        self.app.plans[plan["id"]]["next_run"] = time.time() - 120
        self.app.scheduler = threading.Thread(target=self.app._schedule_loop, daemon=True)
        self.app.scheduler.start()
        deadline = time.monotonic() + 3
        while not self.app.plans[plan["id"]].get("last_status") and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.app.plans[plan["id"]]["last_status"], "missed")
        self.assertEqual(self.calls, [])

    def test_close_interrupts_actual_child_process(self):
        self.enable()
        self.app.collector = self.app._collect_process
        real_popen = __import__("subprocess").Popen
        children = []
        def local_child(command, **kwargs):
            process = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
            children.append(process)
            return process
        with mock.patch("backend.subprocess.Popen", side_effect=local_child):
            self.app.start({"provider_ids": ["p1"], "kinds": ["pelican"]})
            deadline = time.monotonic() + 3
            while not children and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(children)
            self.app.close()
        self.assertIsNotNone(children[0].poll())

    def test_jsonl_protocol_and_pipe_shutdown_are_clean(self):
        program = Path(__file__).resolve().parents[1] / "core" / "backend.py"
        process = subprocess.Popen([sys.executable, str(program), "--data-dir", str(self.path / "daemon"),
                                    "--db", str(self.source)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                   env={**__import__("os").environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
                                        "LM_MONITOR_REFERENCE_AUTO_UPDATE": "0"})
        try:
            process.stdin.write(json.dumps({"id": 7, "method": "snapshot", "params": {}}) + "\n")
            process.stdin.flush()
            line = process.stdout.readline()
            response = json.loads(line)
            self.assertEqual(response["id"], 7)
            self.assertEqual(response["result"]["providers"][0]["name"], "测试供应商")
            self.assertNotIn("offline-key-never-export-this", line)
            process.stdin.close()
            process.stdin = None
            process.communicate(timeout=4)
            self.assertEqual(process.returncode, 0)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()


if __name__ == "__main__":
    unittest.main()
