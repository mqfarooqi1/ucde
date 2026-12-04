"""Schema 3 commitment writes inside the ledger's SQLite transaction."""

from collections.abc import Iterable, Iterator, Sequence
from hashlib import sha256
from hmac import compare_digest
import json
import re
from secrets import token_hex
import sqlite3

from .model import LedgerHead, ValidationError, bounded_integer, checked_sha256, timestamp


CHAIN_FORMAT = "ucde.ledger-chain.v3"
GENESIS_HEAD = "0" * 64
CHAIN_TABLES = ("chain_commit", "chain_member", "chain_link")
REVISION_COLUMNS = (
    "id", "revision", "recorded_at", "observed_at", "retracted", "restored_from",
    "payload", "token_count", "embedding_space",
)
_MAX_SEQUENCE = 2**63 - 1
_LEAF_DOMAIN = b"UCDE-LEDGER-LEAF-v3\x00"
_COMMIT_DOMAIN = b"UCDE-LEDGER-COMMIT-v3\x00"
_FIELDS = ", ".join(REVISION_COLUMNS)
_SCHEMA = (
    "ALTER TABLE ledger_state ADD COLUMN chain_id TEXT",
    "ALTER TABLE ledger_state ADD COLUMN chain_sequence INTEGER",
    "ALTER TABLE ledger_state ADD COLUMN chain_head TEXT",
    """CREATE TABLE chain_commit (
        sequence INTEGER PRIMARY KEY,
        recorded_at TEXT NOT NULL,
        operation TEXT NOT NULL,
        previous_head TEXT NOT NULL,
        sha256 TEXT NOT NULL
    )""",
    """CREATE TABLE chain_member (
        sequence INTEGER NOT NULL,
        ordinal INTEGER NOT NULL,
        leaf_sha256 TEXT,
        target_sequence INTEGER,
        target_ordinal INTEGER,
        PRIMARY KEY (sequence, ordinal)
    )""",
    """CREATE TABLE chain_link (
        row_id INTEGER PRIMARY KEY,
        sequence INTEGER NOT NULL,
        ordinal INTEGER NOT NULL,
        nonce TEXT NOT NULL,
        UNIQUE (sequence, ordinal)
    )""",
)


def _canonical(value: object) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as error:
        raise ValidationError("chain frame contains a value that cannot be encoded") from error


def _recording_time(value: str) -> str:
    if timestamp(value, "chain recording time") != value:
        raise ValidationError("chain recording time must be a normalized UTC timestamp")
    return value


def checked_head(head: LedgerHead) -> LedgerHead:
    """Validate and normalize a separately saved chain head."""
    if not isinstance(head, LedgerHead) or head.format != CHAIN_FORMAT:
        raise ValidationError("unsupported ledger chain head format")
    if not isinstance(head.ledger_id, str) or re.fullmatch(r"[0-9a-fA-F]{32}", head.ledger_id) is None:
        raise ValidationError("ledger_id must be a 32-character hexadecimal identifier")
    sequence = bounded_integer(head.sequence, "chain sequence", 1, _MAX_SEQUENCE)
    return LedgerHead(CHAIN_FORMAT, head.ledger_id.lower(), sequence, checked_sha256(head.sha256, "chain head"))


def load_head(connection: sqlite3.Connection) -> LedgerHead:
    """Read the durable state row without changing the transaction."""
    state = connection.execute("SELECT chain_id, chain_sequence, chain_head FROM ledger_state WHERE singleton = 1")
    row = state.fetchone()
    if row is None:
        raise ValidationError("the ledger chain state is missing")
    raw = LedgerHead(CHAIN_FORMAT, *tuple(row))
    normalized = checked_head(raw)
    if raw != normalized:
        raise ValidationError("the ledger chain state is not in canonical form")
    return normalized


def leaf_hash(nonce: str, fields: tuple[object, ...]) -> str:
    normalized_nonce = checked_sha256(nonce, "chain nonce")
    if nonce != normalized_nonce:
        raise ValidationError("chain nonce is not in canonical form")
    return sha256(_LEAF_DOMAIN + bytes.fromhex(nonce) + _canonical(fields)).hexdigest()


def commit_hash(
    ledger_id: str, sequence: int, recorded_at: str, operation: str, previous_head: str,
    members: Iterable[str | tuple[int, int]],
) -> str:
    """Hash the canonical commit frame while streaming one member at a time."""
    digest = sha256(_COMMIT_DOMAIN)
    digest.update(_canonical((ledger_id, sequence, recorded_at, operation, previous_head))[:-1] + b",[")
    for position, member in enumerate(members):
        if position:
            digest.update(b",")
        digest.update(_canonical(member))
    digest.update(b"]]")
    return digest.hexdigest()


def _write_commit(
    connection: sqlite3.Connection, previous: LedgerHead, recorded_at: str, operation: str,
    members: Iterable[str | tuple[int, int]],
) -> LedgerHead:
    sequence = previous.sequence + 1
    digest = commit_hash(previous.ledger_id, sequence, recorded_at, operation, previous.sha256, members)
    connection.execute("INSERT INTO chain_commit VALUES (?, ?, ?, ?, ?)",
                       (sequence, recorded_at, operation, previous.sha256, digest))
    connection.execute(
        "UPDATE ledger_state SET chain_id = ?, chain_sequence = ?, chain_head = ? WHERE singleton = 1",
        (previous.ledger_id, sequence, digest),
    )
    return LedgerHead(CHAIN_FORMAT, previous.ledger_id, sequence, digest)


def _attach_revisions(
    connection: sqlite3.Connection, sequence: int, rows: Iterable[sqlite3.Row | tuple],
) -> Iterator[str]:
    for ordinal, row in enumerate(rows, start=1):
        nonce = token_hex(32)
        leaf = leaf_hash(nonce, tuple(row[1:]))
        connection.execute(
            "INSERT INTO chain_member (sequence, ordinal, leaf_sha256) VALUES (?, ?, ?)", (sequence, ordinal, leaf),
        )
        connection.execute("INSERT INTO chain_link VALUES (?, ?, ?, ?)", (row[0], sequence, ordinal, nonce))
        yield leaf


def initialize_chain(connection: sqlite3.Connection, recorded_at: str) -> LedgerHead:
    """Commit all retained revisions as a migration baseline without rewriting them."""
    _recording_time(recorded_at)
    for statement in _SCHEMA:
        connection.execute(statement)
    previous = LedgerHead(CHAIN_FORMAT, token_hex(16), 0, GENESIS_HEAD)
    rows = connection.execute(f"SELECT row_id, {_FIELDS} FROM evidence_revision ORDER BY id COLLATE BINARY, revision")
    return _write_commit(connection, previous, recorded_at, "baseline", _attach_revisions(connection, 1, rows))


def _prior_commit(connection: sqlite3.Connection, recorded_at: str) -> LedgerHead:
    _recording_time(recorded_at)
    previous = load_head(connection)
    bounded_integer(previous.sequence + 1, "new chain sequence", 2, _MAX_SEQUENCE)
    row = connection.execute("SELECT recorded_at, sha256 FROM chain_commit WHERE sequence = ?",
                             (previous.sequence,)).fetchone()
    if row is None or row[1] != previous.sha256:
        raise ValidationError("ledger chain head does not match its stored commit")
    if recorded_at <= _recording_time(row[0]):
        raise ValidationError("a chain commit must follow the previous recording time")
    return previous


def _write_rows(connection: sqlite3.Connection, row_ids: Sequence[int]) -> Iterator[tuple | sqlite3.Row]:
    for row_id in row_ids:
        row = connection.execute(f"SELECT row_id, {_FIELDS} FROM evidence_revision WHERE row_id = ?",
                                 (row_id,)).fetchone()
        if row is None:
            raise ValidationError("a revision to be committed is missing")
        yield row


def record_revisions(connection: sqlite3.Connection, recorded_at: str, row_ids: Sequence[int]) -> LedgerHead:
    """Append one commitment frame for the supplied transaction's write order."""
    if not row_ids:
        raise ValidationError("a write commitment requires at least one revision")
    previous = _prior_commit(connection, recorded_at)
    members = _attach_revisions(connection, previous.sequence + 1, _write_rows(connection, row_ids))
    return _write_commit(connection, previous, recorded_at, "write", members)


def _purge_members(
    connection: sqlite3.Connection, sequence: int, identifier: str,
) -> Iterator[tuple[int, int]]:
    fields = ", ".join(f"r.{name}" for name in REVISION_COLUMNS)
    rows = connection.execute(f"""
        SELECT l.sequence, l.ordinal, l.nonce, m.leaf_sha256, c.operation, {fields}
        FROM evidence_revision AS r
        LEFT JOIN chain_link AS l ON l.row_id = r.row_id
        LEFT JOIN chain_member AS m ON m.sequence = l.sequence AND m.ordinal = l.ordinal
            AND m.target_sequence IS NULL AND m.target_ordinal IS NULL
        LEFT JOIN chain_commit AS c ON c.sequence = l.sequence
        WHERE r.id = ? ORDER BY l.sequence, l.ordinal
    """, (identifier,))
    ordinal = 0
    for ordinal, row in enumerate(rows, start=1):
        target_sequence, target_ordinal, nonce, saved_leaf, operation = row[:5]
        if (type(target_sequence) is not int or not 1 <= target_sequence < sequence
                or type(target_ordinal) is not int or target_ordinal < 1
                or operation not in ("baseline", "write")
                or not isinstance(nonce, str) or not isinstance(saved_leaf, str)):
            raise ValidationError("the purge target has a missing or malformed chain link")
        validated_leaf = checked_sha256(saved_leaf, "purge target commitment")
        if saved_leaf != validated_leaf or not compare_digest(saved_leaf, leaf_hash(nonce, tuple(row[5:]))):
            raise ValidationError("the purge target does not match its committed revision")
        connection.execute(
            "INSERT INTO chain_member (sequence, ordinal, target_sequence, target_ordinal) VALUES (?, ?, ?, ?)",
            (sequence, ordinal, target_sequence, target_ordinal),
        )
        yield target_sequence, target_ordinal
    if not ordinal:
        raise ValidationError("a purge commitment requires at least one retained revision")


def record_purge(connection: sqlite3.Connection, recorded_at: str, identifier: str) -> LedgerHead:
    """Commit opaque purge references and erase the live links before row deletion."""
    previous = _prior_commit(connection, recorded_at)
    members = _purge_members(connection, previous.sequence + 1, identifier)
    head = _write_commit(connection, previous, recorded_at, "purge", members)
    connection.execute(
        "DELETE FROM chain_link WHERE row_id IN (SELECT row_id FROM evidence_revision WHERE id = ?)", (identifier,),
    )
    return head
