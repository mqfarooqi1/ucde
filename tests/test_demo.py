"""ucde demo tells the receipt story without data, network or leftover files."""

import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from ucde import MemoryStore, demo


ROOT = Path(__file__).resolve().parents[1]
DIGEST = re.compile(r"sha256 ([0-9a-f]{64})")


class DemoTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.scratch = self.directory / "scratch"
        self.scratch.mkdir()

    def ucde(self, *args, **env):
        variables = {**os.environ, "PYTHONPATH": str(ROOT / "python"), "PYTHONUTF8": "1",
                     "TMPDIR": str(self.scratch), "TEMP": str(self.scratch), "TMP": str(self.scratch), **env}
        return subprocess.run([sys.executable, "-m", "ucde", *args], cwd=ROOT, env=variables,
                              capture_output=True, encoding="utf-8", timeout=60, check=False)

    def test_demo_tells_the_receipt_story_and_leaves_nothing_behind(self):
        result = self.ucde("demo")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        output = result.stdout
        for line in ("August receipt: MATCHED.", "the August receipt: NOT MATCHED.",
                     "environment dryland-a -> dryland-b", "locator csv-row:18 -> correction:7",
                     "revision 1 -> 2", "Keep the ledger with: ucde --db ucde-demo.db demo"):
            self.assertIn(line, output)
        august, now = DIGEST.findall(output)
        self.assertNotEqual(august, now)
        self.assertLessEqual(len(output.splitlines()), 25)
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_demo_output_is_identical_on_every_run(self):
        first = self.ucde("demo")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout, self.ucde("demo").stdout)

    def test_demo_output_is_plain_ascii(self):
        result = self.ucde("demo", PYTHONIOENCODING="ascii")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.isascii())

    def test_demo_db_keeps_a_ledger_that_verifies(self):
        folder = self.directory / "demo folder"
        folder.mkdir()
        ledger = folder / "kept ledger.db"
        result = self.ucde("--db", str(ledger), "demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ucde --db PATH mcp", result.stdout)
        verify = self.ucde("--db", str(ledger), "verify")
        self.assertEqual(verify.returncode, 0, verify.stderr)
        self.assertTrue(json.loads(verify.stdout)["ok"])
        # Read-only, as the MCP server opens it.
        history = MemoryStore(ledger, read_only=True).history("field-24-row-18")
        self.assertEqual([revision.revision for revision in history], [1, 2])
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_a_comparison_that_departs_from_the_story_fails_in_one_line(self):
        real = demo.compare_packets

        def without_context(*args, **kwargs):
            report = real(*args, **kwargs)
            del report["changed"][0]["changes"]["evidence"]["context"]
            return report

        with patch.object(demo, "compare_packets", without_context):
            with self.assertRaisesRegex(RuntimeError, "departed from its story"):
                demo.run_demo(io.StringIO(), self.directory / "story.db", kept=True)

    def test_demo_refuses_an_existing_file_and_leaves_it_untouched(self):
        existing = self.directory / "precious.db"
        existing.write_bytes(b"precious")
        result = self.ucde("--db", str(existing), "demo")
        self.assertEqual(result.returncode, 1)
        self.assertIn("exists", result.stderr)
        self.assertEqual(existing.read_bytes(), b"precious")
        fresh = self.directory / "fresh.db"
        Path(f"{fresh}-wal").write_bytes(b"stale")
        self.assertEqual(self.ucde("--db", str(fresh), "demo").returncode, 1)
        self.assertFalse(fresh.exists())


if __name__ == "__main__":
    unittest.main()
