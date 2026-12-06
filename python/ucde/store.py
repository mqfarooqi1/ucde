"""Transactional, model-independent evidence memory on SQLite."""

from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from heapq import nsmallest
from hmac import compare_digest
import json
from math import fsum
from pathlib import Path
import re
import sqlite3
import sys
from typing import BinaryIO

from .archive import CHECKPOINT_FORMAT, MAX_ARCHIVE_LINE_BYTES, checkpoint_line
from .chain import CHAIN_TABLES, checked_head, initialize_chain, load_head, record_purge, record_revisions
from .chain_audit import audit_chain
from .model import (
    ConflictError, Evidence, EvidenceRetraction, EvidenceWrite, LedgerCheckpoint, LedgerHead,
    Revision, SearchResult, ValidationError,
    VerificationReport, bounded_integer,
    checked_context, checked_sha256, checked_text, checked_vector, timestamp, unit_vector, validated_evidence,
)
from .ranking import Candidate, STRATEGIES, bm25, date_distance, rank, tokens


APPLICATION_ID = 0x55434445
SCHEMA_VERSION = 2
CHAIN_SCHEMA_VERSION = 3
EMPTY_BASELINE_TIME = "0001-01-01T00:00:00.000000Z"
MAX_REVISION = 2**63 - 1
STATE_SCHEMA = """CREATE TABLE ledger_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    last_clock TEXT NOT NULL,
    last_recorded TEXT NOT NULL,
    revision_floor TEXT NOT NULL
)"""
SCHEMA = (
    """CREATE TABLE evidence_revision (
           row_id INTEGER PRIMARY KEY,
           id TEXT NOT NULL,
           revision INTEGER NOT NULL CHECK(revision > 0),
           recorded_at TEXT NOT NULL,
           observed_at TEXT NOT NULL,
           retracted INTEGER NOT NULL CHECK(retracted IN (0, 1)),
           restored_from INTEGER,
           payload TEXT NOT NULL CHECK(json_valid(payload)),
           token_count INTEGER NOT NULL,
           embedding_space TEXT,
           UNIQUE(id, revision)
       )""",
    "CREATE INDEX evidence_revision_snapshot ON evidence_revision(id, recorded_at, revision)",
    "CREATE INDEX evidence_revision_space ON evidence_revision(embedding_space)",
    "CREATE TABLE embedding_dimension (space TEXT PRIMARY KEY, dimension INTEGER NOT NULL)",
    STATE_SCHEMA,
    "INSERT INTO ledger_state VALUES (1, '', '', '1')",
    "CREATE VIRTUAL TABLE evidence_fts USING fts5(body, tokenize='ascii')",
)
FTS_DEFINITION = re.compile(r'CREATE\s+VIRTUAL\s+TABLE\s+"?evidence_fts"?\s+USING\s+fts5\s*\(', re.IGNORECASE)
# Tables are not STRICT, so a modified file can hold any storage class in any column.
WELL_TYPED = """typeof(id) = 'text' AND typeof(revision) = 'integer' AND typeof(recorded_at) = 'text'
    AND typeof(observed_at) = 'text' AND typeof(retracted) = 'integer' AND retracted IN (0, 1)
    AND typeof(restored_from) IN ('integer', 'null') AND typeof(payload) = 'text'
    AND typeof(token_count) = 'integer' AND typeof(embedding_space) IN ('text', 'null')"""

SNAPSHOT = """
    WITH latest AS (
        SELECT id, MAX(revision) AS revision
        FROM evidence_revision
        WHERE recorded_at <= ?
        GROUP BY id
    ), eligible AS (
        SELECT r.* FROM evidence_revision AS r JOIN latest USING (id, revision)
        WHERE r.retracted = 0 AND r.observed_at <= ?
"""


def _decode(row: sqlite3.Row) -> Revision:
    payload = json.loads(row["payload"])
    if payload["embedding"] is not None:
        payload["embedding"] = tuple(payload["embedding"])
    return Revision(Evidence(**payload), row["revision"], row["recorded_at"], bool(row["retracted"]),
                    row["restored_from"])


def _revisions(connection: sqlite3.Connection, row_ids: list[int]) -> dict[int, Revision]:
    rows = connection.execute("SELECT * FROM evidence_revision WHERE row_id IN (SELECT value FROM json_each(?))",
                              (json.dumps(row_ids),))
    return {row["row_id"]: _decode(row) for row in rows}


def _harden(connection: sqlite3.Connection) -> None:
    # SQL stored in the file is input: it may not call functions or virtual tables
    # that SQLite has not marked as safe for schema use.
    connection.execute("PRAGMA trusted_schema = OFF")
    # The ledger never attaches another database, so no statement can either.
    connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    if sys.version_info >= (3, 12):
        # Refuse schema edits and direct writes to FTS5 shadow tables.
        connection.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)


def _verify_schema(connection: sqlite3.Connection, version: int) -> None:
    """Refuse a file whose schema could change ledger behavior, whatever its header says."""
    objects = {name: (kind, sql or "") for kind, name, sql in
               connection.execute("SELECT type, name, sql FROM sqlite_schema")}
    if any(kind in ("trigger", "view") for kind, _ in objects.values()):
        raise ValidationError("evidence store defines a trigger or view, which UCDE never creates")
    tables = ["evidence_revision", "embedding_dimension"] + (["ledger_state"] if version >= 2 else [])
    if version >= CHAIN_SCHEMA_VERSION:
        tables.extend(CHAIN_TABLES)
    for name in tables:
        kind, sql = objects.get(name, ("", ""))
        if kind != "table" or not sql.upper().startswith("CREATE TABLE"):
            raise ValidationError(f"evidence store table {name} does not match the UCDE schema")
    if not FTS_DEFINITION.match(objects.get("evidence_fts", ("", ""))[1]):
        raise ValidationError("evidence store search index does not match the UCDE schema")


def _is_normalized_time(value: str) -> bool:
    try:
        return timestamp(value, "ledger watermark") == value
    except ValidationError:
        return False


def _audit_ledger(connection: sqlite3.Connection, report: Callable[[str], None]) -> None:
    """Check every revision against the invariants the write path maintains."""
    state = connection.execute(
        "SELECT last_clock, last_recorded, revision_floor FROM ledger_state WHERE singleton = 1"
    ).fetchone()
    last_recorded = None
    if state is None or not all(isinstance(value, str) for value in state):
        report("the ledger state row is missing or malformed")
    else:
        last_clock, last_recorded, floor = state
        normalized = True
        for value, name in ((last_clock, "the last wall-clock reading"), (last_recorded, "the ledger clock watermark")):
            if value and not _is_normalized_time(value):
                report(f"{name} is not a normalized UTC time")
                normalized = False
        if not normalized:
            last_recorded = None  # Comparing revisions with a malformed value would only add noise.
        elif last_clock > last_recorded:
            report("the ledger clock watermark precedes the last wall-clock reading")
        # A purge of revision MAX_REVISION legitimately leaves the floor one past it.
        if not re.fullmatch(r"[1-9][0-9]{0,18}", floor) or int(floor) > MAX_REVISION + 1:
            report("the revision floor is not a valid revision number")
    malformed = connection.execute(f"SELECT count(*) FROM evidence_revision WHERE NOT ({WELL_TYPED})").fetchone()[0]
    if malformed:
        report(f"revisions with a value of the wrong type (not audited further): {malformed}")
    dimensions = dict(connection.execute("SELECT space, dimension FROM embedding_dimension").fetchall())
    used_spaces = set()
    previous: sqlite3.Row | None = None
    active: dict[int, bool] = {}
    rows = connection.execute(f"""
        SELECT r.*, f.body AS indexed_body
        FROM evidence_revision AS r LEFT JOIN evidence_fts AS f ON f.rowid = r.row_id
        WHERE {WELL_TYPED} ORDER BY r.id, r.revision
    """)
    for row in rows:
        label = f"{row['id']!r} revision {row['revision']}"
        if previous is None or previous["id"] != row["id"]:
            active = {}
            if row["retracted"]:
                report(f"{label} retracts an observation that has no earlier active revision")
        else:
            if row["revision"] != previous["revision"] + 1:
                report(f"{label} does not directly follow revision {previous['revision']}")
            if row["recorded_at"] < previous["recorded_at"]:
                report(f"{label} was recorded before revision {previous['revision']}")
            if row["retracted"] and previous["retracted"]:
                report(f"{label} retracts an observation that is already retracted")
        previous = row
        if last_recorded is not None and row["recorded_at"] > last_recorded:
            report(f"{label} was recorded after the ledger clock watermark")
        if row["restored_from"] is not None and active.get(row["restored_from"]) is not True:
            report(f"{label} restores revision {row['restored_from']}, which is not an earlier active revision")
        active[row["revision"]] = not row["retracted"]
        try:
            evidence = _decode(row).evidence
            canonical = validated_evidence(evidence) == evidence
        except (KeyError, TypeError, ValueError, RecursionError):
            report(f"{label} payload is not valid evidence")
            continue
        if not canonical:
            report(f"{label} payload is not in validated form")
        if (evidence.id, evidence.observed_at, evidence.embedding_space) != (
                row["id"], row["observed_at"], row["embedding_space"]):
            report(f"{label} index columns disagree with its payload")
        words = [] if row["retracted"] else tokens(" ".join((evidence.text, evidence.subject, evidence.variable)))
        if row["token_count"] != len(words):
            report(f"{label} token count disagrees with its payload")
        if row["indexed_body"] != (None if row["retracted"] else " ".join(words)):
            report(f"{label} search index entry disagrees with its payload")
        if evidence.embedding is not None:
            used_spaces.add(evidence.embedding_space)
            if dimensions.get(evidence.embedding_space) != len(evidence.embedding):
                report(f"{label} embedding length disagrees with its space")
    orphaned = connection.execute(
        "SELECT count(*) FROM evidence_fts WHERE rowid NOT IN "
        "(SELECT row_id FROM evidence_revision WHERE retracted = 0)"
    ).fetchone()[0]
    if orphaned:
        report(f"search index entries without an active revision: {orphaned}")
    for space in sorted(set(dimensions) - used_spaces, key=repr):
        report(f"embedding space {space!r} is registered but has no stored vectors")


class MemoryStore:
    """A SQLite evidence file with optimistic, append-only revision updates."""

    def __init__(self, path: str | Path, *, clock: Callable[[], datetime] | None = None,
                 read_only: bool = False) -> None:
        self.path = Path(path).resolve()
        self._clock = clock if clock is not None else lambda: datetime.now(timezone.utc)
        self._read_only = read_only
        if read_only and not self.path.is_file():
            raise FileNotFoundError(self.path)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        path = self.path.as_uri() + ("?mode=ro" if self._read_only else "?mode=rwc")
        connection = sqlite3.connect(path, uri=True, isolation_level=None, timeout=5.0)
        try:
            _harden(connection)
        except BaseException:
            connection.close()
            raise
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if write and self._read_only:
            raise PermissionError("the evidence store is read-only")
        with closing(self._connect()) as connection:
            if write:
                connection.execute("PRAGMA secure_delete = ON")
                connection.execute("PRAGMA synchronous = FULL")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def _initialize(self) -> None:
        with self._transaction(write=not self._read_only) as connection:
            app_id = connection.execute("PRAGMA application_id").fetchone()[0]
            schema_version = connection.execute("PRAGMA user_version").fetchone()[0]
            if app_id == APPLICATION_ID and schema_version in (SCHEMA_VERSION, CHAIN_SCHEMA_VERSION):
                _verify_schema(connection, schema_version)
                return
            if app_id == APPLICATION_ID and schema_version == 1:
                if self._read_only:
                    raise ValidationError("open the evidence store for writing once to upgrade its schema")
                _verify_schema(connection, 1)
                self._upgrade_v1(connection)
                return
            if (self._read_only or app_id != 0 or schema_version != 0 or
                    connection.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()):
                raise ValidationError("file is not an initialized UCDE evidence store with a supported schema")
            for statement in SCHEMA:
                connection.execute(statement)
            if sqlite3.sqlite_version_info >= (3, 42):
                connection.execute("INSERT INTO evidence_fts(evidence_fts, rank) VALUES('secure-delete', 1)")
            connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @staticmethod
    def _upgrade_v1(connection: sqlite3.Connection) -> None:
        connection.execute(STATE_SCHEMA)
        latest, highest = connection.execute(
            "SELECT MAX(recorded_at), MAX(revision) FROM evidence_revision"
        ).fetchone()
        connection.execute("INSERT INTO ledger_state VALUES (1, ?, ?, ?)",
                           (latest or "", latest or "", str(highest + 1 if highest is not None else 1)))
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _now(self) -> str:
        return timestamp(self._clock(), "recording clock")

    def recording_watermark(self) -> str:
        """Return when the latest write was recorded, or the empty-ledger baseline.

        Every later write records strictly after this time (``_reserve_commit`` enforces it), so a
        search pinned to it sees everything recorded so far and nothing recorded later. A stored value
        that is missing or not normalized UTC raises ValidationError, as in checkpoint and enable_chain.
        """
        with self._transaction() as connection:
            state = connection.execute("SELECT last_recorded FROM ledger_state WHERE singleton = 1").fetchone()
        if state is None or not isinstance(state[0], str):
            raise ValidationError("the ledger recording watermark is missing or malformed")
        watermark: str = state[0] or EMPTY_BASELINE_TIME
        if timestamp(watermark, "ledger recording watermark") != watermark:
            raise ValidationError("ledger recording watermark must use normalized UTC")
        return watermark

    @staticmethod
    def _chain_enabled(connection: sqlite3.Connection) -> bool:
        return connection.execute("PRAGMA user_version").fetchone()[0] == CHAIN_SCHEMA_VERSION

    @staticmethod
    def _latest(connection: sqlite3.Connection, id: str, expected_revision: int) -> Revision | None:
        checked_text(id, "id")
        bounded_integer(expected_revision, "expected_revision", 0, MAX_REVISION)
        row = connection.execute(
            "SELECT * FROM evidence_revision WHERE id = ? ORDER BY revision DESC LIMIT 1", (id,)
        ).fetchone()
        actual = row["revision"] if row is not None else 0
        if actual != expected_revision:
            raise ConflictError(f"expected revision {expected_revision}, found {actual}")
        return _decode(row) if row is not None else None

    @staticmethod
    def _check_dimension(connection: sqlite3.Connection, space: str | None,
                         vector: Sequence[float], known_at: str | None = None) -> None:
        query = "SELECT dimension FROM embedding_dimension WHERE space = ?"
        if known_at is None:
            row = connection.execute(query, (space,)).fetchone()
        else:
            row = connection.execute(query + " AND EXISTS (SELECT 1 FROM evidence_revision "
                                     "WHERE embedding_space = ? AND recorded_at <= ?)",
                                     (space, space, known_at)).fetchone()
        if row is not None and row[0] != len(vector):
            raise ValidationError("embedding dimension does not match its space")

    def _reserve_commit(self, connection: sqlite3.Connection) -> tuple[str, int]:
        last_clock, last_recorded, revision_floor = connection.execute(
            "SELECT last_clock, last_recorded, revision_floor FROM ledger_state WHERE singleton = 1"
        ).fetchone()
        if not last_recorded and self._chain_enabled(connection):
            last_recorded = EMPTY_BASELINE_TIME
        wall_time = self._now()
        if wall_time < last_clock:
            raise ConflictError("recording clock precedes the last committed write")
        recorded = wall_time
        if wall_time <= last_recorded:
            try:
                recorded = timestamp(datetime.fromisoformat(last_recorded) + timedelta(microseconds=1), "recorded_at")
            except OverflowError as error:
                raise ConflictError("recording clock has reached its maximum value") from error
        connection.execute("UPDATE ledger_state SET last_clock = ?, last_recorded = ? WHERE singleton = 1",
                           (wall_time, recorded))
        return recorded, int(revision_floor)

    def _append(self, connection: sqlite3.Connection, evidence: Evidence, previous: Revision | None,
                recorded: str, revision_floor: int, *, retracted: bool = False,
                restored_from: int | None = None) -> tuple[Revision, int]:
        number = previous.revision + 1 if previous else revision_floor
        bounded_integer(number, "new revision", 1, MAX_REVISION)
        if evidence.embedding is not None:
            self._check_dimension(connection, evidence.embedding_space, evidence.embedding)
            connection.execute("INSERT OR IGNORE INTO embedding_dimension VALUES (?, ?)",
                               (evidence.embedding_space, len(evidence.embedding)))
        payload = json.dumps(asdict(evidence), allow_nan=False, ensure_ascii=False, sort_keys=True)
        words = tokens(" ".join((evidence.text, evidence.subject, evidence.variable))) if not retracted else []
        cursor = connection.execute(
            """INSERT INTO evidence_revision (id, revision, recorded_at, observed_at, retracted,
                       restored_from, payload, token_count, embedding_space) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (evidence.id, number, recorded, evidence.observed_at, retracted, restored_from, payload,
             len(words), evidence.embedding_space),
        )
        row_id = cursor.lastrowid
        if row_id is None:
            raise sqlite3.DatabaseError("revision insert did not return a row ID")
        if not retracted:
            connection.execute("INSERT INTO evidence_fts(rowid, body) VALUES (?, ?)",
                               (row_id, " ".join(words)))
        return Revision(evidence, number, recorded, retracted, restored_from), row_id

    def put(self, evidence: Evidence, *, expected_revision: int = 0) -> Revision:
        return self.apply_batch((EvidenceWrite(evidence, expected_revision),))[0]

    def apply_batch(self, changes: Iterable[EvidenceWrite | EvidenceRetraction]) -> tuple[Revision, ...]:
        """Commit one revision per ID atomically at a shared recording timestamp."""
        pending: dict[str, EvidenceWrite | EvidenceRetraction] = {}
        for change in changes:
            if isinstance(change, EvidenceWrite):
                change = replace(change, evidence=validated_evidence(change.evidence))
                identifier = change.evidence.id
            elif isinstance(change, EvidenceRetraction):
                identifier = checked_text(change.id, "id")
            else:
                raise ValidationError("a batch accepts only evidence writes and retractions")
            if identifier in pending:
                raise ValidationError(f"duplicate evidence ID in batch: {identifier}")
            pending[identifier] = change
        if not pending:
            return ()

        with self._transaction(write=True) as connection:
            resolved: list[tuple[Evidence, Revision | None, bool]] = []
            for identifier, change in pending.items():
                previous = self._latest(connection, identifier, change.expected_revision)
                if isinstance(change, EvidenceWrite):
                    resolved.append((change.evidence, previous, False))
                else:
                    if previous is None or previous.retracted:
                        raise ConflictError("retraction requires an active observation")
                    value = validated_evidence(replace(previous.evidence, source=change.source, locator=change.locator,
                                                       source_sha256=change.source_sha256))
                    resolved.append((value, previous, True))
            recorded, revision_floor = self._reserve_commit(connection)
            appended = [
                self._append(connection, value, previous, recorded, revision_floor, retracted=retracted)
                for value, previous, retracted in resolved
            ]
            if self._chain_enabled(connection):
                record_revisions(connection, recorded, [row_id for _, row_id in appended])
            return tuple(revision for revision, _ in appended)

    def get(self, id: str, *, known_at: datetime | str | None = None) -> Revision | None:
        """Look up the active revision by ID at a recording cutoff."""
        checked_text(id, "id")
        cutoff = timestamp(known_at, "known_at") if known_at is not None else None
        with self._transaction() as connection:
            if cutoff is None:
                row = connection.execute("SELECT * FROM evidence_revision WHERE id = ? ORDER BY revision DESC LIMIT 1",
                                         (id,)).fetchone()
            else:
                row = connection.execute("""SELECT * FROM evidence_revision WHERE id = ? AND recorded_at <= ?
                                         ORDER BY recorded_at DESC, revision DESC LIMIT 1""", (id, cutoff)).fetchone()
            return _decode(row) if row is not None and not row["retracted"] else None

    def history(self, id: str, *, after_revision: int = 0, limit: int | None = None) -> tuple[Revision, ...]:
        checked_text(id, "id")
        bounded_integer(after_revision, "after_revision", 0, MAX_REVISION)
        size = -1 if limit is None else bounded_integer(limit, "limit", 1, 1000)
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT * FROM evidence_revision WHERE id = ? AND revision > ? ORDER BY revision LIMIT ?",
                (id, after_revision, size),
            )
            return tuple(_decode(row) for row in rows)

    def retract(self, id: str, *, expected_revision: int, source: str, locator: str) -> Revision:
        return self.apply_batch((EvidenceRetraction(id, expected_revision, source, locator),))[0]

    def restore(self, id: str, revision: int, *, expected_revision: int, source: str, locator: str) -> Revision:
        bounded_integer(revision, "revision", 1, MAX_REVISION)
        with self._transaction(write=True) as connection:
            previous = self._latest(connection, id, expected_revision)
            row = connection.execute("SELECT * FROM evidence_revision WHERE id = ? AND revision = ? AND retracted = 0",
                                     (id, revision)).fetchone()
            if row is None:
                raise ConflictError("restoration requires a retained, active revision")
            value = validated_evidence(replace(_decode(row).evidence, source=source, locator=locator,
                                               source_sha256=None))
            recorded, revision_floor = self._reserve_commit(connection)
            restored, row_id = self._append(connection, value, previous, recorded, revision_floor, restored_from=revision)
            if self._chain_enabled(connection):
                record_revisions(connection, recorded, (row_id,))
            return restored

    def purge(self, id: str, *, expected_revision: int) -> bool:
        with self._transaction(write=True) as connection:
            previous = self._latest(connection, id, expected_revision)
            if previous is None:
                return False
            if self._chain_enabled(connection):
                recorded, _ = self._reserve_commit(connection)
                record_purge(connection, recorded, id)
            connection.execute("DELETE FROM evidence_fts WHERE rowid IN (SELECT row_id FROM evidence_revision WHERE id = ?)",
                               (id,))
            connection.execute("DELETE FROM evidence_revision WHERE id = ?", (id,))
            connection.execute("""DELETE FROM embedding_dimension WHERE NOT EXISTS (
                SELECT 1 FROM evidence_revision WHERE embedding_space = embedding_dimension.space
            )""")
            floor = int(connection.execute("SELECT revision_floor FROM ledger_state WHERE singleton = 1").fetchone()[0])
            connection.execute("UPDATE ledger_state SET revision_floor = ? WHERE singleton = 1",
                               (str(max(floor, previous.revision + 1)),))
            return True

    def enable_chain(self) -> LedgerHead:
        """Opt this ledger into schema 3 in one audited write transaction."""
        with self._transaction(write=True) as connection:
            outcome = self._verify(connection, max_problems=1, expected_head=None)
            if not outcome.ok:
                raise ValidationError(f"ledger must pass verification before enabling the chain: {outcome.problems[0]}")
            if self._chain_enabled(connection):
                return load_head(connection)
            watermark = connection.execute("SELECT last_recorded FROM ledger_state WHERE singleton = 1").fetchone()[0]
            recorded = watermark or EMPTY_BASELINE_TIME
            if timestamp(recorded, "ledger recording watermark") != recorded:
                raise ValidationError("ledger recording watermark must use normalized UTC")
            head = initialize_chain(connection, recorded)
            problems: list[str] = []
            audit_chain(connection, problems.append, expected_head=head)
            if problems:
                raise ValidationError(f"ledger baseline did not verify: {problems[0]}")
            connection.execute(f"PRAGMA user_version = {CHAIN_SCHEMA_VERSION}")
            return head

    def chain_head(self) -> LedgerHead:
        """Return the current head of an enabled chain."""
        with self._transaction() as connection:
            if not self._chain_enabled(connection):
                raise ValidationError("ledger chain requires schema 3")
            return load_head(connection)

    def verify(self, *, max_problems: int = 100, expected_head: LedgerHead | None = None) -> VerificationReport:
        """Audit the file and optionally verify its chain against a trusted prefix."""
        bounded_integer(max_problems, "max_problems", 1, 10000)
        expected = checked_head(expected_head) if expected_head is not None else None
        with self._transaction() as connection:
            return self._verify(connection, max_problems=max_problems, expected_head=expected)

    @staticmethod
    def _verify(
        connection: sqlite3.Connection, *, max_problems: int, expected_head: LedgerHead | None,
    ) -> VerificationReport:
        problems: list[str] = []
        found = 0

        def report(message: str) -> None:
            nonlocal found
            found += 1
            if len(problems) < max_problems:
                problems.append(message)

        revisions = observations = 0
        try:
            # Since SQLite 3.44 this also checks each FTS5 index against its stored content.
            for (message,) in connection.execute(f"PRAGMA integrity_check({max_problems})"):
                if message != "ok":
                    report(f"SQLite integrity check: {message}")
            revisions, observations = connection.execute(
                "SELECT count(*), count(DISTINCT id) FROM evidence_revision"
            ).fetchone()
            _audit_ledger(connection, report)
            if MemoryStore._chain_enabled(connection):
                audit_chain(connection, report, expected_head=expected_head)
            elif expected_head is not None:
                report("a trusted chain head requires a schema 3 ledger")
        except sqlite3.DatabaseError as error:
            report(f"the ledger could not be read: {error}")
        return VerificationReport(found == 0, observations, revisions, found, tuple(problems))

    def checkpoint(
        self, *, known_at: datetime | str | None = None, expected_sha256: str | None = None,
    ) -> LedgerCheckpoint:
        """Fingerprint all retained revisions through an inclusive recording cutoff."""
        expected = None
        if expected_sha256 is not None:
            if known_at is None:
                raise ValidationError("known_at is required when comparing a checkpoint")
            expected = checked_sha256(expected_sha256, "expected_sha256")
        return self._checkpoint(known_at, expected)

    def export_archive(
        self, destination: str | Path, *, known_at: datetime | str | None = None,
    ) -> LedgerCheckpoint:
        """Write the checkpoint's revision stream to a new binary UTF-8 file."""
        path = Path(destination)
        output = path.open("xb")
        try:
            with output:
                return self._checkpoint(known_at, None, output)
        except BaseException:
            with suppress(OSError):
                path.unlink()
            raise

    def _checkpoint(
        self, known_at: datetime | str | None, expected: str | None, output: BinaryIO | None = None,
    ) -> LedgerCheckpoint:
        digest = sha256()

        def append(values: tuple[object, ...]) -> None:
            frame = checkpoint_line(values)
            if output is not None:
                if len(frame) > MAX_ARCHIVE_LINE_BYTES:
                    raise ValidationError("an archive frame exceeds the size limit")
                output.write(frame)
            digest.update(frame)

        observations = revisions = 0
        previous_id = None
        with self._transaction() as connection:
            if known_at is None:
                state = connection.execute("SELECT last_recorded FROM ledger_state WHERE singleton = 1").fetchone()
                if state is None or not isinstance(state["last_recorded"], str):
                    raise ValidationError("the ledger recording watermark is missing or malformed")
                watermark = state["last_recorded"]
                cutoff = timestamp(watermark, "ledger recording watermark") if watermark else self._now()
            else:
                cutoff = timestamp(known_at, "known_at")
            append((CHECKPOINT_FORMAT, cutoff))
            rows = connection.execute("""
                SELECT id, revision, recorded_at, observed_at, retracted, restored_from, payload,
                       token_count, embedding_space
                FROM evidence_revision WHERE recorded_at <= ?
                ORDER BY id COLLATE BINARY, revision
            """, (cutoff,))
            for row in rows:
                append(tuple(row))
                revisions += 1
                if row["id"] != previous_id:
                    observations += 1
                    previous_id = row["id"]
        value = digest.hexdigest()
        return LedgerCheckpoint(CHECKPOINT_FORMAT, cutoff, observations, revisions, value,
                                compare_digest(expected, value) if expected is not None else None)

    @staticmethod
    def _lexical(connection: sqlite3.Connection, snapshot: str, params: list[str], terms: list[str],
                 budget: int, nearest_to: datetime | None = None) -> dict[int, Candidate]:
        if not terms:
            return {}
        match = " OR ".join(f'"{term}"' for term in terms)
        documents, average = connection.execute(snapshot + "SELECT count(*), avg(token_count) FROM eligible",
                                                params).fetchone()
        if not average:
            return {}
        rows = connection.execute(snapshot + """
            SELECT eligible.row_id, eligible.observed_at, eligible.id, evidence_fts.body
            FROM evidence_fts JOIN eligible ON eligible.row_id = evidence_fts.rowid
            WHERE evidence_fts MATCH ?
        """, [*params, match])
        query_terms = set(terms)
        frequencies: Counter[str] = Counter()
        matches = []
        for row_id, date, id, body in rows:
            words = body.split()
            counts = Counter(word for word in words if word in query_terms)
            frequencies.update(counts.keys())
            matches.append((row_id, date, id, len(words), counts))

        def key(item: tuple) -> tuple:
            _, date, id, length, counts = item
            observed = datetime.fromisoformat(date)
            return (-bm25(counts, length, average, documents, frequencies), -observed.toordinal(),
                    -observed.hour, -observed.minute, -observed.second, -observed.microsecond, id)

        selected: Iterator[tuple[int, tuple]]
        if nearest_to is None:
            selected = enumerate(nsmallest(budget, matches, key=key), 1)
        else:
            lexical_order = enumerate(sorted(matches, key=key), 1)
            closest = nsmallest(budget, lexical_order,
                                key=lambda item: (date_distance(item[1][1], nearest_to), item[0]))
            selected = iter(closest)
        chosen = {item[0]: index for index, item in selected}
        revisions = _revisions(connection, list(chosen))
        return {row_id: Candidate(revisions[row_id], lexical_rank=index) for row_id, index in chosen.items()}

    @staticmethod
    def _dense(connection: sqlite3.Connection, snapshot: str, params: list[str], vector: tuple[float, ...],
               space: str, budget: int, scan_budget: int,
               nearest_to: datetime | None = None) -> tuple[list[tuple[float, int, Revision]], bool]:
        query = unit_vector(vector)
        rows = connection.execute(snapshot + """
            SELECT * FROM eligible WHERE embedding_space = ? ORDER BY observed_at DESC, id ASC LIMIT ?
        """, [*params, space, scan_budget + 1])
        truncated = False

        def positive_matches() -> Iterator[tuple[float, int, int, Revision]]:
            nonlocal truncated
            for index, row in enumerate(rows):
                if index == scan_budget:
                    truncated = True
                    break
                revision = _decode(row)
                embedding = revision.evidence.embedding
                if embedding is None:
                    raise ValidationError("inconsistent embedding data in the evidence store")
                dense = unit_vector(embedding)
                similarity = min(1.0, fsum(left * right for left, right in zip(query, dense, strict=True)))
                if similarity > 0:
                    yield similarity, index, row["row_id"], revision

        if nearest_to is None:
            top = nsmallest(budget, positive_matches(), key=lambda match: (-match[0], match[1]))
        else:
            top = nsmallest(budget, positive_matches(), key=lambda match: (
                date_distance(match[3].evidence.observed_at, nearest_to), -match[0], match[1],
            ))
        return [(similarity, row_id, revision) for similarity, _, row_id, revision in top], truncated

    @staticmethod
    def _browse(connection: sqlite3.Connection, snapshot: str, params: list[str], budget: int,
                nearest_to: datetime | None) -> dict[int, Candidate]:
        if nearest_to is None:
            rows = connection.execute(snapshot + """
                SELECT * FROM eligible ORDER BY observed_at DESC, id ASC LIMIT ?
            """, [*params, budget])
            return {row["row_id"]: Candidate(_decode(row)) for row in rows}
        dates = connection.execute(snapshot + """
            SELECT row_id, observed_at FROM eligible ORDER BY observed_at DESC, id ASC
        """, params)
        chosen = [row[0] for row in nsmallest(budget, dates, key=lambda row: date_distance(row[1], nearest_to))]
        return {row_id: Candidate(revision) for row_id, revision in _revisions(connection, chosen).items()}

    def search(self, query: str, *, context: dict[str, str] | None = None, subject: str | None = None,
               variable: str | None = None, method: str | None = None, scale: str | None = None,
               known_at: datetime | str | None = None, observed_after: datetime | str | None = None,
               observed_before: datetime | str | None = None,
               target_at: datetime | str | None = None, limit: int = 10, candidate_limit: int = 200,
               vector_scan_limit: int = 5000, strategy: str = "adaptive", embedding: list[float] | tuple[float, ...] | None = None,
               embedding_space: str | None = None) -> SearchResult:
        if query != "":
            checked_text(query, "query", 4096)
        if not isinstance(strategy, str) or strategy not in STRATEGIES:
            raise ValidationError("unknown search strategy")
        bounded_integer(limit, "limit", 1, 200)
        bounded_integer(candidate_limit, "candidate_limit", 1, 1000)
        bounded_integer(vector_scan_limit, "vector_scan_limit", 1, 100000)
        terms = list(dict.fromkeys(tokens(query)))[:64]
        vector = checked_vector(embedding, embedding_space)
        target = timestamp(target_at, "target_at") if target_at is not None else None
        if strategy == "nearest" and target is None:
            raise ValidationError("nearest search requires target_at")
        nearest_to = datetime.fromisoformat(target) if strategy == "nearest" and target is not None else None
        selectors = []
        snapshot = SNAPSHOT
        lower_bound = timestamp(observed_after, "observed_after") if observed_after is not None else None
        if lower_bound is not None:
            snapshot += " AND r.observed_at >= ?"
            selectors.append(lower_bound)
        for name, value in (("subject", subject), ("variable", variable), ("method", method), ("scale", scale)):
            if value is not None:
                snapshot += f" AND json_extract(r.payload, '$.{name}') = ?"
                selectors.append(checked_text(value, name))
        for key, value in checked_context(context if context is not None else {}).items():
            snapshot += " AND EXISTS (SELECT 1 FROM json_each(r.payload, '$.context') WHERE key = ? AND value = ?)"
            selectors.extend((key, value))
        snapshot += ")"
        with self._transaction() as connection:
            if known_at is None:
                last = connection.execute("SELECT last_recorded FROM ledger_state WHERE singleton = 1").fetchone()[0]
                known = max(self._now(), last)
            else:
                known = timestamp(known_at, "known_at")
            observed = timestamp(observed_before, "observed_before") if observed_before is not None else known
            if observed_before is not None and lower_bound is not None and lower_bound > observed:
                raise ValidationError("observed_after must be at or before observed_before")
            params = [known, observed, *selectors]
            candidates = self._lexical(connection, snapshot, params, terms, candidate_limit, nearest_to)
            lexical_count = len(candidates)
            dense_count = 0
            truncated = False
            if vector is not None and embedding_space is not None:
                self._check_dimension(connection, embedding_space, vector, known)
                dense, truncated = self._dense(connection, snapshot, params, vector, embedding_space,
                                               candidate_limit, vector_scan_limit, nearest_to)
                dense_count = len(dense)
                for similarity, row_id, revision in dense:
                    candidates.setdefault(row_id, Candidate(revision)).dense_similarity = similarity
            if not query and not candidates:
                candidates = self._browse(connection, snapshot, params, candidate_limit, nearest_to)
            hits = rank(list(candidates.values()), strategy, observed, target)[:limit]
            return SearchResult(tuple(hits), lexical_count, dense_count, truncated)
