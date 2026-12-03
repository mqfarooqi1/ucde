"""Query public AGIcam wheat observations in a temporary UCDE ledger."""

import argparse
import csv
import hashlib
import io
import json
import math
import tempfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from ucde import Evidence, MemoryStore


DOI = "10.5281/zenodo.17970104"
COLLECTION = "agicam-17970104"
DATA_DIR = Path(__file__).resolve().parent / "data"
HEADER = (
    "date", "timepoint", "wheat", "sensor", "variety", "rep_var", "rep_pic", "vi",
    "max", "mean", "median", "std", "p95", "p90", "p85", "avg_air_temp", "humidity",
    "avg_soil_temp_8_in", "precip", "solar_rad", "heading_date", "yield_kg/ha",
)


@dataclass(frozen=True)
class PublishedCSV:
    wheat: str
    name: str
    md5: str

    @property
    def url(self) -> str:
        return f"https://zenodo.org/records/17970104/files/{self.name}?download=1"


PUBLISHED_FILES = {
    "spring": PublishedCSV("spring", "Spring_wheat_data.csv", "268d9b633b40e41ac3d1847e14fcd802"),
    "winter": PublishedCSV("winter", "Winter_wheat_data.csv", "ea1ccb9fe9042c45e6791520246e04d4"),
}


def day_boundary(day: date) -> str:
    # SQLite needs a timestamp key. Midnight is an encoding of the day label.
    return f"{day.isoformat()}T00:00:00Z"


def read_evidence(path: Path, published: PublishedCSV, *, excerpt: bool = False) -> list[Evidence]:
    """Read original rows or the annotated example excerpt with explicit source provenance."""
    raw = path.read_bytes()
    if not excerpt and hashlib.md5(raw, usedforsecurity=False).hexdigest() != published.md5:
        raise ValueError(f"{path.name} does not match the published MD5 for {published.name}")
    sha256 = hashlib.sha256(raw).hexdigest()
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    expected_header = ("source_line", *HEADER) if excerpt else HEADER
    if tuple(reader.fieldnames or ()) != expected_header:
        raise ValueError(f"{path.name} does not have the expected AGIcam columns")

    evidence = []
    previous_line = 1
    for fields in reader:
        try:
            if None in fields or any(value is None for value in fields.values()):
                raise ValueError("row width differs from the header")
            line = int(fields["source_line"]) if excerpt else reader.line_num
            capture_day = datetime.strptime(fields["date"], "%m/%d/%y").date()
            hour = int(fields["timepoint"])
            if line <= previous_line or fields["wheat"] != published.wheat or not 0 <= hour <= 23:
                raise ValueError("invalid source line, crop type, or capture hour")
            if not all(fields[key] for key in ("sensor", "variety", "rep_var", "rep_pic", "vi")):
                raise ValueError("missing observation identity")
            mean = fields["mean"]
            missing = mean.casefold() in {"", "na", "nan"}
            if not missing and not math.isfinite(float(mean)):
                raise ValueError("mean must be finite or marked missing")
        except ValueError as error:
            raise ValueError(f"{path.name}:{reader.line_num}: {error}") from error
        previous_line = line
        context = {
            key: fields[key] for key in ("wheat", "sensor", "rep_var", "rep_pic", "vi")
        } | {
            "capture_date": capture_day.isoformat(),
            "capture_hour": fields["timepoint"],
            "observation_time_precision": "day",
            "observation_time_encoding": "calendar_day_utc_boundary",
            "published_doi": DOI,
            "source_collection": COLLECTION,
            "source_file": published.name,
            "source_line": str(line),
            "publisher_md5": published.md5,
            "source_integrity": "published_excerpt" if excerpt else "published_md5_verified",
        }
        if excerpt:
            context["local_excerpt_sha256"] = sha256
        mean_description = "mean missing in source" if missing else f"mean {mean}"
        evidence.append(Evidence(
            id=f"{COLLECTION}-{published.wheat}-{line}",
            text=f"AGIcam {published.wheat} wheat vegetation index {fields['vi']} {mean_description}.",
            subject=fields["variety"],
            variable=f"{fields['vi']} mean",
            method="AGIcam image vegetation index",
            scale="dimensionless",
            observed_at=day_boundary(capture_day),
            source=published.url,
            locator=f"{published.name}:line:{line}",
            context=context,
            source_sha256=None if excerpt else sha256,
        ))
    return evidence


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spring-csv", type=Path, help="Original publisher CSV on disk")
    parser.add_argument("--winter-csv", type=Path, help="Original publisher CSV on disk")
    parser.add_argument("--wheat", choices=PUBLISHED_FILES)
    parser.add_argument("--sensor")
    parser.add_argument("--variety")
    parser.add_argument("--rep-var")
    parser.add_argument("--rep-pic")
    parser.add_argument("--vi", type=str.upper)
    parser.add_argument("--through", type=date.fromisoformat, help="Inclusive capture-day cutoff")
    parser.add_argument("--query", default="vegetation index")
    parser.add_argument("--limit", type=int, default=10)
    options = parser.parse_args()

    supplied = {"spring": options.spring_csv, "winter": options.winter_csv}
    excerpt = not any(supplied.values())
    if not excerpt and options.wheat and supplied[options.wheat] is None:
        parser.error("the requested wheat type requires its original CSV")
    context = {key: getattr(options, key) for key in ("wheat", "sensor", "rep_var", "rep_pic", "vi")
               if getattr(options, key) is not None}
    through = day_boundary(options.through) if options.through else None
    try:
        records = []
        for wheat, published in PUBLISHED_FILES.items():
            path = DATA_DIR / f"agicam_{wheat}_excerpt.csv" if excerpt else supplied[wheat]
            if path is not None:
                records.extend(read_evidence(path, published, excerpt=excerpt))
        eligible = [
            evidence for evidence in records
            if all(evidence.context.get(key) == value for key, value in context.items())
            and (options.variety is None or options.variety == evidence.subject)
            and (through is None or evidence.observed_at <= through)
        ]
        # Supply a fixed relevance reference derived from the selected dates.
        reference_day = through or max((item.observed_at for item in eligible), default=None)
        with tempfile.TemporaryDirectory(prefix="ucde-agicam-") as directory:
            store = MemoryStore(Path(directory) / "evidence.sqlite")
            for record in eligible:
                store.put(record)
            result = store.search(
                options.query, context=context, subject=options.variety,
                observed_before=reference_day, limit=options.limit,
            )
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))
    report = {
        "dataset_doi": DOI,
        "input_kind": "published_excerpt" if excerpt else "verified_original_csv",
        "parsed_observations": len(records),
        "imported_observations": len(eligible),
        "hits": [
            {
                "id": hit.revision.evidence.id,
                "text": hit.revision.evidence.text,
                "subject": hit.revision.evidence.subject,
                "variable": hit.revision.evidence.variable,
                "source": hit.revision.evidence.source,
                "locator": hit.revision.evidence.locator,
                "source_sha256": hit.revision.evidence.source_sha256,
                "context": hit.revision.evidence.context,
            }
            for hit in result.hits
        ],
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
