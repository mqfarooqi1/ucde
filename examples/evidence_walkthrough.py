"""Reconstruct a synthetic archived trial packet and query a separate assay ledger."""

import json
import tempfile
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from ucde import Evidence, MemoryStore


def _packet(result) -> list[dict]:
    packet = []
    for hit in result.hits:
        revision = hit.revision
        record = revision.evidence
        packet.append({
            "id": record.id,
            "revision": revision.revision,
            "observation": record.text,
            "observed_at": record.observed_at,
            "recorded_at": revision.recorded_at,
            "source": record.source,
            "locator": record.locator,
            "method": record.method,
            "scale": record.scale,
            "context": record.context,
        })
    return packet


def walkthrough() -> dict:
    with tempfile.TemporaryDirectory(prefix="ucde-walkthrough-") as directory:
        now = datetime.fromisoformat("2024-08-01T10:00:00+00:00")
        wheat = MemoryStore(Path(directory) / "wheat.sqlite", clock=lambda: now)
        assay = MemoryStore(Path(directory) / "assay.sqlite", clock=lambda: now)

        original = Evidence(
            id="field-24-row-18", text="Wheat line EX-07 grain yield was 3.8 kg per plot.",
            subject="EX-07", variable="grain yield", method="weighed-harvest",
            scale="kg/plot", observed_at="2024-07-25T15:00:00Z",
            context={
                "trial": "field-24", "environment": "dryland-a",
                "source_collection": "harvest-ledger", "observation_unit": "plot-18",
            },
            source="synthetic://field-24/harvest-export-v1", locator="csv-row:18",
            confidence=0.8, importance=0.8,
        )
        wheat.put(original)
        wheat.put(replace(
            original, id="field-24-worksheet-9", text="Draft wheat yield estimate for line EX-07.",
            method="visual-estimate", scale="t/ha",
            context={**original.context, "source_collection": "draft-worksheet"},
            source="synthetic://field-24/draft-worksheet", locator="worksheet:9",
        ))

        archived_cutoff = "2024-08-15T00:00:00Z"
        now = datetime.fromisoformat("2025-03-02T10:00:00+00:00")
        corrected = replace(
            original,
            text="Wheat line EX-07 grain yield was 3.8 kg per plot. Plot location attribution was corrected.",
            context={**original.context, "environment": "dryland-b"},
            source="synthetic://field-24/reconciliation-v2", locator="correction:7",
        )
        wheat.put(corrected, expected_revision=1)
        wheat_selectors = {
            "subject": original.subject, "variable": original.variable,
            "method": original.method, "scale": original.scale,
            "observed_before": "2024-08-01T00:00:00Z",
        }
        archived = wheat.search(
            "wheat grain yield", context=original.context, known_at=archived_cutoff, **wheat_selectors,
        )
        previous_scope = wheat.search("wheat grain yield", context=original.context, **wheat_selectors)
        corrected_scope = wheat.search("wheat grain yield", context=corrected.context, **wheat_selectors)

        reference = Evidence(
            id="reference-slide-07", text="Reference slide fluorescence verification was recorded.",
            subject="reference-slide-07", variable="reference fluorescence",
            method="reader-a", scale="RFU", observed_at="2025-02-18T14:00:00Z",
            context={"trial": "instrument-verification", "source_collection": "instrument-log"},
            source="synthetic://assay/verification-records", locator="verification:07",
        )
        assay.put(reference)
        assay_results = assay.search(
            "reference fluorescence", context=reference.context, subject=reference.subject,
            variable=reference.variable, method=reference.method, scale=reference.scale,
        )
        return {
            "fixture": "synthetic",
            "wheat": {
                "archived_recording_cutoff": archived_cutoff,
                "archived_packet": _packet(archived),
                "current_packet_with_archived_scope": _packet(previous_scope),
                "current_packet_with_corrected_scope": _packet(corrected_scope),
            },
            "assay": _packet(assay_results),
        }


if __name__ == "__main__":
    print(json.dumps(walkthrough(), indent=2, default=datetime.isoformat))
