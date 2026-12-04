"""Rank frozen questions and check returned evidence against the source snapshot."""

import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from random import Random
from statistics import fmean
from time import perf_counter_ns

from ucde import Evidence, MemoryStore, SearchResult

from ..run_memory import percentile, ranking_metrics


STRATEGIES = ("adaptive", "lexical", "recent")
SELECTORS = ("subject", "variable", "method", "scale")
FILTERS = frozenset((*SELECTORS, "context", "known_at", "observed_after", "observed_before", "target_at"))
CHECKS = (
    "scope_errors", "observation_cutoff_errors", "recording_cutoff_errors", "provenance_errors",
    "version_errors", "duplicate_hits", "negative_questions_with_hits", "repeat_order_errors",
)


@dataclass(frozen=True)
class Question:
    id: str
    kind: str
    question: str
    query: str
    filters: dict
    relevant: dict[str, int]


def load_questions(path: Path) -> list[Question]:
    questions = [Question(**item) for item in json.loads(path.read_text(encoding="utf-8"))]
    if not questions or len({question.id for question in questions}) != len(questions):
        raise ValueError(f"{path.name}: question IDs must be present and unique")
    for case in questions:
        if set(case.filters) - FILTERS:
            raise ValueError(f"{case.id}: unsupported filter")
        if any(type(grade) is not int or not 1 <= grade <= 3 for grade in case.relevant.values()):
            raise ValueError(f"{case.id}: expected integer relevance grades 1–3")
    return questions


def _scope_matches(record: Evidence, filters: dict) -> bool:
    return all(getattr(record, key) == filters[key] for key in SELECTORS if key in filters) and all(
        record.context.get(key) == value for key, value in filters.get("context", {}).items()
    )


def _time(value: datetime | str) -> datetime:
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def _observation_window(filters: dict) -> tuple[datetime | None, datetime]:
    lower = filters.get("observed_after")
    upper = filters.get("observed_before") or filters["known_at"]
    return _time(lower) if lower is not None else None, _time(upper)


def _within_window(value: datetime | str, window: tuple[datetime | None, datetime]) -> bool:
    observed = _time(value)
    lower, upper = window
    return (lower is None or lower <= observed) and observed <= upper


def _summarize_quality(rows: list[dict]) -> dict[str, float] | None:
    scored = [row["quality"] for row in rows if row["quality"] is not None]
    if not scored:
        return None
    return {key: fmean(score[key] for score in scored) for key in scored[0]}


def _check_and_score(case: Question, filters: dict, result: SearchResult, originals: dict[str, Evidence], k: int) -> dict:
    errors: Counter = Counter({key: 0 for key in CHECKS})
    hits = []
    ranked = []
    known_at = _time(filters["known_at"])
    window = _observation_window(filters)
    for hit in result.hits:
        revision = hit.revision
        record = revision.evidence
        original = originals.get(record.id)
        key = (record.locator, revision.revision)
        errors["duplicate_hits"] += int(key in ranked)
        errors["scope_errors"] += int(not _scope_matches(record, filters))
        errors["observation_cutoff_errors"] += int(not _within_window(record.observed_at, window))
        errors["recording_cutoff_errors"] += int(_time(revision.recorded_at) > known_at)
        errors["version_errors"] += int(revision.revision != 1 or revision.retracted)
        errors["provenance_errors"] += int(original is None or any(
            getattr(record, field) != getattr(original, field)
            for field in ("source", "locator", "source_sha256", "subject", "variable", "method", "scale", "text", "context")
        ) or _time(record.observed_at) != _time(original.observed_at))
        ranked.append(key)
        hits.append({"id": record.id, "locator": record.locator, "source": record.source,
                     "source_sha256": record.source_sha256, "revision": revision.revision,
                     "recorded_at": revision.recorded_at, "observed_at": record.observed_at, "score": hit.score})
    errors["negative_questions_with_hits"] += int(not case.relevant and bool(hits))
    grades = {(locator, 1): grade for locator, grade in case.relevant.items()}
    return {"id": case.id, "kind": case.kind, "quality": ranking_metrics(ranked, grades, k),
            "integrity": errors, "hits": hits, "lexical_candidates": result.lexical_candidates}


def evaluate(store: MemoryStore, records: list[Evidence], questions: list[Question], *,
             as_of: str, repeats: int = 3, k: int = 3, candidate_limit: int = 200,
             strategies: tuple[str, ...] = STRATEGIES) -> dict:
    """Evaluate equally scoped rankers with reusable, preassigned source judgments."""
    if repeats < 1 or k < 1 or candidate_limit < k:
        raise ValueError("expected at least one repeat and a candidate limit at least k")
    if not questions or not strategies or len(set(strategies)) != len(strategies):
        raise ValueError("expected questions and at least one distinct strategy")
    originals = {record.id: record for record in records}
    locators = {record.locator: record for record in records}
    if len(originals) != len(records) or len(locators) != len(records):
        raise ValueError("source identifiers and locators must be unique")
    filters_by_case = [{"known_at": as_of, **case.filters} for case in questions]
    for case, filters in zip(questions, filters_by_case, strict=True):
        window = _observation_window(filters)
        for locator in case.relevant:
            reference = locators.get(locator)
            if reference is None or not _scope_matches(reference, filters) or not _within_window(reference.observed_at, window):
                raise ValueError(f"{case.id}: source judgment outside the query scope: {locator}")

    def lookup(strategy: str, index: int) -> SearchResult:
        return store.search(questions[index].query, strategy=strategy, limit=k,
                            candidate_limit=candidate_limit, **filters_by_case[index])

    report = {strategy: [_check_and_score(case, filters_by_case[index], lookup(strategy, index), originals, k)
                         for index, case in enumerate(questions)] for strategy in strategies}
    timings = defaultdict(list)
    jobs = [(strategy, index) for strategy in strategies for index in range(len(questions))]
    rng = Random(20261204)
    for _ in range(repeats):
        rng.shuffle(jobs)
        for strategy, index in jobs:
            start = perf_counter_ns()
            result = lookup(strategy, index)
            elapsed = (perf_counter_ns() - start) / 1_000_000
            timings[strategy].append(elapsed)
            check = report[strategy][index]
            if [(hit.revision.evidence.locator, hit.revision.revision) for hit in result.hits] != [
                (hit["locator"], hit["revision"]) for hit in check["hits"]
            ]:
                check["integrity"]["repeat_order_errors"] += 1

    summaries = {}
    for strategy, rows in report.items():
        by_kind = defaultdict(list)
        errors: Counter = Counter({key: 0 for key in CHECKS})
        for row in rows:
            by_kind[row["kind"]].append(row)
            errors.update(row["integrity"])
        summaries[strategy] = {
            "quality": _summarize_quality(rows),
            "by_kind": {kind: {"questions": len(items), "quality": _summarize_quality(items)}
                        for kind, items in by_kind.items()},
            "integrity": dict(errors),
            "returned_hits": sum(len(row["hits"]) for row in rows),
            "timing": {"sweeps": repeats, "samples": len(timings[strategy]),
                       "p50_ms": percentile(timings[strategy], .5), "p95_ms": percentile(timings[strategy], .95)},
            "cases": rows,
        }
    return {"questions": len(questions), "answerable": sum(bool(question.relevant) for question in questions),
            "integrity_passed": all(not any(item["integrity"].values()) for item in summaries.values()),
            "strategies": summaries}
