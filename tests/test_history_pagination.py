"""Check SQL round pagination, full-filter statistics and legacy ordering with no model traffic."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from backend import Backend


class HistoryPaginationChecks(unittest.TestCase):
    """Seed only SQLite so the in-memory task registry cannot accidentally satisfy a history query."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.app = Backend(self.root / "data", self.root / "missing.db", start_scheduler=False)

    def tearDown(self):
        self.app.close()
        self.temporary.cleanup()

    def seed(self, count):
        """Interleave timestamps of paired tests to expose pagination that wrongly slices jobs."""
        rows = []
        start = datetime(2026, 11, 1, tzinfo=timezone(timedelta(hours=8)))
        for index in range(count):
            for kind in ("fingerprint", "pelican"):
                job = {"id": f"job-{index:04}-{kind}", "provider_id": "p1", "provider_name": "Offline",
                       "batch_id": f"round-{index:04}", "kind": kind, "model": "offline-model",
                       "base_url": "https://offline.invalid/v1", "api": "responses", "has_html": False,
                       "created_at": (start + timedelta(hours=index, minutes=-90 if kind == "pelican" else 0)).isoformat(),
                       "status": "failed" if kind == "fingerprint" and index % 5 == 0 else "completed",
                       "request_count": 3 if kind == "fingerprint" else 1,
                       "attempts": [{"request_count": 1, "usage": {"input_tokens": 2, "output_tokens": 8, "total_tokens": 10}}
                                    for _ in range(3 if kind == "fingerprint" else 1)]}
                rows.append((job["id"], json.dumps(job)))
        self.app.connection.executemany("INSERT INTO jobs VALUES (?,?)", rows)
        self.app.connection.commit()

    def test_twenty_rounds_per_page_keep_pairs_and_global_counts_and_usage(self):
        self.seed(45)
        results = [self.app.history({"page": page}) for page in (1, 2, 3)]
        self.assertEqual(self.app.jobs, {}, "history must read persisted data")
        seen = set()
        for page, result in enumerate(results, 1):
            self.assertEqual(result["pagination"], {"page": page, "page_size": 20, "total_rounds": 45, "total_pages": 3})
            groups = {}
            for job in result["items"]:
                groups.setdefault((job["provider_id"], job["batch_id"]), set()).add(job["kind"])
                self.assertNotIn(job["id"], seen)
                seen.add(job["id"])
            self.assertEqual(len(groups), 20 if page < 3 else 5)
            self.assertTrue(all(kinds == {"fingerprint", "pelican"} for kinds in groups.values()))
            self.assertEqual(result["stats"]["total"], 90)
            self.assertEqual(result["stats"]["completed"], 81)
            self.assertEqual(result["stats"]["failed"], 9)
            self.assertEqual(result["stats"]["request_count"], 180)
            self.assertEqual(result["stats"]["usage"]["total_tokens"], 1800)
            self.assertTrue(result["stats"]["usage"]["complete"])
        self.assertEqual(len(seen), 90)
        self.assertEqual(results[0]["items"][0]["batch_id"], "round-0044")
        self.assertEqual(self.app.history({"page": 999})["pagination"]["page"], 3)

    def test_filters_count_matching_rounds_and_preserve_item_filter_semantics(self):
        self.seed(45)
        result = self.app.history({"provider_id": "p1", "kind": "fingerprint", "status": "failed", "date_from": "2026-11-01", "date_to": "2026-11-02"})
        self.assertEqual(result["pagination"]["total_rounds"], 9)
        self.assertEqual(len(result["items"]), 9)
        self.assertTrue(all(job["kind"] == "fingerprint" and job["status"] == "failed" for job in result["items"]))
        self.assertEqual(result["stats"]["request_count"], 27)
        self.assertEqual(result["stats"]["usage"]["total_tokens"], 270)
        self.assertEqual(self.app.history({"kind": "pelican", "page": 2})["pagination"]["page"], 2)
        empty = self.app.history({"provider_id": "p1' OR 1=1 --", "page": 5})
        self.assertEqual(empty["items"], [])
        self.assertEqual(empty["pagination"], {"page": 1, "page_size": 20, "total_rounds": 0, "total_pages": 1})
        self.assertIsNone(empty["stats"]["usage"]["total_tokens"])

    def test_more_than_five_hundred_items_remain_accessible(self):
        self.seed(260)
        last = self.app.history({"page": 13})
        self.assertEqual(len(last["items"]), 40)
        self.assertEqual(last["pagination"]["total_rounds"], 260)
        self.assertEqual(last["stats"]["total"], 520)
        self.assertIn("job-0000-fingerprint", {job["id"] for job in last["items"]})

    def test_same_batch_different_providers_legacy_jobs_and_timezones(self):
        jobs = [
            {"id": "a", "provider_id": "p1", "batch_id": "shared", "created_at": "2026-11-18T10:00:00+00:00"},
            {"id": "b", "provider_id": "p2", "batch_id": "shared", "created_at": "2026-11-18T17:59:00+08:00"},
            {"id": "legacy", "provider_id": "p1", "created_at": "2026-11-17T10:00:00+08:00"},
            {"id": "empty-batch", "provider_id": "p1", "batch_id": "", "created_at": "2026-11-17T10:00:00+08:00"},
        ]
        for job in jobs:
            job.update(provider_name="Offline", kind="pelican", status="completed")
            self.app._save("jobs", job)
        result = self.app.history()
        self.assertEqual(result["pagination"]["total_rounds"], 4)
        self.assertEqual([job["id"] for job in result["items"]], ["a", "b", "empty-batch", "legacy"])
        self.assertEqual(result["items"], self.app.history()["items"])

    def test_invalid_pages_are_rejected(self):
        for page in (0, -1, True, 1.5, "2", None, 2 ** 40):
            with self.subTest(page=page), self.assertRaises(ValueError):
                self.app.history({"page": page})


if __name__ == "__main__":
    unittest.main()
