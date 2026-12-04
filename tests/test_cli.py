from contextlib import contextmanager, redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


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

    def test_nearest_search_respects_inclusive_observation_dates(self):
        for day in (11, 12, 18, 19):
            evidence = {**EVIDENCE, "id": f"day-{day}", "observed_at": f"2025-05-{day}T00:00:00Z"}
            self.run_json("put", "-", stdin=json.dumps(evidence))

        result = self.run_json(
            "search", "yield", "--strategy", "nearest", "--target-at", "2025-05-12T00:00:00Z",
            "--observed-after", "2025-05-12T00:00:00Z", "--observed-before", "2025-05-18T00:00:00Z",
        )
        self.assertEqual([hit["revision"]["evidence"]["id"] for hit in result["hits"]], ["day-12", "day-18"])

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

    def test_export_pins_historical_search_and_preserves_citation(self):
        evidence = {**EVIDENCE, "text": "Field plot Δ yield", "source_sha256": "1" * 64}
        original = self.run_json("put", "-", stdin=json.dumps(evidence))
        correction = {**evidence, "locator": "row 7 correction", "context": {"site": "south"}}
        self.run_json("put", "-", "--expected-revision", "1", stdin=json.dumps(correction))
        query = (
            "yield", "--known-at", original["recorded_at"], "--context", "site=north",
            "--observed-after", "2025-05-12T00:00:00Z", "--observed-before", "2025-05-12T00:00:00Z",
        )

        packet = self.run_json("export", *query)
        self.assertEqual(packet["format"], "ucde.evidence-packet.v1")
        hits = packet["payload"]["result"]["hits"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["revision"]["revision"], 1)
        record = hits[0]["revision"]["evidence"]
        self.assertEqual(record["text"], "Field plot Δ yield")
        self.assertEqual(record["locator"], "row 7")
        self.assertEqual(record["source_sha256"], "1" * 64)
        self.assertNotIn("embedding", record)

        path = self.directory / "historical evidence.json"
        receipt = self.run_json("export", *query, "--output", str(path))
        self.assertEqual(receipt["sha256"], packet["sha256"])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), packet)

    def test_verify_packet_checks_exported_and_modified_file_without_database(self):
        original = self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        path = self.directory / "packet.json"
        receipt = self.run_json("export", "yield", "--known-at", original["recorded_at"], "--output", str(path))
        verified = self.invoke("verify-packet", str(path), "--expected-sha256", receipt["sha256"], ledger=False)
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertEqual(json.loads(verified.stdout)["sha256"], receipt["sha256"])
        wrong_digest = self.invoke("verify-packet", str(path), "--expected-sha256", "0" * 64, ledger=False)
        self.assertEqual(wrong_digest.returncode, 1)
        self.assertEqual(wrong_digest.stdout, "")

        packet = json.loads(path.read_text(encoding="utf-8"))
        packet["payload"]["result"]["hits"][0]["revision"]["evidence"]["locator"] = "different row"
        path.write_text(json.dumps(packet), encoding="utf-8")
        rejected = self.invoke("verify-packet", str(path), ledger=False)
        self.assertEqual(rejected.returncode, 1)
        self.assertEqual(rejected.stdout, "")

    def test_verify_keeps_the_legacy_packet_spelling_and_disambiguates_options(self):
        original = self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        path = self.directory / "packet.json"
        receipt = self.run_json("export", "yield", "--known-at", original["recorded_at"], "--output", str(path))
        legacy = self.invoke("verify", str(path), "--expected-sha256", receipt["sha256"], ledger=False)
        self.assertEqual(legacy.returncode, 0, legacy.stderr)
        self.assertEqual(json.loads(legacy.stdout), {"status": "verified", "sha256": receipt["sha256"]})

        missing_db = self.invoke("verify", ledger=False)
        self.assertEqual(missing_db.returncode, 2)
        self.assertIn("--db", missing_db.stderr)
        audit_limit_on_packet = self.invoke("verify", str(path), "--max-problems", "2", ledger=False)
        self.assertEqual(audit_limit_on_packet.returncode, 2)
        self.assertIn("ledger", audit_limit_on_packet.stderr)
        digest_on_ledger = self.invoke("verify", "--expected-sha256", receipt["sha256"])
        self.assertEqual(digest_on_ledger.returncode, 2)
        self.assertIn("packet", digest_on_ledger.stderr)

    def test_compare_reports_a_revision_change_without_database(self):
        original = self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        correction = {**EVIDENCE, "locator": "row 7 correction", "text": "Field plot yield corrected"}
        updated = self.run_json("put", "-", "--expected-revision", "1", stdin=json.dumps(correction))
        before = self.directory / "before correction.json"
        after = self.directory / "after correction.json"
        first = self.run_json("export", "yield", "--known-at", original["recorded_at"], "--output", str(before))
        second = self.run_json("export", "yield", "--known-at", updated["recorded_at"], "--output", str(after))

        result = self.invoke(
            "compare", str(before), str(after), "--before-sha256", first["sha256"],
            "--after-sha256", second["sha256"], ledger=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual(report["counts"], {
            "before_only": 0, "after_only": 0, "shared": 1, "changed": 1, "unchanged": 0,
        })
        change = report["changed"][0]
        self.assertEqual(change["id"], EVIDENCE["id"])
        self.assertEqual(change["changes"]["citation"]["locator"], {
            "before": EVIDENCE["locator"], "after": correction["locator"],
        })

    def test_compare_rejects_wrong_expected_digests_and_tampered_input(self):
        original = self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        before = self.directory / "before.json"
        after = self.directory / "after.json"
        self.run_json("export", "yield", "--known-at", original["recorded_at"], "--output", str(before))
        after.write_bytes(before.read_bytes())

        for flag in ("--before-sha256", "--after-sha256"):
            with self.subTest(flag=flag):
                rejected = self.invoke("compare", str(before), str(after), flag, "0" * 64, ledger=False)
                self.assertEqual(rejected.returncode, 1)
                self.assertIn("digest", rejected.stderr)
                self.assertEqual(rejected.stdout, "")

        packet = json.loads(after.read_text(encoding="utf-8"))
        packet["payload"]["result"]["hits"][0]["revision"]["evidence"]["locator"] = "different row"
        after.write_text(json.dumps(packet), encoding="utf-8")
        rejected = self.invoke("compare", str(before), str(after), ledger=False)
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("digest", rejected.stderr)
        self.assertEqual(rejected.stdout, "")

    def test_export_requires_cutoff_and_leaves_existing_files_intact(self):
        missing_cutoff = self.invoke("export", "yield")
        self.assertEqual(missing_cutoff.returncode, 2)
        self.assertIn("--known-at", missing_cutoff.stderr)
        self.assertFalse(self.db.exists())
        missing_database = self.invoke("export", "yield", "--known-at", "2025-05-15T00:00:00Z")
        self.assertEqual(missing_database.returncode, 1)
        self.assertFalse(self.db.exists())

        original = self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        path = self.directory / "packet.json"
        path.write_bytes(b"existing content")
        rejected = self.invoke("export", "yield", "--known-at", original["recorded_at"], "--output", str(path))
        self.assertEqual(rejected.returncode, 1)
        self.assertEqual(path.read_bytes(), b"existing content")

    def test_failed_export_flush_removes_its_new_file(self):
        from ucde.cli import main

        original = self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        path = self.directory / "packet.json"
        real_open = Path.open

        @contextmanager
        def failing_flush(destination, mode):
            with real_open(destination, mode) as stream:
                yield stream
                raise OSError("simulated flush failure")

        with patch.object(Path, "open", failing_flush), redirect_stderr(StringIO()) as stderr:
            code = main(["--db", str(self.db), "export", "yield", "--known-at", original["recorded_at"],
                         "--output", str(path)])

        self.assertEqual(code, 1)
        self.assertIn("simulated flush failure", stderr.getvalue())
        self.assertFalse(path.exists())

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
