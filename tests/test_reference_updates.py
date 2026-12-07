"""Keep reference updates automatic, atomic and independent of paid samples and saved history."""

import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from backend import Backend, REFERENCE_CHECK_INTERVAL


class ReferenceUpdateChecks(unittest.TestCase):
    """Exercise version changes and failures using an isolated cache and SDK downloader."""

    def test_manual_update_deduplicates_and_exposes_new_models_without_editing_history(self):
        with self.subTest():
            temporary = self.enterContext(tempfile.TemporaryDirectory())
            root = Path(temporary)
            app = Backend(root / "data", root / "missing.db", start_scheduler=False)
            self.addCleanup(app.close)
            old = SimpleNamespace(built_at="old", _scorer=SimpleNamespace(models=[]))
            app.detector = old
            app.connection.execute("insert into jobs values (?,?)", ("saved", json.dumps({"id": "saved", "model": "old-model"})))
            app.connection.commit()
            saved = app.connection.execute("select data from jobs").fetchone()[0]
            entered, release = threading.Event(), threading.Event()
            scorer = SimpleNamespace(models=[("gpt-6.2-sol", "gpt-6.2-sol", "gpt", "GPT")])

            def download(*args):
                entered.set()
                self.assertTrue(release.wait(3))
                return ("new", scorer)

            with mock.patch("lmfpd._data.default_cache", return_value=root / "cache"), \
                    mock.patch("lmfpd._data._read_cache", return_value=(("old", old._scorer), "old-version", 0)), \
                    mock.patch("lmfpd._data._refresh", side_effect=download) as refresh:
                try:
                    app.refresh_reference()
                    self.assertTrue(entered.wait(3))
                    app.refresh_reference()
                finally:
                    release.set()
                app.pool.shutdown(wait=True)
                refresh.assert_called_once()
                self.assertEqual(refresh.call_args.args[2], "old-version")
            self.assertEqual(app.reference_status()["models"]["gpt-6.2-sol"], "listed")
            self.assertEqual(app.engine["reference"]["built_at"], "new")
            self.assertFalse(app.engine["reference_updating"])
            self.assertEqual(app.connection.execute("select data from jobs").fetchone()[0], saved)

    def test_failed_update_retains_loaded_detector_and_cache_and_retries_later(self):
        with self.subTest():
            temporary = self.enterContext(tempfile.TemporaryDirectory())
            root = Path(temporary)
            app = Backend(root / "data", root / "missing.db", start_scheduler=False)
            self.addCleanup(app.close)
            old = SimpleNamespace(_scorer=SimpleNamespace(models=[]))
            app.detector = old
            cache = root / "cache"
            cache.write_bytes(b"last-valid-cache")
            with mock.patch("lmfpd._data.default_cache", return_value=cache), \
                    mock.patch("lmfpd._data._read_cache", return_value=None), \
                    mock.patch("lmfpd._data._refresh", side_effect=RuntimeError("offline")), \
                    self.assertLogs("backend", level="ERROR"):
                app.refresh_reference()
                app.pool.shutdown(wait=True)
            self.assertIs(app.detector, old)
            self.assertEqual(cache.read_bytes(), b"last-valid-cache")
            self.assertTrue(app.engine["reference_error"])
            self.assertFalse(app.engine["reference_updating"])
            self.assertGreater(app.reference_next_check, time.monotonic() + 890)

    def test_scheduler_checks_on_start_and_after_interval_and_supports_offline_validation(self):
        with self.subTest():
            temporary = self.enterContext(tempfile.TemporaryDirectory())
            root = Path(temporary)
            app = Backend(root / "data", root / "missing.db", start_scheduler=False)
            self.addCleanup(app.close)

            def check(*args):
                app.reference_next_check = time.monotonic() + REFERENCE_CHECK_INTERVAL

            with mock.patch.dict("os.environ", {"LM_MONITOR_REFERENCE_AUTO_UPDATE": "1"}), \
                    mock.patch.object(app, "refresh_reference", side_effect=check) as refresh:
                for moment in (10, 3611):
                    with mock.patch("backend.time.monotonic", return_value=moment), \
                            mock.patch.object(app.stop, "wait", side_effect=[False, False, True]):
                        app._schedule_loop()
                self.assertEqual(refresh.call_count, 2)
            with mock.patch.dict("os.environ", {"LM_MONITOR_REFERENCE_AUTO_UPDATE": "0"}), \
                    mock.patch.object(app, "refresh_reference") as refresh, \
                    mock.patch.object(app.stop, "wait", side_effect=[False, True]):
                app.reference_next_check = 0
                app._schedule_loop()
                refresh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
