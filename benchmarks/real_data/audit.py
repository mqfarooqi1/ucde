"""Resolve every benchmark citation directly against the published input bytes."""

import argparse
import csv
import json
import zipfile
from datetime import date, datetime
from pathlib import Path

from .jarvis import PUBLISHED_RELEASE
from .sources import JARVIS, SPRING, WINTER, checked_path


def _wheat_references(data_dir: Path) -> dict[str, tuple[str, str, date | None]]:
    wheat = {}
    for source in (SPRING, WINTER):
        with checked_path(data_dir, source).open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                day = datetime.strptime(row["date"], "%m/%d/%y").date()
                wheat[f"{source.name}:line:{reader.line_num}"] = source.url, source.sha256, day
    return wheat


def _jarvis_references(data_dir: Path) -> dict[str, tuple[str, str, date | None]]:
    with zipfile.ZipFile(checked_path(data_dir, JARVIS)) as archive:
        rows = json.loads(archive.read(PUBLISHED_RELEASE.member))
    return {row["jid"]: (f"https://doi.org/{PUBLISHED_RELEASE.doi}", JARVIS.sha256, None) for row in rows}


def _audit_hits(strategies: dict, records: dict[str, tuple[str, str, date | None]]):
    for strategy in strategies.values():
        for case in strategy["cases"]:
            for hit in case["hits"]:
                locator = hit["locator"]
                expected = records.get(locator)
                if expected is None or expected[:2] != (hit["source"], hit["source_sha256"]):
                    raise ValueError(f"{case['id']}: citation does not resolve to the pinned bytes: {locator}")
                day = expected[2]
                if day is not None and datetime.fromisoformat(hit["observed_at"]).date() != day:
                    raise ValueError(f"{case['id']}: citation capture date differs from the source: {locator}")
                yield locator


def audit(report_path: Path, data_dir: Path) -> dict[str, int]:
    report = json.loads(report_path.read_text(encoding="utf-8"))
    readers = {"agicam": _wheat_references, "jarvis_dft_2d": _jarvis_references}
    corpora = report["corpora"]
    if not corpora or any(name not in readers for name in corpora):
        raise ValueError("report must contain one or more supported corpora")
    resolved = 0
    locators = set()
    for name, corpus in corpora.items():
        records = readers[name](data_dir)
        sections = [corpus]
        if "unbounded_adaptive_diagnostic" in corpus:
            sections.append(corpus["unbounded_adaptive_diagnostic"])
        for section in sections:
            for locator in _audit_hits(section["strategies"], records):
                resolved += 1
                locators.add((name, locator))
    return {"resolved_citations": resolved, "distinct_locators": len(locators)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--data-dir", type=Path, default=Path(".pilot-data"))
    options = parser.parse_args()
    try:
        print(json.dumps(audit(options.report, options.data_dir)))
    except (KeyError, OSError, ValueError, zipfile.BadZipFile) as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
