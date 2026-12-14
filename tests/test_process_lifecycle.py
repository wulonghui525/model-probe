"""Exercise hard deadlines and forced cancellation against a stalled local upstream."""

from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import backend
from provider_inventory import Provider


class ProcessLifecycleChecks(unittest.TestCase):
    """Verify actual child reaping and partial evidence, including the Windows termination branch."""

    def test_pelican_can_complete_after_the_fingerprint_deadline(self):
        class SlowUpstream(BaseHTTPRequestHandler):
            """Finish a valid local stream after the numeric budget, within the HTML budget."""

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                html = "<!doctype html><html><body><svg></svg></body></html>"
                try:
                    delta = {"type": "response.output_text.delta", "delta": html}
                    self.wfile.write(("data: " + json.dumps(delta) + "\n\n").encode())
                    self.wfile.flush()
                    time.sleep(2)
                    complete = {"type": "response.completed", "response": {"status": "completed"}}
                    self.wfile.write(("data: " + json.dumps(complete) + "\n\n").encode())
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass  # The fingerprint request intentionally exceeds its shorter deadline.

            def log_message(self, *args):
                """Keep fixture output local and quiet."""

        server = ThreadingHTTPServer(("127.0.0.1", 0), SlowUpstream)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for kind in ("fingerprint", "pelican"):
                with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
                    app = backend.Backend(Path(temporary) / "data", Path(temporary) / "missing.db", start_scheduler=False)
                    stack.callback(app.close)
                    app.jobs["offline"] = {"kind": kind, "status": "completed"}
                    provider = Provider("offline", "Local", False, f"http://127.0.0.1:{server.server_port}/v1",
                                        "mock-model", "responses", api_key="offline-timeout-key")
                    stack.enter_context(mock.patch.object(backend, "REQUEST_TIMEOUT", 1.5))
                    stack.enter_context(mock.patch.object(backend, "PELICAN_REQUEST_TIMEOUT", 5.0))
                    result = app._collect_process(provider, "original prompt", app.root / "sample", threading.Event(), "offline")
                    self.assertEqual(result["status"], "completed" if kind == "pelican" else "failed")
                    self.assertEqual(result["parameters"]["total_timeout_seconds"], 5.0 if kind == "pelican" else 1.5)
                    self.assertEqual(result["parameters"]["idle_timeout_seconds"], 90)
                    self.assertEqual(result["request_count"], 1)
                    self.assertFalse(app.processes, "finished and timed-out children must be reaped")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_stalled_worker_timeout_and_cancel_preserve_chinese_text(self):
        released = threading.Event()

        class StalledUpstream(BaseHTTPRequestHandler):
            """Send one UTF-8 delta and hold the socket beyond the parent's limit."""

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                event = {"type": "response.output_text.delta", "delta": "鹈鹕 · 部分回复"}
                self.wfile.write(("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode())
                self.wfile.flush()
                released.wait(10)

            def log_message(self, *args):
                """Keep local fixture traffic out of test output."""

        server = ThreadingHTTPServer(("127.0.0.1", 0), StalledUpstream)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        provider = Provider("offline", "本地测试", False, f"http://127.0.0.1:{server.server_port}/v1",
                            "mock-model", "responses", api_key="offline-process-key")
        real_popen = subprocess.Popen
        try:
            for force_windows, cancel in ((False, False), (True, False), (True, True)):
                with self.subTest(force_windows=force_windows, cancel=cancel), tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
                    app = backend.Backend(Path(temporary) / "data", Path(temporary) / "missing.db", start_scheduler=False)
                    stack.callback(app.close)
                    cancelled = threading.Event()
                    folder = app.root / "采样结果"
                    children = []

                    def spawn(command, **kwargs):
                        """Run a real native child while emulating Windows' forced termination path."""
                        if sys.platform != "win32":
                            kwargs.pop("creationflags", None)
                        process = real_popen(command, **kwargs)
                        children.append(process)
                        return process

                    stack.enter_context(mock.patch.object(backend, "WINDOWS", force_windows or sys.platform == "win32"))
                    stack.enter_context(mock.patch.object(backend.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True))
                    stack.enter_context(mock.patch.object(backend.subprocess, "Popen", side_effect=spawn))
                    stack.enter_context(mock.patch.object(backend, "REQUEST_TIMEOUT", 1.5))
                    result = {}
                    worker = threading.Thread(target=lambda: result.update(app._collect_process(provider, "测试", folder, cancelled, "offline")))
                    worker.start()
                    if cancel:
                        end = time.monotonic() + 3
                        reply = folder / "reply.raw.txt"
                        while time.monotonic() < end and (not reply.exists() or not reply.stat().st_size):
                            time.sleep(.01)
                        cancelled.set()
                    worker.join(6)
                    self.assertFalse(worker.is_alive(), "the parent must bound a blocked read")
                    self.assertEqual(result["error_code"], "cancelled" if cancel else "total_timeout")
                    self.assertEqual(result["request_count"], 1)
                    self.assertTrue(result["partial_reply"])
                    self.assertEqual((folder / "reply.raw.txt").read_text(encoding="utf-8"), "鹈鹕 · 部分回复")
                    self.assertEqual(json.loads((folder / "attempt.json").read_text(encoding="utf-8"))["status"], result["status"])
                    self.assertNotIn("offline-process-key", json.dumps(result))
                    self.assertTrue(children and all(child.poll() is not None for child in children))
        finally:
            released.set()
            server.shutdown()
            server.server_close()
            thread.join(2)


if __name__ == "__main__":
    unittest.main()
