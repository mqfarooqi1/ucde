"""Evaluate versioned evidence retrieval against offline, preassigned judgments."""

import argparse
import hashlib
import json
import math
import os
import platform
import sqlite3
import tempfile
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from random import Random
from statistics import fmean
from time import perf_counter_ns

from .fixtures import NOW, Event, Question, build_workload, scope_matches, snapshot


STRATEGIES = ("adaptive", "lexical", "recent", "rrf", "no-time", "no-quality")
ERROR_FIELDS = (
    "scope_violations",
    "future_recorded_hits",
    "future_observation_hits",
    "wrong_revision_hits",
    "retracted_hits",
    "provenance_errors",
    "duplicate_hits",
    "negative_queries_with_results",
    "ranking_changes_on_repeat",
)


@dataclass
class Evaluation:
    ranked: list[tuple[str, int]]
    quality: dict[str, float] | None
    errors: Counter
    lexical_candidates: int
    dense_candidates: int
    scan_truncated: bool


def ranking_metrics(
    ranked: list[tuple[str, int]], grades: dict[tuple[str, int], int], k: int
) -> dict[str, float] | None:
    if not grades:
        return None
    seen = set()
    obtained = []
    for key in ranked[:k]:
        obtained.append(grades.get(key, 0) if key not in seen else 0)
        seen.add(key)
    matches = sum(grade > 0 for grade in obtained)
    first = next((1 / rank for rank, grade in enumerate(obtained, 1) if grade > 0), 0.0)

    def discounted_gain(values: list[int]) -> float:
        return sum((2**grade - 1) / math.log2(rank + 1)
                   for rank, grade in enumerate(values, 1))

    ideal = sorted(grades.values(), reverse=True)[:k]
    return {
        "recall_at_k": matches / len(grades),
        "precision_at_k": matches / k,
        "mrr_at_k": first,
        "ndcg_at_k": discounted_gain(obtained) / discounted_gain(ideal),
    }


def percentile(values: list[float], proportion: float) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * proportion
    lower = math.floor(position)
    upper = math.ceil(position)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def paired_interval(cohort_differences: dict[str, list[float]], draws: int, seed: int) -> tuple[float, float]:
    """Percentile interval from resampling whole cohorts with paired query differences."""
    groups = list(cohort_differences.values())
    rng = Random(seed)
    samples = []
    for _ in range(draws):
        sampled = rng.choices(groups, k=len(groups))
        samples.append(fmean(value for cohort in sampled for value in cohort))
    return percentile(samples, 0.025), percentile(samples, 0.975)


def _load(path: Path, events: list[Event]):
    from ucde import Evidence, MemoryStore

    time_at = NOW
    store = MemoryStore(path, clock=lambda: time_at)
    for event in events:
        time_at = datetime.fromisoformat(event.recorded_at)
        if event.retracted:
            store.retract(event.id, expected_revision=event.revision - 1,
                          source=event.source, locator=event.locator)
        else:
            source = asdict(event)
            for field in ("revision", "recorded_at", "retracted"):
                del source[field]
            store.put(Evidence(**source), expected_revision=event.revision - 1)
    time_at = NOW
    return store


def _ranked(result) -> list[tuple[str, int]]:
    return [(hit.revision.evidence.id, hit.revision.revision) for hit in result.hits]


def _datetime(value: str | datetime) -> datetime:
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def _evaluate(result, case: Question, expected: dict[str, Event], k: int) -> Evaluation:
    errors = Counter()
    keys = _ranked(result)
    errors["duplicate_hits"] = len(keys) - len(set(keys))
    errors["negative_queries_with_results"] = int(not case.grades and bool(keys))
    known_at = _datetime(case.known_at) if case.known_at else NOW
    observed_before = _datetime(case.observed_before) if case.observed_before else None
    for hit in result.hits:
        revision = hit.revision
        evidence = revision.evidence
        original = expected.get(evidence.id)
        errors["scope_violations"] += int(not scope_matches(evidence, case))
        errors["future_recorded_hits"] += int(_datetime(revision.recorded_at) > known_at)
        errors["future_observation_hits"] += int(
            observed_before is not None and _datetime(evidence.observed_at) > observed_before
        )
        errors["wrong_revision_hits"] += int(original is None or original.revision != revision.revision)
        errors["retracted_hits"] += int(revision.retracted or (original is not None and original.retracted))
        if original is not None and original.revision == revision.revision:
            errors["provenance_errors"] += int(
                evidence.source != original.source
                or evidence.locator != original.locator
                or evidence.text != original.text
                or _datetime(revision.recorded_at) != _datetime(original.recorded_at)
                or _datetime(evidence.observed_at) != _datetime(original.observed_at)
            )
    return Evaluation(
        keys, ranking_metrics(keys, case.grades, k), errors,
        result.lexical_candidates, result.dense_candidates, result.vector_scan_truncated,
    )


def _search(store, strategy: str, case: Question, k: int, candidate_limit: int):
    return store.search(
        case.query, strategy=strategy, limit=k, candidate_limit=candidate_limit,
        subject=case.subject, variable=case.variable, method=case.method, scale=case.scale,
        context=case.context, known_at=case.known_at, observed_before=case.observed_before,
        target_at=case.target_at,
    )


def _summarize(evaluations: list[Evaluation]) -> dict:
    qualities = [item.quality for item in evaluations if item.quality is not None]
    errors = sum((item.errors for item in evaluations), Counter())
    return {
        "queries": len(evaluations),
        "answerable_queries": len(qualities),
        "quality": {metric: fmean(entry[metric] for entry in qualities)
                    for metric in qualities[0]} if qualities else None,
        "integrity": {field: errors[field] for field in ERROR_FIELDS},
        "candidate_diagnostics": {
            "mean_lexical_candidates": fmean(item.lexical_candidates for item in evaluations),
            "mean_dense_candidates": fmean(item.dense_candidates for item in evaluations),
            "truncated_vector_scans": sum(item.scan_truncated for item in evaluations),
        },
    }


def _fingerprint(events: list[Event], questions: list[Question]) -> str:
    serializable_questions = [
        asdict(case) | {"grades": [[*key, grade] for key, grade in sorted(case.grades.items())]}
        for case in questions
    ]
    fixture = {"events": [asdict(event) for event in events], "questions": serializable_questions}
    payload = json.dumps(fixture, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def _version() -> str:
    try:
        return version("ucde")
    except PackageNotFoundError:
        return "source-checkout"


def run(*, seed: int, cohorts: int, repeats: int, k: int, candidate_limit: int, bootstrap_draws: int) -> dict:
    if cohorts < 3 or repeats < 1 or k < 1 or candidate_limit < k or bootstrap_draws < 1:
        raise ValueError("Use at least 3 cohorts, 1 repeat and 1 draw, with 1 <= k <= candidate limit")
    events, cases = build_workload(seed, cohorts)
    expected = [snapshot(events, case) for case in cases]
    schedules = [(strategy, index) for strategy in STRATEGIES for index in range(len(cases))]
    evaluations = {}
    durations = defaultdict(list)
    unstable = set()
    rng = Random(seed + 1)

    with tempfile.TemporaryDirectory(prefix="ucde-benchmark-") as directory:
        store = _load(Path(directory) / "evidence.sqlite", events)
        for strategy, index in schedules:
            result = _search(store, strategy, cases[index], k, candidate_limit)
            evaluations[strategy, index] = _evaluate(result, cases[index], expected[index], k)

        for _ in range(repeats):
            rng.shuffle(schedules)
            for strategy, index in schedules:
                start = perf_counter_ns()
                result = _search(store, strategy, cases[index], k, candidate_limit)
                durations[strategy].append((perf_counter_ns() - start) / 1_000_000)
                if _ranked(result) != evaluations[strategy, index].ranked:
                    unstable.add((strategy, index))

    for key in unstable:
        evaluations[key].errors["ranking_changes_on_repeat"] = 1

    report = {}
    for strategy in STRATEGIES:
        results = [evaluations[strategy, index] for index in range(len(cases))]
        groups = defaultdict(list)
        domains = defaultdict(list)
        query_results = []
        for case, result in zip(cases, results, strict=True):
            groups[case.question_type].append(result)
            domains[case.domain].append(result)
            query_results.append({
                "name": case.name, "ranked": result.ranked, "quality": result.quality,
                "integrity": {key: value for key, value in result.errors.items() if value},
            })
        report[strategy] = _summarize(results) | {
            "by_question_type": {name: _summarize(items) for name, items in groups.items()},
            "by_domain": {name: _summarize(items) for name, items in domains.items()},
            "timing": {
                "samples": len(durations[strategy]),
                "p50_ms": percentile(durations[strategy], 0.50),
                "p95_ms": percentile(durations[strategy], 0.95),
            },
            "query_results": query_results,
        }

    deltas = {}
    for baseline in STRATEGIES[1:]:
        differences = defaultdict(list)
        for index, case in enumerate(cases):
            if case.grades:
                adaptive_grade = evaluations["adaptive", index].quality["ndcg_at_k"]
                baseline_grade = evaluations[baseline, index].quality["ndcg_at_k"]
                differences[case.cohort].append(adaptive_grade - baseline_grade)
        deltas[baseline] = {
            "mean_delta": fmean(value for group in differences.values() for value in group),
            "cluster_bootstrap_95_percentile_interval": paired_interval(differences, bootstrap_draws, seed + 2),
        }

    return {
        "report_schema": 1,
        "fixture": {
            "kind": "generated synthetic wheat and nonpatient assay evidence",
            "sha256": _fingerprint(events, cases),
            "seed": seed,
            "cohorts": cohorts,
            "observations": sum(event.revision == 1 for event in events),
            "events": len(events),
            "queries": len(cases),
            "negative_queries": sum(not case.grades for case in cases),
        },
        "settings": {
            "k": k, "candidate_limit": candidate_limit, "timed_repeats": repeats,
            "warmup_repeats": 1, "bootstrap_draws": bootstrap_draws, "embedding_channel": "disabled",
            "fixed_reference_utc": NOW.isoformat(),
        },
        "environment": {
            "ucde": _version(), "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
            "platform": platform.platform(), "processor": platform.processor(), "logical_cpus": os.cpu_count(),
        },
        "integrity_passed": all(not any(stats["integrity"].values()) for stats in report.values()),
        "strategies": report,
        "adaptive_ndcg_deltas": deltas,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=20261203)
    parser.add_argument("--cohorts", type=int, default=18)
    parser.add_argument("--repeats", type=int, default=4)
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--candidate-limit", type=int, default=12)
    parser.add_argument("--bootstrap-draws", type=int, default=1000)
    parser.add_argument("--output", type=Path, help="Write the JSON report to a new file")
    arguments = vars(parser.parse_args())
    output = arguments.pop("output")
    try:
        report = run(**arguments)
    except ValueError as error:
        parser.error(str(error))
    encoded = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if output:
        with output.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(encoded)
    else:
        print(encoded, end="")
    return 0 if report["integrity_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
