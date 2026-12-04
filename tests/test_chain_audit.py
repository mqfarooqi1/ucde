from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from ucde import Evidence, MemoryStore
from ucde.chain_audit import audit_chain
from ucde.model import LedgerHead


LEDGER_ID = "ab" * 16
FORMAT = "ucde.ledger-chain.v3"
GENESIS = "0" * 64
BASELINE_AT = "2025-01-10T00:00:00.000000Z"
WRITE_AT = "2025-01-11T00:00:00.000000Z"
PURGE_AT = "2025-01-12T00:00:00.000000Z"


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def commit_digest(sequence, recorded_at, operation, previous, members) -> str:
    return sha256(b"UCDE-LEDGER-COMMIT-v3\x00" + canonical((
        LEDGER_ID, sequence, recorded_at, operation, previous, members,
    ))).hexdigest()


class ChainAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "audit.db"
        now = datetime.fromisoformat(BASELINE_AT)
        store = MemoryStore(self.path, clock=lambda: now)
        evidence = Evidence(
            id="sample-α", text="Published leaf height", subject="trial", variable="height",
            method="ruler", scale="cm", observed_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
            source="labbook.csv", locator="row:7",
        )
        store.put(evidence)
        now = datetime.fromisoformat(WRITE_AT)
        store.put(replace(evidence, id="sample-two", locator="row:9"))
        self.connection = sqlite3.connect(self.path)
        self.addCleanup(self.connection.close)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript("""
            ALTER TABLE ledger_state ADD COLUMN chain_id TEXT;
            ALTER TABLE ledger_state ADD COLUMN chain_sequence INTEGER;
            ALTER TABLE ledger_state ADD COLUMN chain_head TEXT;
            CREATE TABLE chain_commit (
                sequence INTEGER PRIMARY KEY, recorded_at TEXT, operation TEXT, previous_head TEXT, sha256 TEXT
            );
            CREATE TABLE chain_member (
                sequence INTEGER, ordinal INTEGER, leaf_sha256 TEXT, target_sequence INTEGER, target_ordinal INTEGER,
                PRIMARY KEY (sequence, ordinal)
            );
            CREATE TABLE chain_link (
                row_id INTEGER PRIMARY KEY, sequence INTEGER, ordinal INTEGER, nonce TEXT,
                UNIQUE (sequence, ordinal)
            );
        """)
        rows = self.connection.execute("""
            SELECT row_id, id, revision, recorded_at, observed_at, retracted, restored_from,
                   payload, token_count, embedding_space
            FROM evidence_revision ORDER BY row_id
        """).fetchall()
        self.heads = [LedgerHead(FORMAT, LEDGER_ID, 0, GENESIS)]
        for sequence, row in enumerate(rows, 1):
            nonce = f"{sequence:064x}"
            leaf = sha256(b"UCDE-LEDGER-LEAF-v3\x00" + bytes.fromhex(nonce) + canonical(tuple(row)[1:])).hexdigest()
            operation = "baseline" if sequence == 1 else "write"
            self.add_commit(row["recorded_at"], operation, [leaf])
            self.connection.execute("INSERT INTO chain_link VALUES (?, ?, 1, ?)", (row["row_id"], sequence, nonce))
        self.connection.commit()

    def add_commit(self, recorded_at: str, operation: str, members: list) -> None:
        previous = self.heads[-1]
        sequence = previous.sequence + 1
        digest = commit_digest(sequence, recorded_at, operation, previous.sha256, members)
        self.connection.execute("INSERT INTO chain_commit VALUES (?, ?, ?, ?, ?)",
                                (sequence, recorded_at, operation, previous.sha256, digest))
        for ordinal, value in enumerate(members, 1):
            if isinstance(value, str):
                fields = (value, None, None)
            else:
                fields = (None, *value)
            self.connection.execute("INSERT INTO chain_member VALUES (?, ?, ?, ?, ?)", (sequence, ordinal, *fields))
        self.connection.execute(
            "UPDATE ledger_state SET chain_id=?, chain_sequence=?, chain_head=?, last_recorded=? WHERE singleton=1",
            (LEDGER_ID, sequence, digest, recorded_at),
        )
        self.heads.append(LedgerHead(FORMAT, LEDGER_ID, sequence, digest))

    def problems(self, expected_head=None, connection=None) -> list[str]:
        issues: list[str] = []
        audit_chain(connection if connection is not None else self.connection, issues.append, expected_head)
        return issues

    def test_verified_prefix_and_exact_purge_are_valid(self) -> None:
        self.assertEqual(self.problems(self.heads[1]), [])
        self.connection.execute("DELETE FROM chain_link WHERE sequence=1")
        self.connection.execute("DELETE FROM evidence_revision WHERE id='sample-α'")
        self.add_commit(PURGE_AT, "purge", [(1, 1)])
        self.assertEqual(self.problems(self.heads[2]), [])
        self.assertEqual(self.problems(self.heads[3]), [])

    def test_payload_changes_and_missing_leaf_references_fail(self) -> None:
        self.connection.execute(
            "UPDATE evidence_revision SET payload=json_set(payload, '$.locator', 'row:42') WHERE id='sample-α'"
        )
        self.assertTrue(any("commitment" in issue for issue in self.problems(self.heads[2])))
        self.connection.execute("DELETE FROM chain_link WHERE sequence=2")
        self.assertTrue(any("missing" in issue for issue in self.problems()))

    def test_wrong_identity_and_stale_backup_are_distinct(self) -> None:
        self.assertTrue(any("identity" in issue for issue in self.problems(replace(self.heads[1], ledger_id="fa" * 16))))
        with closing(sqlite3.connect(":memory:")) as stale:
            self.connection.backup(stale)
            stale.row_factory = sqlite3.Row
            stale.execute("DELETE FROM chain_link WHERE sequence=2")
            stale.execute("DELETE FROM evidence_revision WHERE id='sample-two'")
            stale.execute("DELETE FROM chain_member WHERE sequence=2")
            stale.execute("DELETE FROM chain_commit WHERE sequence=2")
            stale.execute(
                "UPDATE ledger_state SET chain_sequence=1, chain_head=?, last_recorded=?",
                (self.heads[1].sha256, BASELINE_AT),
            )
            self.assertEqual(self.problems(self.heads[1], stale), [])
            self.assertTrue(any("ahead" in issue for issue in self.problems(self.heads[2], stale)))

    def test_structural_violations_report_instead_of_raising(self) -> None:
        self.connection.execute("UPDATE chain_member SET ordinal='odd' WHERE sequence=2")
        self.connection.execute("UPDATE chain_commit SET recorded_at='invalid' WHERE sequence=2")
        self.connection.execute("INSERT INTO chain_member VALUES (99, 1, ?, NULL, NULL)", ("fa" * 32,))
        self.assertTrue(self.problems(self.heads[2]))
        self.connection.execute("UPDATE ledger_state SET chain_sequence='invalid'")
        self.assertTrue(self.problems())

    def test_duplicate_purge_and_purge_of_retained_revision_are_rejected(self) -> None:
        self.add_commit(PURGE_AT, "purge", [(1, 1), (1, 1)])
        self.assertTrue(any("purge" in issue for issue in self.problems()))
        self.connection.execute("DELETE FROM chain_link WHERE sequence=1")
        self.connection.execute("DELETE FROM evidence_revision WHERE id='sample-α'")
        self.assertTrue(any("purge" in issue for issue in self.problems()))

    def test_damaged_tables_cannot_hide_duplicate_links_or_malformed_commit_ids(self) -> None:
        self.connection.executescript("""
            ALTER TABLE chain_commit RENAME TO old_commit;
            CREATE TABLE chain_commit AS SELECT * FROM old_commit;
            INSERT INTO chain_commit SELECT * FROM old_commit WHERE sequence=1;
            INSERT INTO chain_commit VALUES ('invalid', NULL, NULL, NULL, NULL);
            ALTER TABLE chain_link RENAME TO old_link;
            CREATE TABLE chain_link AS SELECT * FROM old_link;
            INSERT INTO chain_link SELECT * FROM old_link WHERE sequence=1;
        """)
        issues = self.problems()
        self.assertTrue(any("commit sequence must be an integer" in issue for issue in issues))
        self.assertTrue(any("duplicate commit sequences" in issue for issue in issues))
        self.assertTrue(any("duplicate chain links" in issue for issue in issues))


if __name__ == "__main__":
    unittest.main()
