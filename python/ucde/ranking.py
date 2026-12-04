"""Deterministic ranking rules with a shared set of candidates."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import fsum, log1p
import re
import unicodedata

from .model import Revision, SearchHit


STRATEGIES = frozenset({"adaptive", "lexical", "recent", "dense", "rrf", "no-time", "no-quality", "nearest"})


@dataclass(slots=True)
class Candidate:
    revision: Revision
    lexical_rank: int | None = None
    dense_similarity: float | None = None


def tokens(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKD", text.casefold())
    stripped = "".join(character for character in normalized if not unicodedata.combining(character))
    return re.findall(r"[^\W_]+", stripped)


def bm25(counts: dict[str, int], length: int, average: float, documents: int,
         document_frequencies: dict[str, int]) -> float:
    normalizer = 1.2 * (0.25 + 0.75 * length / average)
    return fsum(
        log1p((documents - document_frequencies[term] + 0.5) / (document_frequencies[term] + 0.5))
        * 2.2 * frequency / (frequency + normalizer)
        for term, frequency in counts.items()
    )


def date_distance(observed: datetime | str, target: datetime) -> timedelta:
    moment = datetime.fromisoformat(observed) if isinstance(observed, str) else observed
    return abs(moment - target)


def _nearest(candidates: list[Candidate], target: datetime) -> list[SearchHit]:
    distances = [(date_distance(item.revision.evidence.observed_at, target), item) for item in candidates]
    distances.sort(key=lambda entry: (entry[0], entry[1].lexical_rank or float("inf"),
                                       -(entry[1].dense_similarity or 0.0)))
    hits = []
    for distance, item in distances:
        evidence = item.revision.evidence
        score = 1 / (1 + distance.total_seconds() / 86400)
        quality = (evidence.confidence + evidence.importance) / 2
        hits.append(SearchHit(item.revision, score, item.lexical_rank, item.dense_similarity, score, quality))
    return hits


def rank(candidates: list[Candidate], strategy: str, reference: str, target: str | None) -> list[SearchHit]:
    if strategy == "lexical":
        candidates = [item for item in candidates if item.lexical_rank is not None]
    if strategy == "dense":
        candidates = [item for item in candidates if item.dense_similarity is not None]

    anchor = datetime.fromisoformat(target or reference)
    half_life = 180 if target else 365
    weights = (0.45, 0.45, 0.10) if target else (0.70, 0.15, 0.15)
    recency_order = sorted(candidates, key=lambda item: item.revision.evidence.id)
    # The store normalizes timestamps to UTC text before creating candidates.
    recency_order.sort(key=lambda item: str(item.revision.evidence.observed_at), reverse=True)
    if strategy == "nearest":
        return _nearest(recency_order, anchor)
    hits = []
    for recency_rank, item in enumerate(recency_order, 1):
        evidence = item.revision.evidence
        elapsed = (anchor - datetime.fromisoformat(str(evidence.observed_at))).total_seconds() / 86400
        distance = abs(elapsed) if target else max(0.0, elapsed)
        temporal = 2 ** (-distance / half_life)
        quality = (evidence.confidence + evidence.importance) / 2
        lexical = 1 / (1 + 0.1 * (item.lexical_rank - 1)) if item.lexical_rank is not None else 0.0
        dense = item.dense_similarity if item.dense_similarity is not None else 0.0
        match strategy:
            case "lexical":
                score = lexical
            case "dense":
                score = dense
            case "recent":
                score = 1 / recency_rank
            case "rrf":
                lexical_term = 1 / (60 + item.lexical_rank) if item.lexical_rank is not None else 0.0
                score = lexical_term + 1 / (60 + recency_rank)
            case "adaptive" | "no-time" | "no-quality":
                relevance = max(lexical, dense)
                base, time_weight, quality_weight = weights
                if strategy == "no-time":
                    base, time_weight = base + time_weight, 0.0
                if strategy == "no-quality":
                    base, quality_weight = base + quality_weight, 0.0
                score = relevance * (base + time_weight * temporal + quality_weight * quality)
        hits.append(SearchHit(item.revision, score, item.lexical_rank, item.dense_similarity, temporal, quality))
    return sorted(hits, key=lambda hit: hit.score, reverse=True)
