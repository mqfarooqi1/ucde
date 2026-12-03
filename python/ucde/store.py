"""Transactional, model-independent evidence memory on SQLite."""

from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from heapq import nsmallest
import json
from math import fsum
from pathlib import Path
import sqlite3

from .model import (
    ConflictError, Evidence, Revision, SearchResult, ValidationError, bounded_integer, checked_context,
    checked_text, checked_vector, timestamp, unit_vector, validated_evidence,
)
from .ranking import Candidate, STRATEGIES, bm25, rank, tokens


APPLICATION_ID = 0x55434445
SCHEMA_VERSION = 2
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
            if app_id == APPLICATION_ID and schema_version == SCHEMA_VERSION:
                return
            if app_id == APPLICATION_ID and schema_version == 1:
                if self._read_only:
                    raise ValidationError("open the evidence store for writing once to upgrade its schema")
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

    def _append(self, connection: sqlite3.Connection, evidence: Evidence, previous: Revision | None,
                *, retracted: bool = False, restored_from: int | None = None) -> Revision:
        last_clock, last_recorded, revision_floor = connection.execute(
            "SELECT last_clock, last_recorded, revision_floor FROM ledger_state WHERE singleton = 1"
        ).fetchone()
        wall_time = self._now()
        if wall_time < last_clock:
            raise ConflictError("recording clock precedes the last committed write")
        recorded = wall_time
        if wall_time <= last_recorded:
            try:
                recorded = timestamp(datetime.fromisoformat(last_recorded) + timedelta(microseconds=1), "recorded_at")
            except OverflowError as error:
                raise ConflictError("recording clock has reached its maximum value") from error
        number = previous.revision + 1 if previous else int(revision_floor)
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
        if not retracted:
            connection.execute("INSERT INTO evidence_fts(rowid, body) VALUES (?, ?)",
                               (cursor.lastrowid, " ".join(words)))
        connection.execute("UPDATE ledger_state SET last_clock = ?, last_recorded = ? WHERE singleton = 1",
                           (wall_time, recorded))
        return Revision(evidence, number, recorded, retracted, restored_from)

    def put(self, evidence: Evidence, *, expected_revision: int = 0) -> Revision:
        value = validated_evidence(evidence)
        with self._transaction(write=True) as connection:
            previous = self._latest(connection, value.id, expected_revision)
            return self._append(connection, value, previous)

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
        with self._transaction(write=True) as connection:
            previous = self._latest(connection, id, expected_revision)
            if previous is None or previous.retracted:
                raise ConflictError("retraction requires an active observation")
            value = validated_evidence(replace(previous.evidence, source=source, locator=locator, source_sha256=None))
            return self._append(connection, value, previous, retracted=True)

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
            return self._append(connection, value, previous, restored_from=revision)

    def purge(self, id: str, *, expected_revision: int) -> bool:
        with self._transaction(write=True) as connection:
            previous = self._latest(connection, id, expected_revision)
            if previous is None:
                return False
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

    @staticmethod
    def _lexical(connection: sqlite3.Connection, snapshot: str, params: list[str], terms: list[str],
                 budget: int) -> dict[int, Candidate]:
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

        chosen = [item[0] for item in nsmallest(budget, matches, key=key)]
        selected = connection.execute("SELECT * FROM evidence_revision WHERE row_id IN (SELECT value FROM json_each(?))",
                                      (json.dumps(chosen),))
        revisions = {row["row_id"]: _decode(row) for row in selected}
        return {row_id: Candidate(revisions[row_id], lexical_rank=index) for index, row_id in enumerate(chosen, 1)}

    @staticmethod
    def _dense(connection: sqlite3.Connection, snapshot: str, params: list[str], vector: tuple[float, ...],
               space: str, budget: int, scan_budget: int) -> tuple[list[tuple[float, int, Revision]], bool]:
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

        top = nsmallest(budget, positive_matches(), key=lambda match: (-match[0], match[1]))
        return [(similarity, row_id, revision) for similarity, _, row_id, revision in top], truncated

    def search(self, query: str, *, context: dict[str, str] | None = None, subject: str | None = None,
               variable: str | None = None, method: str | None = None, scale: str | None = None,
               known_at: datetime | str | None = None, observed_before: datetime | str | None = None,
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
        selectors = []
        snapshot = SNAPSHOT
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
            params = [known, observed, *selectors]
            candidates = self._lexical(connection, snapshot, params, terms, candidate_limit)
            lexical_count = len(candidates)
            dense_count = 0
            truncated = False
            if vector is not None and embedding_space is not None:
                self._check_dimension(connection, embedding_space, vector, known)
                dense, truncated = self._dense(connection, snapshot, params, vector, embedding_space,
                                               candidate_limit, vector_scan_limit)
                dense_count = len(dense)
                for similarity, row_id, revision in dense:
                    candidates.setdefault(row_id, Candidate(revision)).dense_similarity = similarity
            if not query and not candidates:
                rows = connection.execute(snapshot + """
                    SELECT * FROM eligible ORDER BY observed_at DESC, id ASC LIMIT ?
                """, [*params, candidate_limit])
                candidates = {row["row_id"]: Candidate(_decode(row)) for row in rows}
            hits = rank(list(candidates.values()), strategy, observed, target)[:limit]
            return SearchResult(tuple(hits), lexical_count, dense_count, truncated)
