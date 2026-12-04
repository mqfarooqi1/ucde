from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ucde import Evidence, EvidenceWrite, MemoryStore, verify_archive


class ArchiveExportTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = datetime.fromisoformat("2025-03-01T15:00:00Z")
        self.store = MemoryStore(self.root / "history.db", clock=lambda: self.now)
        self.original = self.store.put(Evidence(
            id="sample-β", text="Historical sample\nBaseline reading", subject="sample A", variable="height",
            method="ruler", scale="cm", observed_at=self.now, source="archive.csv", locator="row:1",
        ))

    def test_archive_preserves_the_checkpoint_stream_and_retracted_history(self) -> None:
        self.now += timedelta(days=1)
        corrected = self.store.put(replace(self.original.evidence, locator="row:9"), expected_revision=1)
        retired = self.store.retract(corrected.evidence.id, expected_revision=2, source="retired.csv", locator="row:4")
        self.now += timedelta(days=1)
        self.store.restore(corrected.evidence.id, revision=1, expected_revision=3, source="restore.csv", locator="row:7")
        readonly = MemoryStore(self.store.path, read_only=True)
        database_before = self.store.path.read_bytes()
        output = self.root / "archive.jsonl"

        receipt = readonly.export_archive(output, known_at=retired.recorded_at)

        encoded = output.read_bytes()
        header, *rows = [json.loads(line) for line in encoded.split(b"\n")[:-1]]
        self.assertEqual(header, [receipt.format, retired.recorded_at])
        self.assertEqual([entry[1] for entry in rows], [1, 2, 3])
        self.assertEqual([entry[4] for entry in rows], [0, 0, 1])
        self.assertEqual([json.loads(entry[6])["locator"] for entry in rows], ["row:1", "row:9", "row:4"])
        self.assertEqual(receipt, readonly.checkpoint(known_at=retired.recorded_at))
        self.assertEqual(receipt.sha256, sha256(encoded).hexdigest())
        self.assertEqual(self.store.path.read_bytes(), database_before)

    def test_archive_does_not_overwrite_a_file(self) -> None:
        existing = self.root / "archive.jsonl"
        existing.write_bytes(b"existing archive")
        with self.assertRaises(FileExistsError):
            self.store.export_archive(existing)
        self.assertEqual(existing.read_bytes(), b"existing archive")

    def test_detached_verification_preserves_native_utf16_checkpoint_order(self) -> None:
        for encoding in ("UTF-16LE", "UTF-16BE"):
            with self.subTest(encoding=encoding):
                database = self.root / f"{encoding}.db"
                with closing(sqlite3.connect(database)) as connection:
                    connection.execute(f"PRAGMA encoding = '{encoding}'")
                    connection.execute("VACUUM")
                    self.assertEqual(connection.execute("PRAGMA encoding").fetchone()[0].lower(), encoding.lower())
                store = MemoryStore(database, clock=lambda: self.now)
                store.apply_batch(EvidenceWrite(replace(self.original.evidence, id=identifier))
                                  for identifier in ("\ue000", "A", "\U00010000", "\u0100"))
                saved = store.checkpoint()
                archive = self.root / f"{encoding}.jsonl"
                self.assertEqual(store.export_archive(archive), saved)
                self.assertEqual(verify_archive(archive, expected_sha256=saved.sha256), replace(saved, matched=True))

    def test_failed_archive_removes_its_incomplete_output(self) -> None:
        output = self.root / "partial.jsonl"
        with patch("ucde.store.checkpoint_line", side_effect=[b"header\n", OSError("injected failure")]):
            with self.assertRaisesRegex(OSError, "injected failure"):
                self.store.export_archive(output)
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
