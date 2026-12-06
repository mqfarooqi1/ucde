"""A one-minute tour of evidence receipts on a synthetic wheat trial.

``ucde demo`` records two harvest observations, keeps a receipt for one question, corrects the record the
receipt cites, and then shows that the receipt still replays, how it differs from a new receipt, and that
purging the record breaks it. It reads no user data and no network, and its clock is fixed, so every run
prints the same digests.
"""

from contextlib import closing
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, TextIO

from .model import Evidence, Revision
from .packet import compare_packets, export_packet, replay_packet
from .store import MemoryStore


RECORDED = "2024-08-01T10:00:00Z"
AUGUST_CUTOFF = "2024-08-15T00:00:00Z"
CORRECTED = "2025-03-02T10:00:00Z"
QUESTION = "wheat grain yield"
HARVEST = Evidence(
    id="field-24-row-18", text="Wheat line EX-07 grain yield was 3.8 kg per plot.",
    subject="EX-07", variable="grain yield", method="weighed-harvest", scale="kg/plot",
    observed_at="2024-07-25T15:00:00Z",
    context={
        "trial": "field-24", "environment": "dryland-a",
        "source_collection": "harvest-ledger", "observation_unit": "plot-18",
    },
    source="synthetic://field-24/harvest-export-v1", locator="csv-row:18",
    confidence=0.8, importance=0.8,
)
DRAFT = replace(
    HARVEST, id="field-24-worksheet-9", text="Draft wheat yield estimate for line EX-07.",
    method="visual-estimate", scale="t/ha",
    context={**HARVEST.context, "source_collection": "draft-worksheet"},
    source="synthetic://field-24/draft-worksheet", locator="worksheet:9",
)
CORRECTION = replace(
    HARVEST,
    text="Wheat line EX-07 grain yield was 3.8 kg per plot. Plot location attribution was corrected.",
    context={**HARVEST.context, "environment": "dryland-b"},
    source="synthetic://field-24/reconciliation-v2", locator="correction:7",
)
ONE_CHANGED_HIT = {"before_only": 0, "after_only": 0, "shared": 1, "changed": 1, "unchanged": 0}


class _Clock:
    """A clock the story moves by hand, so every run records the same times."""

    def __init__(self, moment: str) -> None:
        self.moment = datetime.fromisoformat(moment)

    def __call__(self) -> datetime:
        return self.moment


def _receipt(store: MemoryStore, known_at: str) -> dict[str, Any]:
    # The exact method and scale keep the draft visual estimate out of every answer.
    return export_packet(store, QUESTION, known_at=known_at, subject=HARVEST.subject, variable=HARVEST.variable,
                         method=HARVEST.method, scale=HARVEST.scale)


def _replay(store: MemoryStore, receipt: dict[str, Any]) -> dict[str, Any]:
    return replay_packet(store, json.dumps(receipt), expected_sha256=receipt["sha256"])


def _replay_after_purge(store: MemoryStore, clock: _Clock, purged: Revision, receipt: dict[str, Any]) -> dict[str, Any]:
    """Replay a receipt against a copy of the ledger from which one record was purged."""
    with tempfile.TemporaryDirectory(prefix="ucde-demo-") as directory:
        target = Path(directory) / "purged copy.db"
        # Both connections close before the directory is removed, which Windows requires.
        with closing(store._connect()) as source, closing(sqlite3.connect(target)) as copy:
            source.backup(copy)
        purged_copy = MemoryStore(target, clock=clock)
        purged_copy.purge(purged.evidence.id, expected_revision=purged.revision)
        return _replay(purged_copy, receipt)


def _check(holds: bool, reason: str) -> None:
    if not holds:
        raise RuntimeError(f"ucde demo departed from its story: {reason}")


def _citation(revision: Revision) -> str:
    evidence = revision.evidence
    return f"{evidence.id} rev {revision.revision}, {evidence.source}, {evidence.locator}"


def _verdict(report: dict[str, Any]) -> str:
    return "MATCHED" if report["matched"] else "NOT MATCHED"


def _step(number: str, when: str, text: str) -> str:
    return f"{number}  {when:<10}  {text}"


def _more(text: str) -> str:
    return " " * 15 + text


def run_demo(out: TextIO, ledger: Path, *, kept: bool) -> None:
    """Tell the receipt story in ``ledger``, which must be absent or an empty file just claimed for it.

    Every printed digest, count, ID, revision, citation and verdict comes from the objects the library
    returns. An outcome that departs from the story raises RuntimeError, so the demo is also an
    end-to-end check of export, replay, comparison and purge detection.
    """
    clock = _Clock(RECORDED)
    store = MemoryStore(ledger, clock=clock)
    original = store.put(HARVEST)
    store.put(DRAFT)
    august = _receipt(store, AUGUST_CUTOFF)
    august_hits = august["payload"]["result"]["hits"]
    _check(len(august_hits) == 1 and august_hits[0]["revision"]["revision"] == 1,
           "the August receipt should hold exactly 1 hit at revision 1")

    clock.moment = datetime.fromisoformat(CORRECTED)
    corrected = store.put(CORRECTION, expected_revision=original.revision)
    now = _receipt(store, store.recording_watermark())
    replayed = _replay(store, august)
    _check(replayed["matched"], "the August receipt should replay unchanged")
    comparison = compare_packets(json.dumps(august), json.dumps(now))
    _check(comparison["counts"] == ONE_CHANGED_HIT and not comparison["request_changes"],
           "August vs now should differ in exactly one changed hit")
    purged = _replay_after_purge(store, clock, corrected, august)
    _check(not purged["matched"], "the August receipt should not replay after the purge")

    change, = comparison["changed"]
    changes = change["changes"]
    _check("context" in changes["evidence"] and "locator" in changes["citation"] and "revision" in changes["revision"],
           "the correction should change the context, the locator and the revision number")
    environment = changes["evidence"]["context"]
    locator = changes["citation"]["locator"]
    revision = changes["revision"]["revision"]
    subject = original.evidence.subject
    lines = [
        f"UCDE demo: a synthetic wheat trial in a {'new' if kept else 'temporary'} ledger",
        "",
        _step("1", original.recorded_at[:10], f"Harvest export records line {subject} at 3.8 kg per plot"),
        _more(_citation(original)),
        _step("2", AUGUST_CUTOFF[:10], f'An agent answers "What did {subject} yield?" and keeps a receipt'),
        _more(f"sha256 {august['sha256']}"),
        _more(f"{len(august_hits)} hit: the exact method and scale keep the draft visual estimate (t/ha) out"),
        _step("3", corrected.recorded_at[:10],
              f"Reconciliation re-attributes plot 18 to environment {corrected.evidence.context['environment']}"),
        _more(_citation(corrected)),
        _step("4", "now", f"The same question returns revision {change['after']['revision']}. New receipt:"),
        _more(f"sha256 {now['sha256']}"),
        _step("5", "replay", f"August receipt: {_verdict(replayed)}. "
                             f"The ledger still reproduces what was known on {AUGUST_CUTOFF[:10]}."),
        _step("6", "compare", f"August vs now: {comparison['counts']['changed']} changed hit. environment "
                              f"{environment['before']['environment']} -> {environment['after']['environment']},"),
        _more(f"locator {locator['before']} -> {locator['after']}, "
              f"revision {revision['before']} -> {revision['after']}"),
        _step("7", "purge", f"After purging {corrected.evidence.id} (on a copy), "
                            f"the August receipt: {_verdict(purged)}."),
        _more("Deleted history shows up for anyone who replays a receipt."),
        "",
        "The ledger stays at the --db path. Serve it read-only to AI agents with: ucde --db PATH mcp"
        if kept else "Keep the ledger with: ucde --db ucde-demo.db demo",
    ]
    for line in lines:
        print(line, file=out)
