from hashlib import sha256
import json
import sqlite3
import unittest

from ucde.chain import CHAIN_FORMAT, GENESIS_HEAD, REVISION_COLUMNS, checked_head, initialize_chain, load_head
from ucde.chain import record_purge, record_revisions
from ucde.model import LedgerHead, ValidationError


EARLY = "2025-05-01T00:00:00.000000Z"
LATE = "2025-05-02T00:00:00.000000Z"
PURGED = "2025-05-03T00:00:00.000000Z"


def json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def fingerprint(head: LedgerHead, when: str, operation: str, previous: str, members: list) -> str:
    values = [head.ledger_id, head.sequence, when, operation, previous, members]
    return sha256(b"UCDE-LEDGER-COMMIT-v3\x00" + json_bytes(values)).hexdigest()


class ChainWriterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE ledger_state (singleton INTEGER PRIMARY KEY);
            INSERT INTO ledger_state VALUES (1);
            CREATE TABLE evidence_revision (
                row_id INTEGER PRIMARY KEY, id TEXT, revision INTEGER, recorded_at TEXT, observed_at TEXT,
                retracted INTEGER, restored_from INTEGER, payload TEXT, token_count INTEGER, embedding_space TEXT
            );
        """)

    def insert(self, identifier: str, revision: int = 1, recorded_at: str = EARLY) -> int:
        payload = json.dumps({"id": identifier, "locator": "row:β"}, ensure_ascii=False)
        cursor = self.db.execute(
            """
            INSERT INTO evidence_revision (
                id, revision, recorded_at, observed_at, retracted, restored_from, payload, token_count, embedding_space
            ) VALUES (?,?,?,?,0,NULL,?,2,NULL)
            """, (identifier, revision, recorded_at, EARLY, payload),
        )
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def test_baseline_matches_independent_domain_hashes_in_binary_id_order(self) -> None:
        second = self.insert("β")
        first = self.insert("alpha")
        self.db.execute("BEGIN IMMEDIATE")
        head = initialize_chain(self.db, EARLY)
        links = self.db.execute("SELECT row_id, ordinal, nonce FROM chain_link ORDER BY ordinal").fetchall()
        self.assertEqual([link[0] for link in links], [first, second])
        self.assertNotEqual(links[0][2], links[1][2])
        expected_leaves = []
        for row_id, _, nonce in links:
            fields = self.db.execute(
                f"SELECT {', '.join(REVISION_COLUMNS)} FROM evidence_revision WHERE row_id = ?", (row_id,),
            ).fetchone()
            self.assertEqual(len(bytes.fromhex(nonce)), 32)
            expected_leaves.append(sha256(b"UCDE-LEDGER-LEAF-v3\x00" + bytes.fromhex(nonce)
                                          + json_bytes(fields)).hexdigest())
        self.assertEqual([row[0] for row in self.db.execute(
            "SELECT leaf_sha256 FROM chain_member ORDER BY ordinal")], expected_leaves)
        self.assertEqual(head.sha256, fingerprint(head, EARLY, "baseline", GENESIS_HEAD, expected_leaves))
        self.assertEqual(head, load_head(self.db))
        self.assertEqual(head.format, CHAIN_FORMAT)
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertIsNone(self.db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'chain_commit'").fetchone())

    def test_batch_and_purge_publish_ordered_members_without_erasing_commitments(self) -> None:
        original = self.insert("a")
        self.db.execute("BEGIN IMMEDIATE")
        first = initialize_chain(self.db, EARLY)
        correction = self.insert("a", revision=2, recorded_at=LATE)
        extra = self.insert("c", recorded_at=LATE)
        second = record_revisions(self.db, LATE, [extra, correction])
        self.assertEqual(self.db.execute("SELECT row_id FROM chain_link WHERE sequence = 2 ORDER BY ordinal").fetchall(),
                         [(extra,), (correction,)])
        written = [row[0] for row in self.db.execute(
            "SELECT leaf_sha256 FROM chain_member WHERE sequence = 2 ORDER BY ordinal")]
        self.assertEqual(second.sha256, fingerprint(second, LATE, "write", first.sha256, written))
        third = record_purge(self.db, PURGED, "a")
        targets = self.db.execute(
            "SELECT target_sequence, target_ordinal FROM chain_member WHERE sequence = 3 ORDER BY ordinal"
        ).fetchall()
        self.assertEqual(targets, [(1, 1), (2, 2)])
        self.assertEqual(third.sha256, fingerprint(third, PURGED, "purge", second.sha256, targets))
        self.assertEqual(self.db.execute("SELECT row_id FROM chain_link").fetchall(), [(extra,)])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM chain_member WHERE leaf_sha256 IS NOT NULL").fetchone(),
                         (3,))
        self.assertTrue(self.db.in_transaction)
        self.assertIsNotNone(self.db.execute("SELECT row_id FROM evidence_revision WHERE row_id = ?", (original,)).fetchone())
        self.db.commit()

    def test_writer_refuses_purge_of_an_unmapped_or_edited_revision(self) -> None:
        original = self.insert("a")
        self.db.execute("BEGIN IMMEDIATE")
        saved = initialize_chain(self.db, EARLY)
        self.db.commit()
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("UPDATE evidence_revision SET payload = '{}' WHERE row_id = ?", (original,))
        with self.assertRaises(ValidationError):
            record_purge(self.db, LATE, "a")
        self.db.rollback()
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("UPDATE evidence_revision SET observed_at = X'00' WHERE row_id = ?", (original,))
        with self.assertRaises(ValidationError):
            record_purge(self.db, LATE, "a")
        self.db.rollback()
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute("DELETE FROM chain_link WHERE row_id = ?", (original,))
        with self.assertRaises(ValidationError):
            record_purge(self.db, LATE, "a")
        self.db.rollback()
        self.assertEqual(load_head(self.db), saved)

    def test_external_receipt_normalizes_hex_case_and_rejects_invalid_values(self) -> None:
        self.assertEqual(checked_head(LedgerHead(CHAIN_FORMAT, "A" * 32, 4, "B" * 64)),
                         LedgerHead(CHAIN_FORMAT, "a" * 32, 4, "b" * 64))
        for head in (LedgerHead(CHAIN_FORMAT, "invalid", 1, GENESIS_HEAD),
                     LedgerHead(CHAIN_FORMAT, "a" * 32, 0, GENESIS_HEAD),
                     LedgerHead("other.v3", "a" * 32, 1, GENESIS_HEAD),
                     LedgerHead(CHAIN_FORMAT, "a" * 32, 1, "not a digest")):
            with self.subTest(head=head), self.assertRaises(ValidationError):
                checked_head(head)


if __name__ == "__main__":
    unittest.main()
