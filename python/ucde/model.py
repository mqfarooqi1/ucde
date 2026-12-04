"""Public evidence values and validation at the storage boundary."""

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from math import hypot, isfinite
import re
from typing import Sequence


class ValidationError(ValueError):
    """An argument does not match the evidence contract."""


class ConflictError(ValueError):
    """The expected revision or recording clock conflicts with the ledger."""


@dataclass(frozen=True, slots=True)
class Evidence:
    id: str
    text: str
    subject: str
    variable: str
    method: str
    scale: str
    observed_at: datetime | str
    source: str
    locator: str
    context: dict[str, str] = field(default_factory=dict)
    confidence: float = 0.5
    importance: float = 0.5
    embedding: Sequence[float] | None = None
    embedding_space: str | None = None
    source_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class EvidenceWrite:
    """Add or replace one evidence record using its expected revision."""

    evidence: Evidence
    expected_revision: int = 0


@dataclass(frozen=True, slots=True)
class EvidenceRetraction:
    """Remove one active record from subsequent snapshots with provenance."""

    id: str
    expected_revision: int
    source: str
    locator: str
    source_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class Revision:
    evidence: Evidence
    revision: int
    recorded_at: str
    retracted: bool
    restored_from: int | None


@dataclass(frozen=True, slots=True)
class SearchHit:
    revision: Revision
    score: float
    lexical_rank: int | None
    dense_similarity: float | None
    temporal: float
    quality: float


@dataclass(frozen=True, slots=True)
class SearchResult:
    hits: tuple[SearchHit, ...]
    lexical_candidates: int
    dense_candidates: int
    vector_scan_truncated: bool


@dataclass(frozen=True, slots=True)
class VerificationReport:
    ok: bool
    observations: int
    revisions: int
    problem_count: int
    problems: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LedgerCheckpoint:
    format: str
    known_at: str
    observations: int
    revisions: int
    sha256: str
    matched: bool | None


@dataclass(frozen=True, slots=True)
class LedgerHead:
    """An independently retainable commitment to a schema 3 ledger prefix."""

    format: str
    ledger_id: str
    sequence: int
    sha256: str


def timestamp(value: datetime | str, name: str) -> str:
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else value
        if not isinstance(moment, datetime) or moment.utcoffset() is None:
            raise ValueError
        return moment.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (OverflowError, ValueError) as error:
        raise ValidationError(f"{name} must be a timezone-aware ISO 8601 timestamp") from error


def checked_text(value: object, name: str, limit: int = 512) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise ValidationError(f"{name} must contain 1–{limit} characters without NUL")
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise ValidationError(f"{name} must contain valid Unicode") from error
    return value


def checked_context(context: dict[str, str]) -> dict[str, str]:
    if not isinstance(context, dict) or len(context) > 32:
        raise ValidationError("context must be a string map with at most 32 entries")
    return {checked_text(key, "context key", 128): checked_text(value, "context value")
            for key, value in context.items()}


def checked_sha256(value: object, name: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[a-fA-F0-9]{64}", value) is None:
        raise ValidationError(f"{name} must be a 64-character hexadecimal digest")
    return value.lower()


def bounded_integer(value: int, name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValidationError(f"{name} must be an integer in [{minimum}, {maximum}]")
    return value


def checked_vector(embedding: Sequence[float] | None, space: str | None) -> tuple[float, ...] | None:
    if embedding is None and space is None:
        return None
    checked_text(space, "embedding_space")
    if not isinstance(embedding, (list, tuple)) or not 1 <= len(embedding) <= 4096:
        raise ValidationError("embedding must have between 1 and 4096 coordinates")
    try:
        if any(type(value) not in (float, int) or not isfinite(value) for value in embedding):
            raise ValidationError("embedding must contain finite numbers")
        vector = tuple(float(value) for value in embedding)
    except OverflowError as error:
        raise ValidationError("embedding must contain finite numbers") from error
    if not any(vector):
        raise ValidationError("embedding must have nonzero norm")
    return vector


def unit_vector(vector: Sequence[float]) -> tuple[float, ...]:
    scale = max(map(abs, vector))
    scaled = tuple(value / scale for value in vector)
    norm = hypot(*scaled)
    return tuple(value / norm for value in scaled)


def validated_evidence(evidence: Evidence) -> Evidence:
    if not isinstance(evidence, Evidence):
        raise ValidationError("evidence must be an Evidence instance")
    for name in ("id", "subject", "variable", "method", "scale", "source", "locator"):
        checked_text(getattr(evidence, name), name)
    checked_text(evidence.text, "text", 16384)
    for name in ("confidence", "importance"):
        value = getattr(evidence, name)
        if type(value) not in (float, int) or not 0 <= value <= 1:
            raise ValidationError(f"{name} must be a finite number between 0 and 1")
    digest = checked_sha256(evidence.source_sha256, "source_sha256") if evidence.source_sha256 is not None else None
    return replace(
        evidence,
        context=checked_context(evidence.context),
        observed_at=timestamp(evidence.observed_at, "observed_at"),
        embedding=checked_vector(evidence.embedding, evidence.embedding_space),
        source_sha256=digest,
    )
