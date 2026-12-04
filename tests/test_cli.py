import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = {
    "id": "trial-1",
    "text": "Field plot yield recorded under restricted irrigation",
    "subject": "line-7",
    "variable": "grain yield",
    "method": "plot harvest",
    "scale": "kg plot-1",
    "observed_at": "2025-05-12T00:00:00Z",
    "source": "trial ledger",
    "locator": "row 7",
    "context": {"site": "north"},
    "embedding": [1.0, 0.0],
    "embedding_space": "example:1",
}


class CliTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.db = self.directory / "trial archive.db"

    def invoke(self, *args, stdin=None, ledger=True):
        command = [sys.executable, "-m", "ucde"]
        if ledger:
            command += ["--db", str(self.db)]
        return subprocess.run(
            command + list(args),
            cwd=ROOT,
            env={**os.environ, "PYTHONPATH": str(ROOT / "python"), "PYTHONUTF8": "1"},
            input=stdin,
            capture_output=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )

    def run_json(self, *args, stdin=None):
        result = self.invoke(*args, stdin=stdin)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def test_file_and_stdin_writes_respect_historical_search_selectors(self):
        self.run_json("init")
        path = self.directory / "original.json"
        path.write_text(json.dumps(EVIDENCE), encoding="utf-8")
        original = self.run_json("put", str(path))
        self.assertEqual(original["revision"], 1)
        correction = {**EVIDENCE, "context": {"site": "south"}, "locator": "row 7 correction"}
        updated = self.run_json("put", "-", "--expected-revision", "1", stdin=json.dumps(correction))
        self.assertEqual(updated["revision"], 2)

        query = (
            "search", "yield", "--context", "site=north", "--subject", "line-7",
            "--variable", "grain yield", "--method", "plot harvest", "--scale", "kg plot-1",
            "--observed-before", "2025-06-01T00:00:00Z", "--target-at", "2025-05-10T00:00:00Z",
            "--strategy", "adaptive",
        )
        self.assertEqual(self.run_json(*query)["hits"], [])
        historical = self.run_json(*query, "--known-at", original["recorded_at"])
        self.assertEqual(historical["hits"][0]["revision"]["evidence"]["locator"], "row 7")
        self.assertEqual([row["revision"] for row in self.run_json("history", "trial-1")], [1, 2])

    def test_retraction_restoration_and_confirmation(self):
        self.run_json("init")
        self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        provenance = ("--source", "operator ledger", "--locator", "entry 42")
        retracted = self.run_json("retract", "trial-1", "--expected-revision", "1", *provenance)
        self.assertTrue(retracted["retracted"])
        self.assertEqual(self.run_json("search", "yield")["hits"], [])
        restored = self.run_json("restore", "trial-1", "1", "--expected-revision", "2", *provenance)
        self.assertFalse(restored["retracted"])
        self.assertEqual(restored["restored_from"], 1)
        self.assertEqual(len(self.run_json("search", "yield")["hits"]), 1)

        purge = ("purge", "trial-1", "--expected-revision", "3")
        denied = self.invoke(*purge)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("--yes", denied.stderr)
        self.assertEqual(len(self.run_json("history", "trial-1")), 3)
        self.assertEqual(self.run_json(*purge, "--yes"), {"purged": True})
        self.assertEqual(self.run_json("history", "trial-1"), [])

    def test_bad_json_and_stale_revision_leave_evidence_unchanged(self):
        self.run_json("init")
        self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        rejected = self.invoke("put", "-", stdin=json.dumps({**EVIDENCE, "text": "overwrite"}))
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("conflict", rejected.stderr.lower())
        malformed = self.invoke("put", "-", stdin='{"id": "trial-1", "id": "other"}')
        self.assertEqual(malformed.returncode, 1)
        self.assertIn("duplicate", malformed.stderr.lower())
        history = self.run_json("history", "trial-1")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["evidence"]["text"], EVIDENCE["text"])

    def test_read_command_requires_an_existing_database(self):
        result = self.invoke("search", "yield")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.db.exists())

    def test_put_creates_a_database_only_for_a_valid_first_revision(self):
        cases = (
            ("invalid", {**EVIDENCE, "text": None}, "0", "text must"),
            ("negative", EVIDENCE, "-1", "expected_revision"),
            ("missing", EVIDENCE, "1", "conflict"),
        )
        for name, evidence, expected, error in cases:
            with self.subTest(case=name):
                self.db = self.directory / f"{name}.db"
                result = self.invoke("put", "-", "--expected-revision", expected, stdin=json.dumps(evidence))
                self.assertEqual(result.returncode, 1)
                self.assertIn(error, result.stderr)
                self.assertFalse(self.db.exists())

        self.db = self.directory / "valid.db"
        result = self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        self.assertEqual(result["revision"], 1)
        self.assertEqual(self.run_json("history", EVIDENCE["id"]), [result])

    def test_revision_mutations_require_an_existing_database(self):
        provenance = ("--source", "operator ledger", "--locator", "entry 42")
        expected = ("--expected-revision", "1")
        for command, args in (
            ("retract", ("trial-1", *expected, *provenance)),
            ("restore", ("trial-1", "1", *expected, *provenance)),
            ("purge", ("trial-1", "--expected-revision", "0", "--yes")),
        ):
            with self.subTest(command=command):
                self.db = self.directory / f"{command}.db"
                result = self.invoke(command, *args)
                self.assertFalse(self.db.exists())
                self.assertEqual(result.returncode, 1)
                self.assertIn("evidence store", result.stderr)

    def test_explicit_dense_query_loads_vector_from_json(self):
        self.run_json("init")
        self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        vector = self.directory / "vector.json"
        vector.write_text("[1.0, 0.0]", encoding="utf-8")
        result = self.run_json(
            "search", "unmatched", "--strategy", "dense", "--embedding", str(vector),
            "--embedding-space", "example:1",
        )
        self.assertEqual(result["hits"][0]["revision"]["evidence"]["id"], "trial-1")

    def test_generation_rejects_remote_and_requires_explicit_prompt(self):
        missing = self.invoke("generate", "--model", "local", ledger=False)
        self.assertEqual(missing.returncode, 2)
        rejected = self.invoke(
            "generate", "--model", "local", "--prompt", "sample", "--url", "http://192.0.2.1:11434",
            ledger=False,
        )
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("loopback", rejected.stderr)
        self.assertFalse(self.db.exists())

    def test_version_and_verify_report_through_exit_codes(self):
        version = self.invoke("--version", ledger=False)
        self.assertEqual(version.returncode, 0)
        self.assertRegex(version.stdout, r"^ucde \d+\.\d+\.\d+")
        self.run_json("init")
        self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        clean = {"ok": True, "observations": 1, "revisions": 1, "problem_count": 0, "problems": []}
        self.assertEqual(self.run_json("verify"), clean)

        connection = sqlite3.connect(self.db)
        try:
            connection.execute("DELETE FROM evidence_fts")
            connection.commit()
        finally:
            connection.close()
        damaged = self.invoke("verify")
        self.assertEqual(damaged.returncode, 1)
        self.assertEqual(json.loads(damaged.stdout)["problems"],
                         ["'trial-1' revision 1 search index entry disagrees with its payload"])
        unbounded = self.invoke("verify", "--max-problems", "0")
        self.assertEqual(unbounded.returncode, 1)
        self.assertIn("max_problems", unbounded.stderr)

        connection = sqlite3.connect(self.db)
        try:
            connection.execute("CREATE TRIGGER copy AFTER INSERT ON evidence_revision BEGIN SELECT 1; END")
            connection.commit()
        finally:
            connection.close()
        refused = self.invoke("verify")
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertEqual(refused.stderr.strip(),
                         "ucde: evidence store defines a trigger or view, which UCDE never creates")


if __name__ == "__main__":
    unittest.main()
