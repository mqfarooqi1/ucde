from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from ucde import Evidence, EvidenceRetraction, EvidenceWrite, LedgerCheckpoint, MemoryStore, ValidationError, VerificationReport


def instant(day: int) -> datetime:
    return datetime(2025, 1, day, tzinfo=timezone.utc)


class IntegrityTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "evidence.db"
        self.now = instant(10)
        self.store = MemoryStore(self.path, clock=lambda: self.now)
        self.record = Evidence(
            id="wheat-01", subject="W01", variable="plant height", method="ruler-v1", scale="cm",
            text="Winter wheat plant height was recorded at the dry field trial.",
            observed_at=instant(2), source="fieldbook-1.csv", locator="row:18",
            context={"field": "dry"}, confidence=0.9,
        )

    def tamper(self, *statements: str) -> None:
        """Change the file the way another program could, outside the UCDE write path."""
        with closing(sqlite3.connect(self.path)) as connection:
            for statement in statements:
                connection.execute(statement)
            connection.commit()

    def three_revisions(self) -> None:
        self.store.put(self.record)
        for revision, day in ((1, 11), (2, 12)):
            self.now = instant(day)
            self.store.put(replace(self.record, locator=f"row:{18 + revision}"), expected_revision=revision)

    def test_a_consistent_ledger_verifies_without_changing_the_file(self) -> None:
        self.assertEqual(self.store.verify(), VerificationReport(True, 0, 0, 0, ()))
        self.store.put(self.record)
        self.now = instant(11)
        self.store.put(replace(self.record, locator="row:19"), expected_revision=1)
        self.store.retract(self.record.id, expected_revision=2, source="ledger.txt", locator="line:9")
        self.store.restore(self.record.id, 1, expected_revision=3, source="ledger.txt", locator="line:11")
        self.store.put(replace(self.record, id="dense", embedding=[1.0, 0.0], embedding_space="fixed"))
        self.store.put(replace(self.record, id="purged"))
        self.store.purge("purged", expected_revision=1)
        before = self.path.read_bytes()
        self.assertEqual(MemoryStore(self.path, read_only=True).verify(), VerificationReport(True, 2, 5, 0, ()))
        self.assertEqual(self.path.read_bytes(), before)

    def test_an_upgraded_v1_file_verifies(self) -> None:
        self.store.put(self.record)
        self.tamper("DROP TABLE ledger_state", "PRAGMA user_version = 1")
        self.assertTrue(MemoryStore(self.path, clock=lambda: self.now).verify().ok)

    def test_atomic_corrections_additions_and_retractions_pass_ledger_audit(self) -> None:
        retired_id = "wheat-02"
        added_id = "wheat-03"
        original, retired = self.store.apply_batch([
            EvidenceWrite(self.record),
            EvidenceWrite(replace(self.record, id=retired_id)),
        ])
        self.now = instant(11)
        corrected, tombstone, added = self.store.apply_batch([
            EvidenceWrite(replace(self.record, locator="row:19"), expected_revision=original.revision),
            EvidenceRetraction(retired_id, retired.revision, "fieldbook-2.csv", "retired:02", "a" * 64),
            EvidenceWrite(replace(self.record, id=added_id)),
        ])

        self.assertEqual({row.recorded_at for row in (corrected, tombstone, added)}, {corrected.recorded_at})
        snapshot = MemoryStore(self.path, read_only=True)
        self.assertEqual(snapshot.get(self.record.id, known_at=original.recorded_at), original)
        self.assertIsNone(snapshot.get(retired_id, known_at=corrected.recorded_at))
        self.assertEqual(snapshot.get(added_id, known_at=corrected.recorded_at), added)
        before = self.path.read_bytes()
        self.assertEqual(snapshot.verify(), VerificationReport(True, 3, 5, 0, ()))
        self.assertEqual(self.path.read_bytes(), before)

    def test_a_deleted_revision_is_reported_even_when_sqlite_finds_the_file_sound(self) -> None:
        self.three_revisions()
        self.tamper(
            "DELETE FROM evidence_fts WHERE rowid = (SELECT row_id FROM evidence_revision WHERE revision = 2)",
            "DELETE FROM evidence_revision WHERE revision = 2",
        )
        report = self.store.verify()
        self.assertFalse(report.ok)
        self.assertEqual(report.problems, ("'wheat-01' revision 3 does not directly follow revision 1",))

    def test_checkpoint_includes_retractions_and_survives_later_writes(self) -> None:
        first = self.store.put(self.record)
        self.now = instant(11)
        retired = self.store.retract(self.record.id, expected_revision=first.revision,
                                     source="corrections.txt", locator="line:4")
        read_only = MemoryStore(self.path, read_only=True)
        before = self.path.read_bytes()
        saved = read_only.checkpoint()
        self.assertIsInstance(saved, LedgerCheckpoint)
        self.assertEqual(saved.format, "ucde.ledger-checkpoint.v1")
        self.assertEqual(saved.known_at, retired.recorded_at)
        self.assertEqual((saved.observations, saved.revisions, saved.matched), (1, 2, None))
        self.assertEqual(self.path.read_bytes(), before)

        self.now = instant(12)
        self.store.restore(self.record.id, first.revision, expected_revision=retired.revision,
                           source="corrections.txt", locator="line:5")
        self.assertEqual(read_only.checkpoint(known_at=saved.known_at), saved)
        match = read_only.checkpoint(known_at=saved.known_at, expected_sha256=saved.sha256.upper())
        self.assertTrue(match.matched)
        self.assertEqual(match.sha256, saved.sha256)
        self.assertNotEqual(read_only.checkpoint().sha256, saved.sha256)

    def test_checkpoint_flags_a_citation_change_in_an_otherwise_consistent_file(self) -> None:
        self.store.put(self.record)
        saved = self.store.checkpoint()
        self.tamper("UPDATE evidence_revision SET payload = json_set(payload, '$.locator', 'row:77')")
        self.assertTrue(self.store.verify().ok)

        changed = self.store.checkpoint(known_at=saved.known_at, expected_sha256=saved.sha256)
        self.assertFalse(changed.matched)
        self.assertEqual((changed.observations, changed.revisions), (1, 1))
        self.assertNotEqual(changed.sha256, saved.sha256)

    def test_checkpoint_covers_purge_and_requires_a_pinned_cutoff_to_compare(self) -> None:
        row = self.store.put(self.record)
        saved = self.store.checkpoint()
        with self.assertRaisesRegex(ValidationError, "known_at"):
            self.store.checkpoint(expected_sha256=saved.sha256)
        with self.assertRaisesRegex(ValidationError, "hexadecimal"):
            self.store.checkpoint(known_at=saved.known_at, expected_sha256="incomplete")

        self.store.purge(self.record.id, expected_revision=row.revision)
        removed = self.store.checkpoint(known_at=saved.known_at, expected_sha256=saved.sha256)
        self.assertFalse(removed.matched)
        self.assertEqual((removed.observations, removed.revisions), (0, 0))
        self.assertTrue(self.store.checkpoint(known_at=saved.known_at, expected_sha256=removed.sha256).matched)

    def test_edited_payloads_and_search_entries_are_reported(self) -> None:
        self.three_revisions()
        self.tamper(
            "UPDATE evidence_revision SET payload = json_set(payload, '$.text', 'Forged.') WHERE revision = 1",
            "INSERT INTO evidence_fts(rowid, body) VALUES (9999, 'planted words')",
        )
        problems = self.store.verify().problems
        self.assertIn("'wheat-01' revision 1 token count disagrees with its payload", problems)
        self.assertIn("'wheat-01' revision 1 search index entry disagrees with its payload", problems)
        self.assertIn("search index entries without an active revision: 1", problems)

    def test_values_of_the_wrong_type_are_reported_rather_than_raised(self) -> None:
        self.store.put(self.record)
        self.tamper("UPDATE evidence_revision SET token_count = 'many'")
        report = self.store.verify()
        self.assertEqual(report.problems, ("revisions with a value of the wrong type (not audited further): 1",))
        self.assertEqual((report.observations, report.revisions), (1, 1))

    def test_a_rewound_clock_is_reported_and_the_problem_list_is_bounded(self) -> None:
        self.three_revisions()
        rewound = "2000-01-01T00:00:00.000000Z"
        self.tamper(f"UPDATE ledger_state SET last_clock = '{rewound}', last_recorded = '{rewound}'")
        report = self.store.verify(max_problems=1)
        self.assertEqual((report.ok, report.problem_count), (False, 3))
        self.assertEqual(report.problems, ("'wheat-01' revision 1 was recorded after the ledger clock watermark",))
        with self.assertRaises(ValidationError):
            self.store.verify(max_problems=0)

    def test_malformed_clock_watermarks_are_reported(self) -> None:
        self.store.put(self.record)
        self.tamper("UPDATE ledger_state SET last_clock = '2025-01-10', last_recorded = 'garbage'")
        report = self.store.verify()
        self.assertEqual(report.problems, (
            "the last wall-clock reading is not a normalized UTC time",
            "the ledger clock watermark is not a normalized UTC time",
        ))

    def test_files_with_schema_objects_ucde_never_creates_are_refused(self) -> None:
        cases = {
            "trigger": ("CREATE TRIGGER copy AFTER INSERT ON evidence_revision BEGIN SELECT 1; END",),
            "view": ("DROP TABLE embedding_dimension",
                     "CREATE VIEW embedding_dimension AS SELECT 'space' AS space, 2 AS dimension"),
            "virtual table": ("DROP TABLE embedding_dimension",
                              "CREATE VIRTUAL TABLE embedding_dimension USING fts5(space, dimension)"),
            "plain search table": ("DROP TABLE evidence_fts", "CREATE TABLE evidence_fts (body TEXT)"),
        }
        for name, statements in cases.items():
            with self.subTest(case=name):
                self.path = self.path.with_name(f"{name}.db")
                MemoryStore(self.path).put(self.record)
                self.tamper(*statements)
                before = self.path.read_bytes()
                for read_only in (True, False):
                    with self.assertRaisesRegex(ValidationError, "trigger or view|does not match"):
                        MemoryStore(self.path, read_only=read_only)
                self.assertEqual(self.path.read_bytes(), before)

    def test_store_connections_cannot_attach_other_files(self) -> None:
        with closing(self.store._connect()) as connection:
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("ATTACH DATABASE ? AS other", (str(self.path.with_name("other.db")),))
        self.assertFalse(self.path.with_name("other.db").exists())

    @unittest.skipUnless(hasattr(sqlite3.Connection, "setconfig"), "SQLITE_DBCONFIG_DEFENSIVE needs Python 3.12")
    def test_store_connections_cannot_write_search_index_internals(self) -> None:
        with closing(self.store._connect()) as connection:
            with self.assertRaises(sqlite3.Error):
                connection.execute("DELETE FROM evidence_fts_data")


if __name__ == "__main__":
    unittest.main()
