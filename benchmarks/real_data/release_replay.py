"""Replay two pinned JARVIS-DFT 2D releases and audit the recording timeline."""

import argparse
import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from ucde import Evidence, EvidenceRetraction, EvidenceWrite, MemoryStore, Revision
from ucde.model import timestamp

from . import jarvis, sources


BAND_GAP = re.compile(
    r"Calculated OptB88-vdW band gap (?P<value>[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?) eV\."
)
PROVENANCE_CONTEXT = {"source_release", "published_doi", "observation_time_encoding"}


@dataclass(frozen=True)
class ReleaseSnapshot:
    available_at: str
    doi: str
    source_sha256: str
    records: Sequence[Evidence]

    @property
    def source(self) -> str:
        return f"https://doi.org/{self.doi}"


def _index(release: ReleaseSnapshot) -> dict[str, Evidence]:
    if not re.fullmatch(r"[0-9a-f]{64}", release.source_sha256):
        raise ValueError("a snapshot needs a lowercase SHA-256 pin")
    indexed = {}
    for record in release.records:
        if record.id in indexed:
            raise ValueError(f"duplicate snapshot ID {record.id}")
        if (record.source != release.source or record.source_sha256 != release.source_sha256
                or record.locator != record.id):
            raise ValueError(f"{record.id}: citation does not match release {release.doi}")
        _band_gap(record)
        indexed[record.id] = replace(record, observed_at=timestamp(record.observed_at, "observed_at"))
    return indexed


def _band_gap(record: Evidence) -> tuple[Decimal, str]:
    match = BAND_GAP.search(record.text)
    if match is None:
        raise ValueError(f"{record.id}: expected a numeric OptB88-vdW band gap in the evidence")
    start, end = match.span("value")
    return Decimal(match.group("value")), record.text[:start] + "{gap_eV}" + record.text[end:]


def _content(record: Evidence) -> tuple:
    gap, text = _band_gap(record)
    context = {key: value for key, value in record.context.items() if key not in PROVENANCE_CONTEXT}
    return gap, text, record.subject, record.method, record.variable, record.scale, context


def _citation(record: Evidence) -> tuple[str, str, str | None]:
    return record.source, record.locator, record.source_sha256


def _describe(revision: Revision | None) -> dict | None:
    if revision is None:
        return None
    record = revision.evidence
    return {
        "revision": revision.revision, "recorded_at": revision.recorded_at, "retracted": revision.retracted,
        "observed_at": record.observed_at, "source": record.source, "locator": record.locator,
        "source_sha256": record.source_sha256, "formula": record.subject, "band_gap_ev": str(_band_gap(record)[0]),
    }


def _audit_snapshot(store: MemoryStore, ids: list[str], expected: dict[str, Revision],
                    boundary: str, cutoff: str) -> dict:
    actual_present = 0
    mismatches = []
    for jid in ids:
        actual = store.get(jid, known_at=cutoff)
        actual_present += actual is not None
        if actual != expected.get(jid):
            mismatches.append({"jid": jid, "expected": _describe(expected.get(jid)), "actual": _describe(actual)})
    return {
        "boundary": boundary, "known_at": cutoff, "lookups": len(ids),
        "expected_present": len(expected), "actual_present": actual_present, "mismatches": mismatches,
    }


def _audit_histories(store: MemoryStore, ids: list[str], older: dict[str, Revision],
                     newer: dict[str, Revision], tombstones: dict[str, Revision]) -> dict:
    versions = retractions = 0
    mismatches = []
    for jid in ids:
        actual = store.history(jid)
        expected = tuple(revision for revision in (older.get(jid), newer.get(jid) or tombstones.get(jid))
                         if revision is not None)
        versions += len(actual)
        retractions += sum(revision.retracted for revision in actual)
        if actual != expected:
            mismatches.append({
                "jid": jid, "expected": [_describe(revision) for revision in expected],
                "actual": [_describe(revision) for revision in actual],
            })
    return {"checks": len(ids), "versions": versions, "retractions": retractions, "mismatches": mismatches}


def _baseline(store: MemoryStore, ids: list[str], previous: dict[str, Evidence]) -> dict:
    latest = {}
    for jid in ids:
        revision = store.get(jid)
        if revision is not None:
            latest[jid] = revision.evidence
    shared = sorted(previous.keys() & latest.keys())
    return {
        "lookups": len(ids), "actual_present": len(latest),
        "unexpected_ids": sorted(latest.keys() - previous.keys()),
        "missing_ids": sorted(previous.keys() - latest.keys()),
        "projected_content_changed_ids": [jid for jid in shared if _content(previous[jid]) != _content(latest[jid])],
        "citation_changed_ids": [jid for jid in shared if _citation(previous[jid]) != _citation(latest[jid])],
    }


def _source_changes(older: dict[str, Revision], newer: dict[str, Revision],
                    tombstones: dict[str, Revision]) -> dict:
    diff = {key: [] for key in ("added", "removed", "projected_content_changed", "band_gap_changed",
                               "formula_label_changed", "crystallography_metadata_changed", "provenance_only")}
    diff["added"] = sorted(newer.keys() - older.keys())
    diff["removed"] = sorted(tombstones)
    shared = sorted(older.keys() & newer.keys())
    for jid in shared:
        before = older[jid].evidence
        after = newer[jid].evidence
        old_content = _content(before)
        new_content = _content(after)
        diff["projected_content_changed" if old_content != new_content else "provenance_only"].append(jid)
        if old_content[0] != new_content[0]:
            diff["band_gap_changed"].append(jid)
        if before.subject != after.subject:
            diff["formula_label_changed"].append(jid)
        if any(before.context.get(key) != after.context.get(key)
               for key in ("crystal_system", "spacegroup", "spacegroup_symbol")):
            diff["crystallography_metadata_changed"].append(jid)
    return {
        "counts": {**{key: len(jids) for key, jids in diff.items()}, "shared": len(shared)},
        "examples": {
            key: [{"jid": jid, "before": _describe(older.get(jid)),
                   "after": _describe(newer.get(jid) or tombstones.get(jid))} for jid in jids[:3]]
            for key, jids in diff.items()
        },
    }


def replay(database_path: Path, previous: ReleaseSnapshot, current: ReleaseSnapshot) -> dict:
    """Commit each release as one batch and audit both timelines against the source records."""
    previous_at = timestamp(previous.available_at, "previous publication time")
    current_at = timestamp(current.available_at, "current publication time")
    if previous_at >= current_at:
        raise ValueError("publication times must be strictly increasing")
    older = _index(previous)
    newer = _index(current)
    ids = sorted(older.keys() | newer.keys())
    if database_path.exists():
        raise ValueError(f"replay needs a new database path: {database_path}")

    now = datetime.fromisoformat(previous_at)
    store = MemoryStore(database_path, clock=lambda: now)
    ingested_previous = store.apply_batch(
        EvidenceWrite(evidence=older[jid], expected_revision=0) for jid in sorted(older)
    )
    now = datetime.fromisoformat(current_at)
    changes: list[EvidenceWrite | EvidenceRetraction] = []
    tombstones = {}
    for jid in ids:
        if jid in newer:
            changes.append(EvidenceWrite(evidence=newer[jid], expected_revision=int(jid in older)))
        else:
            locator = f"missing-from-snapshot:{jid}"
            changes.append(EvidenceRetraction(id=jid, expected_revision=1, source=current.source,
                                              locator=locator, source_sha256=current.source_sha256))
            absent = replace(older[jid], source=current.source, locator=locator, source_sha256=current.source_sha256)
            tombstones[jid] = Revision(absent, 2, current_at, True, None)
    ingested_current = store.apply_batch(changes)

    previous_revisions = {jid: Revision(record, 1, previous_at, False, None) for jid, record in older.items()}
    current_revisions = {jid: Revision(record, 1 + int(jid in older), current_at, False, None)
                         for jid, record in newer.items()}
    before_previous = timestamp(datetime.fromisoformat(previous_at) - timedelta(microseconds=1), "known_at")
    before_current = timestamp(datetime.fromisoformat(current_at) - timedelta(microseconds=1), "known_at")
    snapshots = [
        _audit_snapshot(store, ids, {}, "before_previous", before_previous),
        _audit_snapshot(store, ids, previous_revisions, "previous_release", previous.available_at),
        _audit_snapshot(store, ids, previous_revisions, "before_current", before_current),
        _audit_snapshot(store, ids, current_revisions, "current_release", current.available_at),
    ]
    histories = _audit_histories(store, ids, previous_revisions, current_revisions, tombstones)
    return {
        "report_schema": 1,
        "benchmark": "jarvis_release_replay",
        "integrity_passed": not (any(check["mismatches"] for check in snapshots) or histories["mismatches"]),
        "scope": {
            "identifier": "JARVIS calculation ID (JID)",
            "observation_time": "The release day is a surrogate for the unknown calculation observation time.",
            "recording_time": "Each batch uses its publisher's public release timestamp.",
            "removal": "Absence from the later supported band-gap corpus; scientific validity is unassessed.",
            "projected_content_changed": "Change to the numeric band gap, source-supplied labels, or projected metadata.",
            "formula_label_changed": "A string comparison of published labels; physical equivalence is unassessed.",
        },
        "releases": [
            {"doi": release.doi, "available_at": release.available_at, "source_sha256": release.source_sha256,
             "active_records": expected, "revisions_written": len(written),
             "recording_timestamps": sorted({revision.recorded_at for revision in written})}
            for release, expected, written in (
                (previous, len(older), ingested_previous), (current, len(newer), ingested_current)
            )
        ],
        "union_ids": len(ids),
        "changes": _source_changes(previous_revisions, current_revisions, tombstones),
        "snapshots": snapshots,
        "histories": histories,
        "latest_only_baseline_at_previous_release": _baseline(store, ids, older),
    }


def run(data_dir: Path) -> dict:
    inputs = (
        (jarvis.PREVIOUS_RELEASE, jarvis.PREVIOUS_PUBLISHED_AT, sources.JARVIS_PREVIOUS),
        (jarvis.PUBLISHED_RELEASE, jarvis.PUBLISHED_AT, sources.JARVIS),
    )
    snapshots = [
        ReleaseSnapshot(published_at, release.doi, release.sha256,
                        jarvis.read_jarvis(sources.checked_path(data_dir, source), release=release))
        for release, published_at, source in inputs
    ]
    with TemporaryDirectory(prefix="ucde-jarvis-replay-") as directory:
        report = replay(Path(directory) / "jarvis.sqlite", *snapshots)
    report["sources"] = [asdict(source) for _, _, source in inputs]
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(".pilot-data"))
    parser.add_argument("--output", type=Path, help="write the report to a new JSON file")
    args = parser.parse_args()
    if args.output and args.output.exists():
        parser.error(f"output already exists: {args.output}")
    try:
        report = run(args.data_dir)
        encoded = json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(encoded)
        else:
            print(encoded, end="")
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    return 0 if report["integrity_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
