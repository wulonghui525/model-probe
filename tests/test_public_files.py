"""Verify release checks inspect staged bytes and reject private artifacts."""

import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location("public_files", Path(__file__).resolve().parents[1] / "scripts/check_public_files.py")
public_files = importlib.util.module_from_spec(spec)
spec.loader.exec_module(public_files)


class PublicFileChecks(unittest.TestCase):
    """Prevent ignored-file accidents and working-tree edits from concealing staged secrets."""

    def test_private_paths_and_secret_values_are_reported_without_printing_the_value(self):
        for name in ("artifacts/private.png", ".env", "auth.json", "credentials-local.json", "monitor.db",
                     "monitor.db-wal", "monitor.db-shm", "monitor.sqlite3-wal", "dist/App.app", "dist-preview/App.app"):
            self.assertTrue(public_files.check_file(name, b"example"))
        token = "sk-" + "A0b1C2d3E4f5G6h7I8j9K0l1"
        errors = public_files.check_file("core/example.py", token.encode())
        self.assertTrue(errors)
        self.assertNotIn(token, "\n".join(errors))
        self.assertEqual(public_files.check_file(".env.example", b"KEY=replace-me"), [])

    def test_index_content_is_checked_even_if_the_working_copy_was_cleaned(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            token = "sk-" + "A0b1C2d3E4f5G6h7I8j9K0l1"
            (root / "sample.py").write_text(token)
            subprocess.run(["git", "-C", str(root), "add", "sample.py"], check=True)
            (root / "sample.py").write_text("clean working copy")
            with mock.patch.object(public_files, "ROOT", root):
                staged = list(public_files.candidate_files(True))
                current = list(public_files.candidate_files(False))
            self.assertTrue(public_files.check_file(*staged[0]))
            self.assertEqual(public_files.check_file(*current[0]), [])


if __name__ == "__main__":
    unittest.main()
