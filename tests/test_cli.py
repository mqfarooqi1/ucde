from contextlib import closing, contextmanager, redirect_stderr
from hashlib import sha256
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

    def test_chain_upgrade_copies_committed_wal_history_and_reads_head(self):
        self.run_json("init")
        output = self.directory / "chained copy.db"
        with closing(sqlite3.connect(self.db)) as open_source:
            self.assertEqual(open_source.execute("PRAGMA journal_mode = WAL").fetchone()[0], "wal")
            open_source.execute("BEGIN")
            self.assertEqual(open_source.execute("SELECT count(*) FROM evidence_revision").fetchone()[0], 0)
            self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
            source_before = self.db.read_bytes()
            wal = self.db.with_name(self.db.name + "-wal")
            wal_before = wal.read_bytes()

            head = self.run_json("enable-chain", "--output", str(output))

            self.assertEqual(self.db.read_bytes(), source_before)
            self.assertEqual(wal.read_bytes(), wal_before)
        self.assertEqual(head["format"], "ucde.ledger-chain.v3")
        self.assertEqual(head["sequence"], 1)
        self.assertRegex(head["sha256"], r"^[0-9a-f]{64}$")
        copy_before = output.read_bytes()
        copy_head = self.invoke("--db", str(output), "chain-head", ledger=False)
        self.assertEqual(copy_head.returncode, 0, copy_head.stderr)
        self.assertEqual(json.loads(copy_head.stdout), head)
        retained = self.invoke("--db", str(output), "history", EVIDENCE["id"], ledger=False)
        self.assertEqual(retained.returncode, 0, retained.stderr)
        self.assertEqual(json.loads(retained.stdout)[0]["evidence"]["locator"], "row 7")
        self.assertEqual(output.read_bytes(), copy_before)

    def test_chain_upgrade_preserves_an_existing_destination_or_companion(self):
        self.run_json("init")
        output = self.directory / "reserved.db"
        companion = output.with_name(output.name + "-wal")
        for reserved in (output, companion):
            with self.subTest(reserved=reserved.name):
                reserved.write_bytes(b"existing contents")
                result = self.invoke("enable-chain", "--output", str(output))
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertEqual(reserved.read_bytes(), b"existing contents")
                reserved.unlink()
        self.assertFalse(output.exists())

    def test_chain_upgrade_cleans_up_a_copy_rejected_by_the_audit(self):
        self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        with closing(sqlite3.connect(self.db)) as source:
            source.execute("DELETE FROM evidence_fts")
            source.commit()
        data = self.db.read_bytes()
        output = self.directory / "rejected copy.db"

        result = self.invoke("enable-chain", "--output", str(output))

        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.db.read_bytes(), data)
        self.assertEqual(list(self.directory.glob(output.name + "*")), [])

    def test_chain_verify_accepts_ancestor_and_rejects_wrong_head_or_old_backup(self):
        self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        upgraded = self.directory / "upgraded.db"
        baseline = self.run_json("enable-chain", "--output", str(upgraded))
        older = self.directory / "older.db"
        self.invoke("--db", str(upgraded), "enable-chain", "--output", str(older), ledger=False).check_returncode()
        amended = {**EVIDENCE, "locator": "row 8"}
        self.invoke("--db", str(upgraded), "put", "-", "--expected-revision", "1",
                    stdin=json.dumps(amended), ledger=False).check_returncode()
        head_result = self.invoke("--db", str(upgraded), "chain-head", ledger=False)
        self.assertEqual(head_result.returncode, 0, head_result.stderr)
        newest = json.loads(head_result.stdout)
        self.assertEqual(newest["sequence"], baseline["sequence"] + 1)
        file = self.directory / "trusted head.json"

        for database, expected, ok in (
            (upgraded, baseline, True),
            (older, newest, False),
            (upgraded, {**newest, "sha256": "0" * 64}, False),
            (upgraded, {**newest, "ledger_id": "0" * 32}, False),
        ):
            with self.subTest(database=database.name, expected=expected):
                file.write_text(json.dumps(expected), encoding="utf-8")
                report = self.invoke("--db", str(database), "verify", "--head-file", str(file), ledger=False)
                self.assertEqual(report.returncode, 0 if ok else 1, report.stderr)
                self.assertIs(json.loads(report.stdout)["ok"], ok)

    def test_chain_commands_reject_missing_source_and_ambiguous_or_invalid_heads(self):
        output = self.directory / "missing-source-copy.db"
        self.assertEqual(self.invoke("enable-chain", "--output", str(output)).returncode, 1)
        self.assertFalse(self.db.exists())
        self.assertFalse(output.exists())
        self.run_json("init")
        invalid = self.directory / "trusted.json"
        invalid.write_text('{"sequence":1}', encoding="utf-8")
        result = self.invoke("verify", "--head-file", str(invalid))
        self.assertEqual(result.returncode, 1)
        self.assertIn("head file", result.stderr)
        packet = self.invoke("verify", str(invalid), "--head-file", str(invalid), ledger=False)
        self.assertEqual(packet.returncode, 2)
        self.assertIn("--head-file", packet.stderr)

    def test_checkpoint_captures_and_rechecks_the_original_cutoff_read_only(self):
        original = self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        before = self.db.read_bytes()
        receipt = self.run_json("checkpoint", "--known-at", original["recorded_at"])
        self.assertEqual(receipt["format"], "ucde.ledger-checkpoint.v1")
        self.assertEqual(receipt["known_at"], original["recorded_at"])
        self.assertEqual(receipt["observations"], 1)
        self.assertEqual(receipt["revisions"], 1)
        self.assertRegex(receipt["sha256"], r"^[0-9a-f]{64}$")
        self.assertIsNone(receipt["matched"])
        self.assertEqual(self.db.read_bytes(), before)

        correction = {**EVIDENCE, "locator": "row 7 correction"}
        self.run_json("put", "-", "--expected-revision", "1", stdin=json.dumps(correction))
        before_recheck = self.db.read_bytes()
        current = self.run_json("checkpoint")
        self.assertEqual(current["revisions"], 2)
        self.assertIsNone(current["matched"])
        self.assertEqual(self.run_json(
            "checkpoint", "--known-at", receipt["known_at"], "--expected-sha256", receipt["sha256"],
        ), {**receipt, "matched": True})
        self.assertEqual(self.db.read_bytes(), before_recheck)

    def test_checkpoint_reports_a_digest_mismatch_and_exits_with_failure(self):
        original = self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        receipt = self.run_json("checkpoint", "--known-at", original["recorded_at"])
        partial_digest = "0" if receipt["sha256"][-1] != "0" else "1"
        other_digest = receipt["sha256"][:-1] + partial_digest

        result = self.invoke("checkpoint", "--known-at", receipt["known_at"], "--expected-sha256", other_digest)

        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout), {**receipt, "matched": False})

    def test_checkpoint_requires_an_existing_ledger_and_a_cutoff_for_verification(self):
        result = self.invoke("checkpoint")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.db.exists())
        self.assertEqual(result.stdout, "")

        self.run_json("init")
        result = self.invoke("checkpoint", "--expected-sha256", "0" * 64)
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stderr, r"known[-_]at")
        self.assertEqual(result.stdout, "")

    def test_archive_exports_the_selected_cutoff_and_verifies_without_the_database(self):
        original = self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        correction = {**EVIDENCE, "locator": "row 7 correction"}
        self.run_json("put", "-", "--expected-revision", "1", stdin=json.dumps(correction))
        path = self.directory / "history.jsonl"
        original_bytes = self.db.read_bytes()

        receipt = self.run_json("archive", "--output", str(path), "--known-at", original["recorded_at"])

        self.assertEqual(receipt, self.run_json("checkpoint", "--known-at", original["recorded_at"]))
        self.assertEqual((receipt["observations"], receipt["revisions"]), (1, 1))
        self.assertEqual(sha256(path.read_bytes()).hexdigest(), receipt["sha256"])
        self.assertEqual(self.db.read_bytes(), original_bytes)
        self.db.rename(self.directory / "ledger elsewhere.db")

        verified = self.invoke("verify-archive", str(path), "--expected-sha256", receipt["sha256"], ledger=False)

        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertEqual(json.loads(verified.stdout), {**receipt, "matched": True})

    def test_archive_preserves_an_existing_destination_and_reports_digest_mismatch(self):
        self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        path = self.directory / "history.jsonl"
        receipt = self.run_json("archive", "--output", str(path))
        preserved = path.read_bytes()

        duplicate = self.invoke("archive", "--output", str(path))

        self.assertEqual(duplicate.returncode, 1)
        self.assertEqual(duplicate.stdout, "")
        self.assertEqual(path.read_bytes(), preserved)
        different = ("0" if receipt["sha256"][0] != "0" else "1") + receipt["sha256"][1:]
        mismatch = self.invoke("verify-archive", str(path), "--expected-sha256", different, ledger=False)
        self.assertEqual(mismatch.returncode, 1)
        self.assertEqual(mismatch.stderr, "")
        self.assertEqual(json.loads(mismatch.stdout), {**receipt, "matched": False})

    def test_archive_requires_an_existing_ledger_and_rejects_invalid_archive_data(self):
        path = self.directory / "history.jsonl"
        missing_ledger = self.invoke("archive", "--output", str(path))
        self.assertEqual(missing_ledger.returncode, 1)
        self.assertFalse(self.db.exists())
        self.assertFalse(path.exists())
        path.write_bytes(b"not a checkpoint archive\n")

        absent_digest = self.invoke("verify-archive", str(path), ledger=False)
        self.assertEqual(absent_digest.returncode, 2)
        self.assertIn("--expected-sha256", absent_digest.stderr)
        invalid = self.invoke("verify-archive", str(path), "--expected-sha256", "0" * 64, ledger=False)
        self.assertEqual(invalid.returncode, 1)
        self.assertEqual(invalid.stdout, "")
        self.assertIn("ucde:", invalid.stderr)

    def crate_arguments(self, source, destination):
        return (
            "crate", str(source), "--output", str(destination), "--name", "Historical trial",
            "--description", "Retained measurements from a field trial.", "--date-published", "2025-06-01",
            "--license", "https://creativecommons.org/licenses/by/4.0/",
        )

    def test_crate_preserves_verified_history_without_the_database(self):
        self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        source = self.directory / "original history.jsonl"
        receipt = self.run_json("archive", "--output", str(source))
        self.db.rename(self.directory / "ledger elsewhere.db")
        destination = self.directory / "trial crate"

        result = self.invoke(
            *self.crate_arguments(source, destination), "--expected-sha256", receipt["sha256"], ledger=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout), {**receipt, "matched": True})
        original_bytes = source.read_bytes()
        packaged_history, = destination.glob("*.jsonl")
        self.assertEqual(packaged_history.read_bytes(), original_bytes)
        descriptor = json.loads((destination / "ro-crate-metadata.json").read_text(encoding="utf-8"))
        root = next(entity for entity in descriptor["@graph"] if entity["@id"] == "./")
        self.assertEqual(root["name"], "Historical trial")
        self.assertEqual(root["datePublished"], "2025-06-01")
        self.assertIn({"@id": packaged_history.name}, root["hasPart"])

    def test_crate_rejects_an_existing_destination_without_overwriting_it(self):
        self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        source = self.directory / "original history.jsonl"
        receipt = self.run_json("archive", "--output", str(source))
        destination = self.directory / "existing crate"
        destination.mkdir()
        existing = destination / "ro-crate-metadata.json"
        existing.write_bytes(b"original descriptor")

        result = self.invoke(
            *self.crate_arguments(source, destination), "--expected-sha256", receipt["sha256"], ledger=False,
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(list(destination.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b"original descriptor")

    def test_crate_rejects_a_mismatch_and_requires_an_expected_digest(self):
        self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        source = self.directory / "original history.jsonl"
        receipt = self.run_json("archive", "--output", str(source))
        destination = self.directory / "unverified crate"
        other = ("0" if receipt["sha256"][0] != "0" else "1") + receipt["sha256"][1:]
        args = self.crate_arguments(source, destination)

        missing = self.invoke(*args, ledger=False)
        self.assertEqual(missing.returncode, 2)
        self.assertIn("--expected-sha256", missing.stderr)
        rejected = self.invoke(*args, "--expected-sha256", other, ledger=False)
        self.assertEqual(rejected.returncode, 1)
        self.assertEqual(rejected.stdout, "")
        self.assertIn("digest", rejected.stderr.lower())
        self.assertFalse(destination.exists())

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

    def test_mcp_command_requires_an_existing_ledger_and_leaves_stdout_to_the_protocol(self):
        result = self.invoke("mcp", stdin="")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("evidence store", result.stderr)
        self.assertNotIn(self.db.name, result.stderr)
        self.assertFalse(self.db.exists())

        unselected = self.invoke("mcp", stdin="", ledger=False)
        self.assertEqual((unselected.returncode, unselected.stdout), (2, ""))
        self.assertIn("--db PATH", unselected.stderr)

    def test_mcp_command_forwards_the_selected_ledger_path_unchanged(self):
        from ucde import cli

        for path in ("-leading dash.db", str(self.db)):
            with self.subTest(path=path), patch.object(cli, "serve_mcp", return_value=0) as serve:
                self.assertEqual(cli.main([f"--db={path}", "mcp"]), 0)
                serve.assert_called_once_with([f"--db={path}"])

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

    def test_replay_matches_the_original_cutoff_after_a_correction(self):
        original = self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        path = self.directory / "historical evidence.json"
        receipt = self.run_json("export", "yield", "--known-at", original["recorded_at"],
                                "--context", "site=north", "--output", str(path))
        correction = {**EVIDENCE, "context": {"site": "south"}, "locator": "row 7 correction"}
        self.run_json("put", "-", "--expected-revision", "1", stdin=json.dumps(correction))
        original_file = self.db.read_bytes()

        report = self.run_json("replay", str(path), "--expected-sha256", receipt["sha256"])
        self.assertTrue(report["matched"])
        self.assertEqual(report["comparison"]["counts"]["unchanged"], 1)
        self.assertEqual(self.db.read_bytes(), original_file)

    def test_replay_reports_a_valid_mismatch_and_exits_with_failure(self):
        original = self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        path = self.directory / "packet.json"
        self.run_json("export", "yield", "--known-at", original["recorded_at"], "--output", str(path))
        self.db = self.directory / "empty.db"
        self.run_json("init")

        result = self.invoke("replay", str(path))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertFalse(report["matched"])
        self.assertEqual(report["comparison"]["counts"]["before_only"], 1)

    def test_replay_rejects_an_invalid_digest_and_requires_an_existing_ledger(self):
        original = self.run_json("put", "-", stdin=json.dumps(EVIDENCE))
        path = self.directory / "packet.json"
        self.run_json("export", "yield", "--known-at", original["recorded_at"], "--output", str(path))
        invalid = self.invoke("replay", str(path), "--expected-sha256", "0" * 64)
        self.assertEqual((invalid.returncode, invalid.stdout), (1, ""))
        self.assertIn("digest", invalid.stderr)

        missing_option = self.invoke("replay", str(path), ledger=False)
        self.assertEqual(missing_option.returncode, 2)
        self.assertIn("--db", missing_option.stderr)
        self.db = self.directory / "missing.db"
        missing_ledger = self.invoke("replay", str(path))
        self.assertEqual((missing_ledger.returncode, missing_ledger.stdout), (1, ""))
        self.assertFalse(self.db.exists())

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
