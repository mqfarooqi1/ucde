"""Create two portable receipts from the cached public research datasets."""

import argparse
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ucde import EvidenceWrite, MemoryStore, export_packet, verify_packet

from . import jarvis, sources
from .__main__ import AGICAM_RELEASE, _agicam


def run(data_dir: Path) -> dict:
    """Export one scoped hit from each full corpus into standalone packets."""
    spring = sources.checked_path(data_dir, sources.SPRING)
    winter = sources.checked_path(data_dir, sources.WINTER)
    v7 = jarvis.read_jarvis(sources.checked_path(data_dir, sources.JARVIS_PREVIOUS), release=jarvis.PREVIOUS_RELEASE)
    v8 = jarvis.read_jarvis(sources.checked_path(data_dir, sources.JARVIS))
    prior_ids = {record.id for record in v7}
    if not prior_ids <= {record.id for record in v8}:
        raise ValueError("JARVIS examples require the pinned releases with no removed records")

    with TemporaryDirectory(prefix="ucde-public-receipts-") as directory:
        root = Path(directory)
        cutoff = datetime.fromisoformat(AGICAM_RELEASE)
        wheat = MemoryStore(root / "agicam.db", clock=lambda: cutoff)
        wheat.apply_batch(EvidenceWrite(record) for record in _agicam([spring, winter]))
        agicam = export_packet(
            wheat, "SAVI", known_at=AGICAM_RELEASE, limit=1,
            context={"source_collection": "agicam-17970104", "source_line": "49", "wheat": "spring"},
        )

        cutoff = datetime.fromisoformat(jarvis.PREVIOUS_PUBLISHED_AT)
        materials = MemoryStore(root / "jarvis.db", clock=lambda: cutoff)
        materials.apply_batch(EvidenceWrite(record) for record in v7)
        cutoff = datetime.fromisoformat(jarvis.PUBLISHED_AT)
        materials.apply_batch(EvidenceWrite(record, expected_revision=int(record.id in prior_ids)) for record in v8)
        archived = export_packet(
            materials, "band gap", known_at=jarvis.PREVIOUS_PUBLISHED_AT, context={"jid": "JVASP-6826"}, limit=1,
        )
    return {"agicam-v1-evidence.json": agicam, "jarvis-v7-evidence.json": archived}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(".pilot-data"))
    parser.add_argument("--output-dir", type=Path, required=True, help="existing directory for the new JSON files")
    args = parser.parse_args()
    if not args.output_dir.is_dir():
        parser.error("--output-dir must be an existing directory")
    try:
        for name, packet in run(args.data_dir).items():
            encoded = json.dumps(packet, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
            verified = verify_packet(encoded, expected_sha256=packet["sha256"])
            if len(verified["payload"]["result"]["hits"]) != 1:
                raise ValueError(f"{name} must contain one evidence record")
            with (args.output_dir / name).open("x", encoding="utf-8", newline="\n") as output:
                output.write(encoded)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
