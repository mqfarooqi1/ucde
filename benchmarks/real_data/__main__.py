"""Run the offline AGIcam and NIST JARVIS-DFT validation pilot."""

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

from examples.agicam_wheat import DOI, PUBLISHED_FILES, read_evidence
from ucde import Evidence, MemoryStore

from . import jarvis
from .evaluate import evaluate, load_questions
from .sources import JARVIS, SPRING, WINTER, Source, checked_path


HERE = Path(__file__).resolve().parent
AGICAM_RELEASE = "2025-12-18T01:25:37.791879Z"


def _agicam(paths: list[Path]) -> list[Evidence]:
    rows = []
    for wheat, path in zip(("spring", "winter"), paths, strict=True):
        for evidence in read_evidence(path, PUBLISHED_FILES[wheat]):
            rows.append(replace(evidence, context={**evidence.context, "source_release": "zenodo-v1"}))
    return rows


def _run_corpus(database_path: Path, records: list[Evidence], *, available_at: str,
                questions_path: Path, repetitions: int, inputs: tuple[Source, ...], doi: str) -> dict:
    release = datetime.fromisoformat(available_at)
    as_of = (release + timedelta(days=1)).isoformat()
    questions = load_questions(questions_path)
    started = perf_counter()
    store = MemoryStore(database_path, clock=lambda: release)
    for record in records:
        store.put(record)
    ingestion_seconds = perf_counter() - started
    print(f"Ingested {len(records):,} source records in {ingestion_seconds:.1f}s for {questions_path.stem}", file=sys.stderr)
    result = evaluate(store, records, questions, as_of=as_of, repeats=repetitions)
    return {"doi": doi, "availability_anchor": available_at, "query_as_of": as_of, "records": len(records),
            "inputs": [asdict(source) for source in inputs],
            "questions_sha256": hashlib.sha256(questions_path.read_bytes()).hexdigest(),
            "ingestion_seconds": ingestion_seconds, "database_bytes": database_path.stat().st_size,
            **result}


def run(data_dir: Path, *, repetitions: int = 3) -> dict:
    if not 1 <= repetitions <= 20:
        raise ValueError("repetitions must be in [1, 20]")
    paths = [checked_path(data_dir, source) for source in (SPRING, WINTER, JARVIS)]
    with TemporaryDirectory(prefix="ucde-real-pilot-") as work:
        root = Path(work)
        agicam_result = _run_corpus(root / "agicam.db", _agicam(paths[:2]), available_at=AGICAM_RELEASE,
                                    questions_path=HERE / "agicam_questions.json", repetitions=repetitions,
                                    inputs=(SPRING, WINTER), doi=DOI)
        jarvis_result = _run_corpus(root / "jarvis.db", jarvis.read_jarvis(paths[2]), available_at=jarvis.PUBLISHED_AT,
                                    questions_path=HERE / "jarvis_questions.json", repetitions=repetitions,
                                    inputs=(JARVIS,), doi=jarvis.PUBLISHED_RELEASE.doi)
    corpora = {"agicam": agicam_result, "jarvis_dft_2d": jarvis_result}
    return {"report_schema": 1, "settings": {"k": 3, "candidate_limit": 200, "timed_repeats": repetitions,
                                             "embedding_channel": "disabled"},
            "environment": {"platform": platform.platform(), "processor": platform.processor(),
                            "logical_cpus": os.cpu_count(), "python": platform.python_version(),
                            "sqlite": sqlite3.sqlite_version},
            "integrity_passed": all(corpus["integrity_passed"] for corpus in corpora.values()), "corpora": corpora}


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
