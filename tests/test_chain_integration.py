from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ucde import Evidence, EvidenceRetraction, EvidenceWrite, LedgerHead, MemoryStore, ValidationError


class LedgerChainTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = datetime(2025, 3, 1, tzinfo=timezone.utc)
        self.path = self.root / "evidence.db"
        self.store = MemoryStore(self.path, clock=lambda: self.now)
        self.evidence = Evidence(
            id="observation-private-17", text="Published grain yield measurement", subject="trial A",
            variable="yield", method="harvest", scale="kg", observed_at=self.now,
            source="archive.csv", locator="row:18",
        )
        self.original = self.store.put(self.evidence)

    def execute(self, statement: str) -> None:
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute(statement)
            connection.commit()

    def test_upgrade_preserves_checkpoint_and_v1_conversion(self) -> None:
        checkpoint = self.store.checkpoint()
        self.execute("DROP TABLE ledger_state")
        self.execute("PRAGMA user_version = 1")
        upgraded = MemoryStore(self.path, clock=lambda: self.now)
        self.assertEqual(upgraded.checkpoint(), checkpoint)

        baseline = upgraded.enable_chain()
        self.assertIsInstance(baseline, LedgerHead)
        self.assertEqual((baseline.format, baseline.sequence), ("ucde.ledger-chain.v3", 1))
        self.assertEqual(upgraded.enable_chain(), baseline)
        readonly = MemoryStore(self.path, read_only=True)
        self.assertEqual(readonly.checkpoint(), checkpoint)
        self.assertEqual(readonly.get(self.evidence.id), self.original)
        self.assertEqual(readonly.chain_head(), baseline)
        self.assertTrue(readonly.verify(expected_head=baseline).ok)

    def test_batch_restore_and_purge_keep_the_saved_prefix(self) -> None:
        baseline = self.store.enable_chain()
        snapshot = self.store.checkpoint()
        self.now += timedelta(days=1)
        new_id = "second-observation"
        written = self.store.apply_batch((
            EvidenceRetraction(self.evidence.id, 1, "archive.csv", "removed:17"),
            EvidenceWrite(replace(self.evidence, id=new_id)),
        ))
        self.assertEqual(written[0].recorded_at, written[1].recorded_at)
        batch = self.store.chain_head()
        self.assertEqual(batch.sequence, 2)

        self.store.restore(self.evidence.id, 1, expected_revision=2, source="archive.csv", locator="row:19")
        self.assertEqual(self.store.chain_head().sequence, 3)
        self.assertTrue(self.store.purge(self.evidence.id, expected_revision=3))
        self.assertEqual(self.store.chain_head().sequence, 4)
        self.assertTrue(self.store.verify(expected_head=baseline).ok)
        self.assertTrue(self.store.verify(expected_head=batch).ok)
        self.assertEqual(self.store.history(self.evidence.id), ())
        self.assertNotEqual(self.store.checkpoint(known_at=snapshot.known_at).sha256, snapshot.sha256)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM chain_link").fetchone()[0], 1)
            targets = connection.execute(
                "SELECT leaf_sha256, target_sequence, target_ordinal FROM chain_member WHERE sequence = 4 ORDER BY ordinal"
            ).fetchall()
            self.assertEqual(targets, [(None, 1, 1), (None, 2, 1), (None, 3, 1)])

    def test_empty_migration_leaves_a_valid_first_write_at_the_minimum_clock(self) -> None:
        earliest = datetime.min.replace(tzinfo=timezone.utc)
        store = MemoryStore(self.root / "empty.db", clock=lambda: earliest)
        baseline = store.enable_chain()
        self.assertTrue(store.verify(expected_head=baseline).ok)
        first = store.put(replace(self.evidence, observed_at=earliest))
        self.assertEqual(datetime.fromisoformat(first.recorded_at), earliest + timedelta(microseconds=1))
        self.assertTrue(store.verify(expected_head=baseline).ok)

    def test_migration_preserves_native_utf16_archives(self) -> None:
        for encoding in ("UTF-16LE", "UTF-16BE"):
            with self.subTest(encoding=encoding):
                path = self.root / f"{encoding}.db"
                with closing(sqlite3.connect(path)) as connection:
                    connection.execute(f"PRAGMA encoding = '{encoding}'")
                    connection.execute("VACUUM")
                    self.assertEqual(connection.execute("PRAGMA encoding").fetchone()[0].lower(), encoding.lower())
                store = MemoryStore(path, clock=lambda: self.now)
                store.apply_batch(EvidenceWrite(replace(self.evidence, id=identifier))
                                  for identifier in ("A", "\u0100", "\ue000", "\U00010000"))
                original = self.root / f"{encoding}-original.jsonl"
                upgraded = self.root / f"{encoding}-upgraded.jsonl"
                before = store.export_archive(original)
                head = store.enable_chain()
                self.assertEqual(store.export_archive(upgraded), before)
                self.assertEqual(upgraded.read_bytes(), original.read_bytes())
                self.assertTrue(store.verify(expected_head=head).ok)

    def test_saved_head_detects_older_backup_and_a_consistent_citation_edit(self) -> None:
        baseline = self.store.enable_chain()
        backup_path = self.root / "older.db"
        with closing(sqlite3.connect(self.path)) as source, closing(sqlite3.connect(backup_path)) as destination:
            source.backup(destination)
        self.store.put(replace(self.evidence, locator="row:22"), expected_revision=1)
        later = self.store.chain_head()
        older = MemoryStore(backup_path, read_only=True)
        self.assertTrue(older.verify(expected_head=baseline).ok)
        self.assertFalse(older.verify(expected_head=later).ok)

        self.execute("UPDATE evidence_revision SET payload = json_set(payload, '$.locator', 'row:90') WHERE revision = 1")
        report = self.store.verify(expected_head=later)
        self.assertFalse(report.ok)
        self.assertTrue(any("commitment" in problem or "leaf" in problem for problem in report.problems))
        with self.assertRaises(ValidationError):
            self.store.enable_chain()

    def test_write_failure_rolls_back_head_revisions_and_clock(self) -> None:
        baseline = self.store.enable_chain()
        checkpoint = self.store.checkpoint()
        from ucde.chain import record_revisions

        def fail_after_chain(*args):
            record_revisions(*args)
            raise OSError("injected failure after the chain write")

        with patch("ucde.store.record_revisions", side_effect=fail_after_chain):
            for operation in (
                lambda: self.store.apply_batch((
                    EvidenceWrite(replace(self.evidence, locator="row:20"), expected_revision=1),
                    EvidenceWrite(replace(self.evidence, id="new-id")),
                )),
                lambda: self.store.retract(self.evidence.id, expected_revision=1, source="archive.csv", locator="line:2"),
                lambda: self.store.restore(self.evidence.id, 1, expected_revision=1, source="archive.csv", locator="line:3"),
            ):
                with self.subTest(operation=operation), self.assertRaisesRegex(OSError, "injected failure"):
                    operation()
        self.assertEqual(self.store.chain_head(), baseline)
        self.assertEqual(self.store.checkpoint(), checkpoint)
        self.assertEqual(self.store.history(self.evidence.id), (self.original,))
        self.assertIsNone(self.store.get("new-id"))
        committed = self.store.put(replace(self.evidence, locator="row:23"), expected_revision=1)
        self.assertEqual(datetime.fromisoformat(committed.recorded_at), self.now + timedelta(microseconds=1))
        self.assertTrue(self.store.verify(expected_head=baseline).ok)

    def test_failed_baseline_reverts_schema_and_preserves_the_checkpoint(self) -> None:
        checkpoint = self.store.checkpoint()
        from ucde.chain import initialize_chain

        def fail_after_baseline(*args):
            initialize_chain(*args)
            raise OSError("injected failure after baseline")

        with patch("ucde.store.initialize_chain", side_effect=fail_after_baseline):
            with self.assertRaisesRegex(OSError, "injected failure"):
                self.store.enable_chain()
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertIsNone(connection.execute("SELECT 1 FROM sqlite_schema WHERE name = 'chain_commit'").fetchone())
        self.assertEqual(self.store.checkpoint(), checkpoint)
        self.assertTrue(self.store.verify().ok)

    def test_failed_purge_rolls_back_deleted_rows_and_commit_coordinates(self) -> None:
        baseline = self.store.enable_chain()
        checkpoint = self.store.checkpoint()
        connect = self.store._connect

        def deny_floor_update(action, table, column, _database, _trigger):
            if action == sqlite3.SQLITE_UPDATE and (table, column) == ("ledger_state", "revision_floor"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def connect_with_failure():
            connection = connect()
            connection.set_authorizer(deny_floor_update)
            return connection

        with patch.object(self.store, "_connect", side_effect=connect_with_failure):
            with self.assertRaises(sqlite3.DatabaseError):
                self.store.purge(self.evidence.id, expected_revision=1)
        self.assertEqual(self.store.chain_head(), baseline)
        self.assertEqual(self.store.get(self.evidence.id), self.original)
        self.assertEqual(self.store.checkpoint(), checkpoint)
        self.assertTrue(self.store.verify(expected_head=baseline).ok)


if __name__ == "__main__":
    unittest.main()
