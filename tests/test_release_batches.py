from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ucde import ConflictError, Evidence, EvidenceRetraction, EvidenceWrite, MemoryStore, ValidationError


EARLY = datetime(2025, 3, 1, tzinfo=timezone.utc)
LATE = datetime(2025, 4, 1, tzinfo=timezone.utc)


def source_record(identifier: str) -> Evidence:
    return Evidence(id=identifier, text="Field measurement", subject=identifier, variable="height", method="ruler",
                    scale="cm", observed_at=EARLY, source="archive-v1.csv", locator=f"row:{identifier}")


class ReleaseBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = EARLY
        self.store = MemoryStore(Path(directory.name) / "ledger.db", clock=lambda: self.now)

    def test_release_is_visible_at_one_exact_cutoff_through_get_and_search(self) -> None:
        a, b = self.store.apply_batch([EvidenceWrite(source_record("a")), EvidenceWrite(source_record("b"))])
        self.assertEqual(a.recorded_at, b.recorded_at)
        self.assertEqual(self.store.get("b", known_at=a.recorded_at), b)
        self.assertIsNone(self.store.get("a", known_at=EARLY - timedelta(microseconds=1)))

        self.now = LATE
        a2, retired, c = self.store.apply_batch([
            EvidenceWrite(replace(a.evidence, text="Revised height", source="archive-v2.csv"), expected_revision=1),
            EvidenceRetraction(id="b", expected_revision=1, source="archive-v2.csv", locator="absent:b",
                               source_sha256="a" * 64),
            EvidenceWrite(source_record("c")),
        ])
        self.assertEqual({row.recorded_at for row in (a2, retired, c)}, {a2.recorded_at})
        self.assertEqual(self.store.search("", known_at=LATE).hits[0].revision.recorded_at, a2.recorded_at)
        prior = LATE - timedelta(microseconds=1)
        self.assertEqual(self.store.get("a", known_at=prior), a)
        self.assertEqual(self.store.get("b", known_at=prior), b)
        self.assertIsNone(self.store.get("c", known_at=prior))
        self.assertEqual(self.store.get("a", known_at=LATE), a2)
        self.assertIsNone(self.store.get("b", known_at=LATE))
        self.assertEqual(self.store.get("c", known_at=LATE), c)
        self.assertEqual(self.store.history("b")[-1].evidence.source_sha256, "a" * 64)
        self.assertEqual({hit.revision.evidence.id for hit in self.store.search("", known_at=LATE).hits}, {"a", "c"})

    def test_stale_revision_precedes_recording_clock_validation(self) -> None:
        first = self.store.put(source_record("a"))
        self.now = EARLY - timedelta(seconds=1)
        with self.assertRaisesRegex(ConflictError, "expected revision 9, found 1"):
            self.store.apply_batch([
                EvidenceWrite(source_record("b")),
                EvidenceRetraction(id="a", expected_revision=9, source="test.csv", locator="row:a"),
            ])
        with self.assertRaisesRegex(ValidationError, "expected_revision"):
            self.store.put(source_record("a"), expected_revision=-1)
        self.assertIsNone(self.store.get("b"))
        self.assertEqual(self.store.get("a"), first)

    def test_late_validation_failure_rolls_back_revisions_indexes_and_clock(self) -> None:
        first = self.store.put(source_record("a"))
        draft = replace(source_record("b"), text="UNCOMMITTEDWORD", embedding_space="test", embedding=(1, 2))
        incompatible = replace(source_record("c"), embedding_space="test", embedding=(1, 2, 3))
        with self.assertRaisesRegex(ValidationError, "embedding dimension"):
            self.store.apply_batch([EvidenceWrite(draft), EvidenceWrite(incompatible)])
        self.assertIsNone(self.store.get("b"))
        self.assertIsNone(self.store.get("c"))
        self.assertEqual(self.store.history("b"), ())
        self.assertEqual(self.store.search("UNCOMMITTEDWORD").hits, ())
        self.assertEqual(self.store.get("a"), first)
        committed = self.store.put(incompatible)
        self.assertEqual(datetime.fromisoformat(committed.recorded_at), EARLY + timedelta(microseconds=1))

    def test_duplicate_identifier_is_rejected_before_mutation(self) -> None:
        row = source_record("a")
        with self.assertRaisesRegex(ValidationError, "duplicate"):
            self.store.apply_batch([EvidenceWrite(row), EvidenceWrite(row, expected_revision=1)])
        self.assertIsNone(self.store.get("a"))
        self.assertEqual(self.store.apply_batch([]), ())

    def test_readonly_lookup_and_batch_permission(self) -> None:
        row = self.store.put(source_record("a"))
        readonly = MemoryStore(self.store.path, read_only=True)
        self.assertEqual(readonly.get("a", known_at=row.recorded_at), row)
        with self.assertRaises(PermissionError):
            readonly.apply_batch([EvidenceWrite(source_record("b"))])


if __name__ == "__main__":
    unittest.main()
