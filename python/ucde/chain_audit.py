"""Read-only verification of schema 3 commit and revision commitments."""

from collections.abc import Callable, Iterable, Iterator
from hmac import compare_digest
from itertools import chain, groupby
import sqlite3

from .chain import GENESIS_HEAD, REVISION_COLUMNS, checked_head, commit_hash, leaf_hash, load_head
from .model import LedgerHead, ValidationError, bounded_integer, checked_sha256, timestamp


_MAX_SQLITE_INTEGER = 2**63 - 1


def _normalized_time(value: object, name: str) -> str:
    if not isinstance(value, str) or timestamp(value, name) != value:
        raise ValidationError(f"{name} must be a normalized UTC timestamp")
    return value


def _stored_digest(value: object, name: str) -> str:
    normalized = checked_sha256(value, name)
    if normalized != value:
        raise ValidationError(f"{name} must be lowercase")
    return normalized


def _audit_links(connection: sqlite3.Connection, report: Callable[[str], None]) -> None:
    for message, query in (
        ("duplicate commit sequences", """
            SELECT count(*) FROM (
                SELECT sequence FROM chain_commit GROUP BY sequence HAVING count(*) > 1
            )
        """),
        ("members without a commit", """
            SELECT count(*) FROM chain_member AS m
            LEFT JOIN chain_commit AS c ON c.sequence = m.sequence
            WHERE c.sequence IS NULL
        """),
        ("revision links without a retained leaf and evidence row", """
            SELECT count(*) FROM chain_link AS l
            LEFT JOIN chain_member AS m ON m.sequence = l.sequence AND m.ordinal = l.ordinal
            LEFT JOIN chain_commit AS c ON c.sequence = l.sequence
            LEFT JOIN evidence_revision AS r ON r.row_id = l.row_id
            WHERE r.row_id IS NULL OR m.leaf_sha256 IS NULL
               OR c.sequence IS NULL OR c.operation NOT IN ('baseline', 'write')
        """),
        ("retained revisions missing a chain link", """
            SELECT count(*) FROM evidence_revision AS r
            LEFT JOIN chain_link AS l ON l.row_id = r.row_id
            WHERE l.row_id IS NULL
        """),
        ("evidence rows with duplicate chain links", """
            SELECT count(*) FROM (
                SELECT row_id FROM chain_link GROUP BY row_id HAVING count(*) > 1
            )
        """),
    ):
        count = connection.execute(query).fetchone()[0]
        if count:
            report(f"chain has {count} {message}")


def _check_leaf(
    row: sqlite3.Row, operation: str, recorded_at: str, prefix: str, report: Callable[[str], None],
) -> str:
    leaf = _stored_digest(row["leaf_sha256"], "revision commitment")
    if row["target_sequence"] is not None or row["target_ordinal"] is not None:
        raise ValidationError("revision commitment contains a purge coordinate")
    if row["evidence_row_id"] is not None:
        evidence_time = _normalized_time(row["recorded_at"], "revision recording time")
        if evidence_time > recorded_at or (operation == "write" and evidence_time != recorded_at):
            report(f"{prefix}: revision recording time disagrees with its chain commit")
        nonce = _stored_digest(row["nonce"], "revision nonce")
        try:
            digest = leaf_hash(nonce, tuple(row[column] for column in REVISION_COLUMNS))
        except (TypeError, ValueError, RecursionError) as error:
            raise ValidationError("retained evidence cannot be encoded as a revision commitment") from error
        if not compare_digest(leaf, digest):
            report(f"{prefix}: revision commitment does not match retained evidence")
    return leaf


def _members(
    rows: Iterable[sqlite3.Row], sequence: int, recorded_at: str, operation: str,
    missing: set[tuple[int, int]], purged: set[tuple[int, int]], report: Callable[[str], None],
) -> Iterator[str | tuple[int, int]]:
    has_members = False
    for position, row in enumerate(rows, 1):
        if row["member_sequence"] is None:
            continue
        has_members = True
        prefix = f"chain commit {sequence} member {position}"
        try:
            ordinal = bounded_integer(row["ordinal"], "member ordinal", 1, _MAX_SQLITE_INTEGER)
            if ordinal != position:
                report(f"{prefix} is out of ordinal order")
            if operation == "purge":
                if row["leaf_sha256"] is not None:
                    raise ValidationError("purge member contains a revision commitment")
                coordinate = (
                    bounded_integer(row["target_sequence"], "purge target sequence", 1, sequence - 1),
                    bounded_integer(row["target_ordinal"], "purge target ordinal", 1, _MAX_SQLITE_INTEGER),
                )
                if coordinate in purged:
                    report(f"{prefix} repeats a purge target")
                elif coordinate not in missing:
                    report(f"{prefix} is a purge of an unknown or still retained revision")
                else:
                    missing.remove(coordinate)
                    purged.add(coordinate)
                yield coordinate
            else:
                leaf = _check_leaf(row, operation, recorded_at, prefix, report)
                if row["evidence_row_id"] is None:
                    missing.add((sequence, ordinal))
                yield leaf
        except ValidationError as error:
            report(f"{prefix}: {error}")
    if not has_members and operation != "baseline":
        report(f"chain commit {sequence} {operation} has no members")


def audit_chain(
    connection: sqlite3.Connection, report: Callable[[str], None], expected_head: LedgerHead | None = None,
) -> None:
    """Check the full internal chain and, optionally, an independently saved prefix."""
    expected = checked_head(expected_head) if expected_head is not None else None
    try:
        _audit_chain(connection, report, expected)
    except (sqlite3.DatabaseError, ValidationError) as error:
        report(f"chain could not be verified: {error}")


def _audit_chain(
    connection: sqlite3.Connection, report: Callable[[str], None], expected: LedgerHead | None,
) -> None:
    head = load_head(connection)
    if expected is not None and expected.ledger_id != head.ledger_id:
        report("saved chain head has a different ledger identity")
        expected = None

    _audit_links(connection, report)
    missing: set[tuple[int, int]] = set()
    purged: set[tuple[int, int]] = set()
    final_sequence, final_digest = 0, GENESIS_HEAD
    final_time: str | None = None
    anchored_digest = None
    empty_baseline = False
    fields = ", ".join("r." + column for column in REVISION_COLUMNS)
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    rows = cursor.execute(f"""
        SELECT c.sequence AS commit_sequence, c.recorded_at AS commit_time, c.operation,
               c.previous_head, c.sha256 AS commit_digest,
               m.sequence AS member_sequence, m.ordinal, m.leaf_sha256, m.target_sequence, m.target_ordinal,
               l.nonce, r.row_id AS evidence_row_id, {fields}
        FROM chain_commit AS c
        LEFT JOIN chain_member AS m ON m.sequence = c.sequence
        LEFT JOIN chain_link AS l ON l.sequence = m.sequence AND l.ordinal = m.ordinal
        LEFT JOIN evidence_revision AS r ON r.row_id = l.row_id
        ORDER BY c.sequence, m.ordinal
    """)

    for raw_sequence, group in groupby(rows, key=lambda row: row["commit_sequence"]):
        try:
            sequence = bounded_integer(raw_sequence, "commit sequence", 1, _MAX_SQLITE_INTEGER)
        except ValidationError as error:
            report(f"chain {error}")
            continue
        members = iter(group)
        first = next(members)
        if sequence != final_sequence + 1:
            report(f"chain commit {sequence} is out of sequence")
        final_sequence = sequence
        try:
            recorded_at = _normalized_time(first["commit_time"], "commit recording time")
            if final_time is not None and recorded_at <= final_time:
                report(f"chain commit {sequence} does not advance recording time")
            final_time = recorded_at
            operation = first["operation"]
            if operation not in (("baseline",) if sequence == 1 else ("write", "purge")):
                raise ValidationError("commit operation is not valid at this sequence")
            empty_baseline = sequence == 1 and first["member_sequence"] is None
            previous_head = _stored_digest(first["previous_head"], "previous commit digest")
            if not compare_digest(previous_head, final_digest):
                report(f"chain commit {sequence} does not reference the preceding digest")
            final_digest = _stored_digest(first["commit_digest"], "commit digest")
            entries = _members(chain((first,), members), sequence, recorded_at, operation, missing, purged, report)
            digest = commit_hash(head.ledger_id, sequence, recorded_at, operation, previous_head, entries)
            if not compare_digest(digest, final_digest):
                report(f"chain commit {sequence} digest disagrees with its members")
            if expected is not None and sequence == expected.sequence:
                anchored_digest = digest
        except ValidationError as error:
            report(f"chain commit {sequence}: {error}")

    if missing:
        report(f"chain has {len(missing)} missing revisions without a valid purge")
    if (head.sequence, head.sha256) != (final_sequence, final_digest):
        report("chain state head does not match the final commit")
    state = connection.execute("SELECT last_recorded FROM ledger_state WHERE singleton = 1").fetchone()
    watermark = state[0] if state is not None else None
    if watermark != final_time and not (head.sequence == 1 and empty_baseline and watermark == ""):
        report("chain recording time does not match the ledger watermark")
    if expected is not None:
        if expected.sequence > final_sequence:
            report("saved chain head is ahead of this ledger")
        elif anchored_digest is None or not compare_digest(expected.sha256, anchored_digest):
            report("saved chain head does not match the ledger at its sequence")
