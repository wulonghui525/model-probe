"""Verify dual-source lifecycle and secret boundaries without calling a model service."""

import base64
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from backend import Backend


class ProviderManagementChecks(unittest.TestCase):
    """Exercise real storage, queueing and synchronization with fictional credentials."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / "ccswitch.db"
        self.source_connection = sqlite3.connect(self.source)
        self.source_connection.execute("CREATE TABLE providers(id TEXT, name TEXT, app_type TEXT, is_current INT, settings_config TEXT, sort_index INT)")
        self.config = {"auth": {"OPENAI_API_KEY": "source-offline-key"}, "config":
                       'model="source-model"\nmodel_provider="test"\n[model_providers.test]\nbase_url="https://shared.invalid/v1"\nwire_api="responses"\n'}
        self.source_connection.execute("INSERT INTO providers VALUES (?,?,?,?,?,?)", ("source-one", "Same name", "codex", 1, json.dumps(self.config), 0))
        self.source_connection.commit()
        self.calls = []
        self.app = Backend(self.root / "data", self.source, collector=self.collect, start_scheduler=False)

    def tearDown(self):
        self.app.close()
        self.source_connection.close()
        self.temporary.cleanup()

    def collect(self, provider, prompt, out_dir, cancelled, job_id):
        """Capture which credentials would be used without sending any HTTP request."""
        self.calls.append((provider.id, provider.api_key, provider.model, provider.api))
        out_dir.mkdir()
        (out_dir / "reply.raw.txt").write_text("<!doctype html><html><body><svg></svg></body></html>")
        return {"status": "completed", "request_count": 1, "http_status": 200}

    def save(self, **changes):
        """Use synthetic ciphertext; desktop encryption itself is checked by host tests."""
        values = {"name": "Same name", "base_url": "https://shared.invalid/v1", "api": "chat_completions",
                  "model": "local-model", "reasoning_effort": None, "runtime_key": "local-offline-key",
                  "encrypted_key": base64.b64encode(b"synthetic-encrypted-value").decode()}
        values.update(changes)
        return self.app.save_provider(values)["id"]

    def finish(self):
        """Wait for actual offline workers to publish their terminal states."""
        deadline = time.monotonic() + 3
        while any(job["status"] in {"queued", "running"} for job in self.app.jobs.values()) and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(any(job["status"] in {"queued", "running"} for job in self.app.jobs.values()))

    def test_local_and_source_same_address_keep_identity_keys_and_read_only_source(self):
        original = self.source_connection.execute("SELECT * FROM providers").fetchall()
        identifier = self.save()
        snapshot = self.app.snapshot()
        self.assertEqual(len(snapshot["providers"]), 2)
        self.assertFalse(next(p for p in snapshot["providers"] if p["id"] == identifier)["enabled"])
        self.app.set_enabled({"ids": [identifier, "source-one"], "enabled": True})
        self.app.start({"provider_ids": [identifier, "source-one"], "kinds": ["pelican"]})
        self.finish()
        self.assertEqual({row[:2] for row in self.calls}, {(identifier, "local-offline-key"), ("source-one", "source-offline-key")})
        self.assertEqual(self.source_connection.execute("SELECT * FROM providers").fetchall(), original)
        self.assertNotIn("local-offline-key", json.dumps(self.app.snapshot()))
        self.assertNotIn("synthetic-encrypted-value", json.dumps(self.app.snapshot()))
        for path in (self.root / "data").glob("monitor.db*"):
            self.assertNotIn(b"local-offline-key", path.read_bytes())
        self.assertEqual(self.app.jobs[next(j for j in self.app.jobs if self.app.jobs[j]["provider_id"] == identifier)]["model_source"], "local")

    def test_restart_requires_unlock_blank_edits_keep_key_and_archive_keeps_history(self):
        identifier = self.save(enabled=True)
        self.app.start({"provider_ids": [identifier], "kinds": ["pelican"]})
        self.finish()
        self.save(id=identifier, runtime_key=None, name="Renamed")
        self.assertEqual(self.app.runtime_keys[identifier], "local-offline-key")
        self.app.close()
        self.app = Backend(self.root / "data", self.source, collector=self.collect, start_scheduler=False)
        local = next(p for p in self.app.snapshot()["providers"] if p["id"] == identifier)
        self.assertFalse(local["ready"])
        self.assertEqual(len(self.app.local_credentials()), 1)
        self.app.load_local_credentials({"keys": {}, "errors": {identifier: True}})
        self.assertIn("无法解密", next(p for p in self.app.snapshot()["providers"] if p["id"] == identifier)["reason"])
        self.app.load_local_credentials({"keys": {identifier: "local-offline-key"}})
        self.assertTrue(next(p for p in self.app.snapshot()["providers"] if p["id"] == identifier)["ready"])
        self.app.archive_provider({"id": identifier})
        self.assertNotIn(identifier, [p["id"] for p in self.app.snapshot()["providers"]])
        self.assertIn(identifier, [p["id"] for p in self.app.snapshot()["history_providers"]])
        self.assertEqual(len(self.app.history({"provider_id": identifier})["items"]), 1)
        self.assertEqual(self.app.local_credentials(), [])

    def test_sync_add_update_failure_remove_restore_and_legacy_enablement(self):
        # Reproduce a v0.2 database with enablement saved before the first source snapshot.
        self.app.connection.execute("INSERT INTO enabled VALUES ('source-one',1)")
        self.app.connection.commit()
        self.assertEqual(self.app.sync_ccswitch()["added"], 1)
        self.assertTrue(self.app.snapshot()["providers"][0]["enabled"])
        self.assertEqual(self.app.sync_ccswitch()["added"], 0)
        self.app.provider_settings["source-one"] = {"model_override": "chosen-model", "reasoning_effort": "high"}
        self.source_connection.execute("UPDATE providers SET name='Updated'")
        self.source_connection.commit()
        self.assertEqual(self.app.sync_ccswitch()["updated"], 1)
        self.assertEqual(self.app.snapshot()["providers"][0]["monitor_settings"]["model_override"], "chosen-model")
        identifier = self.save(enabled=True)
        with mock.patch("backend.load_providers", side_effect=sqlite3.OperationalError("offline locked")):
            providers = {p["id"]: p for p in self.app.snapshot()["providers"]}
            self.assertFalse(providers["source-one"]["ready"])
            self.assertTrue(providers[identifier]["ready"])
            self.assertEqual(self.app.providers["source-one"]["source_status"], "available")
            self.app.start({"provider_ids": [identifier], "kinds": ["pelican"]})
            self.finish()
        self.source_connection.execute("DELETE FROM providers")
        self.source_connection.commit()
        self.assertEqual(self.app.sync_ccswitch()["removed"], 1)
        self.source_connection.execute("INSERT INTO providers VALUES (?,?,?,?,?,?)", ("source-one", "Returned", "codex", 0, json.dumps(self.config), 0))
        self.source_connection.commit()
        self.app.sync_ccswitch()
        self.assertFalse(next(p for p in self.app.snapshot()["providers"] if p["id"] == "source-one")["enabled"])

    def test_no_source_and_fixed_plan_record_skips_without_blocking_local(self):
        identifier = self.save(enabled=True)
        removed = self.save()
        self.app.archive_provider({"id": removed})
        self.app.configure_ccswitch({"enabled": False})
        plan = self.app.save_plan({"name": "mixed", "provider_ids": [identifier, removed, "source-one"], "kinds": ["pelican"]})
        result = self.app.run_plan({"id": plan["id"]})
        self.finish()
        jobs = [self.app.jobs[i] for i in result["job_ids"]]
        self.assertEqual(sorted(j["status"] for j in jobs), ["completed", "skipped", "skipped"])
        self.assertTrue(all(j["request_count"] == 0 for j in jobs if j["status"] == "skipped"))
        self.assertEqual(len(self.calls), 1)
        self.app.configure_ccswitch({"enabled": True, "path": str(self.root / "missing.db")})
        self.assertTrue(next(p for p in self.app.snapshot()["providers"] if p["id"] == identifier)["ready"])

    def test_validation_active_edits_and_model_discovery_failure(self):
        for changes in ({"base_url": "http://remote.invalid/v1"}, {"api": "native-gemini"},
                        {"api": "responses", "base_url": "https://remote.invalid/v1/chat/completions"},
                        {"name": "local-offline-key"}, {"encrypted_key": "plaintext"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.save(**changes)
        identifier = self.save(enabled=True)
        import httpx
        with mock.patch("httpx.Client.get", side_effect=httpx.ConnectError("offline")):
            result = self.app.provider_models({"provider_id": identifier})
        self.assertEqual(result["models"][0]["id"], "local-model")
        release = threading.Event()
        entered = threading.Event()
        collector = self.app.collector

        def hold(*args):
            """Keep a real task active while attempting connection edits."""
            entered.set()
            release.wait(2)
            return collector(*args)

        self.app.collector = hold
        try:
            self.app.start({"provider_ids": [identifier], "kinds": ["pelican"]})
            self.assertTrue(entered.wait(2))
            with self.assertRaises(ValueError):
                self.save(id=identifier)
            with self.assertRaises(ValueError):
                self.app.archive_provider({"id": identifier})
        finally:
            release.set()
        self.finish()

    def test_local_fingerprint_keeps_raw_samples_and_supplier_choices(self):
        identifier = self.save(enabled=True)
        samples = []

        def analyze(accepted, strict):
            """Observe all raw replies reaching the same engine boundary as CCSwitch jobs."""
            self.assertTrue(strict)
            samples.extend(accepted)
            return {"decision": "scored", "prediction_name": "offline-candidate", "probability": .7}

        def capture(provider, prompt, out_dir, cancelled, job_id):
            """Return a short numeric sample deliberately below the prompt's expected count."""
            self.calls.append((provider.id, provider.api_key, provider.model, provider.api))
            out_dir.mkdir()
            (out_dir / "reply.raw.txt").write_text("3, 4")
            return {"status": "completed", "request_count": 1, "http_status": 200}

        self.app.collector = capture
        self.app.detector = SimpleNamespace(analyze=analyze)
        self.app.challenge_factory = lambda: [{"prompt": "offline numeric", "expected_count": 3} for _ in range(3)]
        self.app.start({"provider_ids": [identifier], "kinds": ["fingerprint"],
                        "provider_options": {identifier: {"model_override": "selected-local-model", "reasoning_effort": "high"}}})
        self.finish()
        self.assertEqual(samples, [{"text": "3, 4", "expected_count": 3}] * 3)
        self.assertEqual(len(self.calls), 3)
        self.assertTrue(all(call[2] == "selected-local-model" for call in self.calls))
        before = next(p for p in self.app.snapshot()["providers"] if p["id"] == identifier)
        self.assertEqual(before["monitor_settings"], {"model_override": "selected-local-model", "reasoning_effort": "high"})
        self.save(id=identifier, runtime_key="changed-offline-key")
        after = next(p for p in self.app.snapshot()["providers"] if p["id"] == identifier)
        self.assertEqual(before["monitor_settings"], after["monitor_settings"])
        self.assertFalse(after["latest_round"]["config_current"])


if __name__ == "__main__":
    unittest.main()
