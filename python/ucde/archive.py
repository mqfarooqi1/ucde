"""The checkpoint wire format and its standalone, streaming verifier."""

from hashlib import sha256
from hmac import compare_digest
import json
from pathlib import Path
from typing import Any, BinaryIO, NoReturn

from .model import LedgerCheckpoint, ValidationError, bounded_integer, checked_sha256, checked_text, timestamp


CHECKPOINT_FORMAT = "ucde.ledger-checkpoint.v1"
MAX_ARCHIVE_LINE_BYTES = 2 * 1024 * 1024
_MAX_SQLITE_INTEGER = 2**63 - 1


def checkpoint_line(values: tuple[object, ...]) -> bytes:
    try:
        frame = json.dumps(values, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return (frame + "\n").encode("utf-8")
    except (TypeError, ValueError, RecursionError) as error:
        raise ValidationError("ledger has a value that cannot be included in a checkpoint") from error


def _reject_constant(value: str) -> NoReturn:
    raise ValueError(f"invalid JSON constant {value}")


def _read_frame(source: BinaryIO) -> tuple[bytes, list[Any]] | None:
    raw = source.readline(MAX_ARCHIVE_LINE_BYTES + 1)
    if not raw:
        return None
    if len(raw) > MAX_ARCHIVE_LINE_BYTES:
        raise ValidationError("archive frame exceeds the size limit")
    if not raw.endswith(b"\n"):
        raise ValidationError("archive ends in an incomplete frame")
    try:
        values = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError) as error:
        raise ValidationError("archive frame must contain valid UTF-8 JSON") from error
    if not isinstance(values, list) or checkpoint_line(tuple(values)) != raw:
        raise ValidationError("archive frame must be a canonical JSON array")
    return raw, values


def _normalized_timestamp(value: object, name: str) -> str:
    if not isinstance(value, str) or timestamp(value, name) != value:
        raise ValidationError(f"{name} must be a normalized UTC timestamp")
    return value


def _revision_key(values: list[Any], cutoff: str) -> tuple[str, int]:
    if len(values) != 9:
        raise ValidationError("archive revision must contain nine fields")
    identifier, revision, recorded, observed, retracted, restored, payload, tokens, space = values
    identifier = checked_text(identifier, "archive observation ID")
    revision = bounded_integer(revision, "archive revision number", 1, _MAX_SQLITE_INTEGER)
    recorded = _normalized_timestamp(recorded, "archive recording time")
    _normalized_timestamp(observed, "archive observation time")
    if recorded > cutoff:
        raise ValidationError("archive contains a revision recorded after the cutoff")
    bounded_integer(retracted, "archive retraction flag", 0, 1)
    if restored is not None:
        bounded_integer(restored, "archive restoration reference", 1, revision - 1)
    bounded_integer(tokens, "archive token count", 0, _MAX_SQLITE_INTEGER)
    if space is not None:
        checked_text(space, "archive embedding space")
    if not isinstance(payload, str):
        raise ValidationError("archive revision payload must be a JSON object string")
    try:
        decoded = json.loads(payload, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as error:
        raise ValidationError("archive revision payload must be a JSON object string") from error
    if not isinstance(decoded, dict):
        raise ValidationError("archive revision payload must be a JSON object string")
    return identifier, revision


def verify_archive(path: str | Path, *, expected_sha256: str) -> LedgerCheckpoint:
    """Compare a portable archive with an independently saved ledger checkpoint digest."""
    expected = checked_sha256(expected_sha256, "expected_sha256")
    revisions = observations = 0
    previous: tuple[str, int] | None = None
    # SQLite BINARY compares text in the database encoding, which v1 does not store.
    encodings: tuple[str, ...] = ("utf-8", "utf-16-le", "utf-16-be")
    with Path(path).open("rb") as source:
        header = _read_frame(source)
        if header is None or len(header[1]) != 2 or header[1][0] != CHECKPOINT_FORMAT:
            raise ValidationError("archive must start with a supported checkpoint header")
        raw, values = header
        cutoff = _normalized_timestamp(values[1], "archive cutoff")
        digest = sha256(raw)
        while frame := _read_frame(source):
            raw, values = frame
            key = _revision_key(values, cutoff)
            if previous is None or key[0] != previous[0]:
                if previous is not None:
                    encodings = tuple(encoding for encoding in encodings
                                      if previous[0].encode(encoding) < key[0].encode(encoding))
                    if not encodings:
                        raise ValidationError("archive observation IDs are out of SQLite BINARY order")
                observations += 1
            elif key[1] <= previous[1]:
                raise ValidationError("archive revisions are out of order or duplicated")
            revisions += 1
            previous = key
            digest.update(raw)
    actual = digest.hexdigest()
    return LedgerCheckpoint(CHECKPOINT_FORMAT, cutoff, observations, revisions, actual, compare_digest(expected, actual))
