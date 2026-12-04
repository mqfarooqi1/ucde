"""Package a verified historical archive as an attached RO-Crate."""

from contextlib import suppress
from dataclasses import asdict
from datetime import date
import json
from pathlib import Path
from shutil import copyfileobj
from urllib.parse import urlsplit

from .archive import verify_archive
from .model import LedgerCheckpoint, ValidationError, checked_sha256, checked_text
from .provenance import write_provenance


_PROFILE = "https://w3id.org/ro/crate/1.2"
_DESCRIPTOR = "ro-crate-metadata.json"
_HISTORY = "history.jsonl"
_CHECKPOINT = "checkpoint.json"
_PROVENANCE = "provenance.jsonld"
_DATA_FILES = (
    (_HISTORY, "UCDE history archive", "application/x-ndjson"),
    (_CHECKPOINT, "Ledger checkpoint receipt", "application/json"),
    (_PROVENANCE, "W3C PROV-O provenance graph", "application/ld+json"),
)


def _publication_date(value: str) -> str:
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except (TypeError, ValueError):
        pass
    raise ValidationError("date_published must be a calendar date in YYYY-MM-DD format")


def _metadata(name: str, description: str, date_published: str, license: str) -> dict[str, object]:
    root: dict[str, object] = {
        "@id": "./", "@type": "Dataset", "name": name, "description": description,
        "datePublished": date_published, "license": license,
        "hasPart": [{"@id": path} for path, _, _ in _DATA_FILES],
    }
    graph: list[dict[str, object]] = [
        {"@id": _DESCRIPTOR, "@type": "CreativeWork", "about": {"@id": "./"}, "conformsTo": {"@id": _PROFILE}},
        root,
    ]
    for path, label, media_type in _DATA_FILES:
        graph.append({"@id": path, "@type": "File", "name": label, "encodingFormat": media_type})
    if license.startswith(("https://", "http://")) and not any(character.isspace() for character in license):
        try:
            linked_license = bool(urlsplit(license).hostname)
        except ValueError:
            linked_license = False
        if linked_license:
            root["license"] = {"@id": license}
            graph.append({
                "@id": license, "@type": "CreativeWork", "name": license,
                "description": "Usage terms supplied for this research package.",
            })
    return {"@context": f"{_PROFILE}/context", "@graph": graph}


def _write_json(path: Path, value: dict) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as output:
        json.dump(value, output, ensure_ascii=False, allow_nan=False, indent=2)
        output.write("\n")


def create_crate(
    archive_path: str | Path, destination: str | Path, *, expected_sha256: str,
    name: str, description: str, date_published: str, license: str,
) -> LedgerCheckpoint:
    """Copy an anchored archive into a new RO-Crate with a detached provenance graph."""
    expected = checked_sha256(expected_sha256, "expected_sha256")
    metadata = _metadata(
        checked_text(name, "name"), checked_text(description, "description", 16384),
        _publication_date(date_published), checked_text(license, "license", 4096),
    )
    output = Path(destination)
    output.mkdir()
    try:
        history = output / _HISTORY
        with Path(archive_path).open("rb") as source, history.open("xb") as package_archive:
            copyfileobj(source, package_archive)
        receipt = verify_archive(history, expected_sha256=expected)
        if receipt.matched is not True:
            raise ValidationError("archive digest does not match the expected checkpoint")
        write_provenance(history, output / _PROVENANCE)
        _write_json(output / _CHECKPOINT, asdict(receipt))
        _write_json(output / _DESCRIPTOR, metadata)
    except BaseException:
        for filename in (_HISTORY, _PROVENANCE, _CHECKPOINT, _DESCRIPTOR):
            with suppress(OSError):
                (output / filename).unlink()
        with suppress(OSError):
            output.rmdir()
        raise
    return receipt
