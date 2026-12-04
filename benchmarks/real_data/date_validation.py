"""Compare observation-date strategies on independently judged AGIcam scopes."""

import argparse
import hashlib
import json
import os
import platform
import sqlite3
import sys
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from examples.agicam_wheat import DOI
from ucde import Evidence, MemoryStore

from .__main__ import AGICAM_RELEASE, HERE, _agicam
from .evaluate import STRATEGIES, Question, evaluate, load_questions
from .sources import SPRING, WINTER, checked_path


HOLDOUT = HERE / "agicam_date_holdout.json"
PREVIOUS = HERE / "agicam_questions.json"
SCOPE_KEYS = ("wheat", "sensor", "rep_var", "rep_pic", "vi")
WINDOW_FILTERS = frozenset(("observed_after", "observed_before"))
WINDOW_STRATEGIES = (*STRATEGIES, "nearest")


def _validate_scope_disjoint(records: list[Evidence], previous: list[Question], holdout: list[Question]) -> dict:
    by_locator = {record.locator: record for record in records}

    def scopes(questions: list[Question]) -> set[tuple[str, ...]]:
        found = set()
        for question in questions:
            for locator in question.relevant:
                if locator not in by_locator:
                    raise ValueError(f"{question.id}: source judgment does not resolve: {locator}")
                record = by_locator[locator]
                found.add((record.subject, *(record.context[key] for key in SCOPE_KEYS)))
        return found

    prior_scopes = scopes(previous)
    holdout_scopes = scopes(holdout)
    overlaps = prior_scopes & holdout_scopes
    if overlaps:
        raise ValueError(f"held-out source judgments overlap prior AGIcam scopes: {sorted(overlaps)}")
    return {"prior_positive_scopes": len(prior_scopes), "holdout_positive_scopes": len(holdout_scopes),
            "overlapping_positive_scopes": len(overlaps)}


def run(data_dir: Path, *, repetitions: int = 3) -> dict:
    if not 1 <= repetitions <= 20:
        raise ValueError("repetitions must be in [1, 20]")
    holdout_sha = hashlib.sha256(HOLDOUT.read_bytes()).hexdigest()
    previous_sha = hashlib.sha256(PREVIOUS.read_bytes()).hexdigest()
    questions = load_questions(HOLDOUT)
    previous = load_questions(PREVIOUS)
    positive = [case for case in questions if case.relevant]
    if len(questions) != 24 or len(positive) != 20:
        raise ValueError("expected 20 answerable held-out questions and four negative controls")
    for case in questions:
        if not all(case.filters.get(key) for key in (*WINDOW_FILTERS, "target_at")):
            raise ValueError(f"{case.id}: expected both observation bounds and a target date")

    inputs = (SPRING, WINTER)
    print(f"Checking pinned AGIcam files and {len(questions)} frozen judgments", file=sys.stderr)
    records = _agicam([checked_path(data_dir, source) for source in inputs])
    overlap = _validate_scope_disjoint(records, previous, questions)
    print(f"Validated {overlap['holdout_positive_scopes']} held-out scopes. Ingesting {len(records):,} records once.",
          file=sys.stderr)
    unbounded = [replace(case, filters={key: value for key, value in case.filters.items() if key not in WINDOW_FILTERS})
                 for case in positive]
    release = datetime.fromisoformat(AGICAM_RELEASE)
    as_of = (release + timedelta(days=1)).isoformat()
    with TemporaryDirectory(prefix="ucde-date-holdout-") as directory:
        database_path = Path(directory) / "agicam.db"
        started = perf_counter()
        store = MemoryStore(database_path, clock=lambda: release)
        for record in records:
            store.put(record)
        ingestion_seconds = perf_counter() - started
        print(f"Ingested {len(records):,} AGIcam records in {ingestion_seconds:.1f}s", file=sys.stderr)
        windowed = evaluate(store, records, questions, as_of=as_of, repeats=repetitions, strategies=WINDOW_STRATEGIES)
        diagnostic = evaluate(store, records, unbounded, as_of=as_of, repeats=repetitions, strategies=("adaptive",))
        database_bytes = database_path.stat().st_size

    if hashlib.sha256(HOLDOUT.read_bytes()).hexdigest() != holdout_sha:
        raise ValueError("held-out judgments changed during evaluation")
    if hashlib.sha256(PREVIOUS.read_bytes()).hexdigest() != previous_sha:
        raise ValueError("prior AGIcam judgments changed during evaluation")

    corpus = {
        "doi": DOI, "availability_anchor": AGICAM_RELEASE, "query_as_of": as_of, "records": len(records),
        "inputs": [asdict(source) for source in inputs], "questions_sha256": holdout_sha,
        "previous_questions_sha256": previous_sha, "scope_audit": overlap,
        "ingestion_seconds": ingestion_seconds, "database_bytes": database_bytes,
        "unbounded_adaptive_diagnostic": diagnostic, **windowed,
    }
    return {
        "report_schema": 1, "benchmark": "agicam_date_holdout",
        "settings": {"k": 3, "candidate_limit": 200, "timed_repeats": repetitions, "embedding_channel": "disabled"},
        "environment": {"platform": platform.platform(), "processor": platform.processor(),
                        "logical_cpus": os.cpu_count(), "python": platform.python_version(),
                        "sqlite": sqlite3.sqlite_version},
        "integrity_passed": windowed["integrity_passed"] and diagnostic["integrity_passed"],
        "corpora": {"agicam": corpus},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(".pilot-data"))
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--output", type=Path, help="Write the report to a new JSON file")
    options = parser.parse_args()
    if options.output and options.output.exists():
        parser.error(f"output already exists: {options.output}")
    try:
        report = run(options.data_dir, repetitions=options.repetitions)
        encoded = json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        if options.output:
            with options.output.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(encoded)
        else:
            print(encoded, end="")
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
    return 0 if report["integrity_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
