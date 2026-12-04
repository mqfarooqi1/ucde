"""Deterministic PROV-O projection of retained UCDE revision history."""

from collections.abc import Iterator
from hashlib import sha256
import json
from pathlib import Path
from typing import BinaryIO

from .archive import CHECKPOINT_FORMAT, _normalized_timestamp, _read_frame, _revision_key, checkpoint_line
from .model import ValidationError, checked_sha256, checked_text


_CONTEXT = {
    "prov": "http://www.w3.org/ns/prov#",
    "ucde": "https://github.com/mqfarooqi1/ucde#",
    "xsd": "http://www.w3.org/2001/XMLSchema#",
}
_HISTORY = "history.jsonl"


def _reference(identifier: str) -> dict[str, str]:
    return {"@id": identifier}


def _date_time(value: str) -> dict[str, str]:
    return {"@value": value, "@type": "xsd:dateTime"}


def _citation(payload: dict[str, object]) -> tuple[str, dict[str, object]]:
    source = checked_text(payload.get("source"), "archive citation source")
    locator = checked_text(payload.get("locator"), "archive citation locator")
    digest = payload.get("source_sha256")
    if digest is not None:
        checked_sha256(digest, "archive citation digest")
    identifier = "#citation-" + sha256(checkpoint_line((source, locator, digest))).hexdigest()
    entity: dict[str, object] = {
        "@id": identifier, "@type": "prov:Entity", "ucde:source": source, "ucde:locator": locator,
    }
    if isinstance(digest, str):
        entity["ucde:sourceSha256"] = digest
    return identifier, entity


def _archive_entities(source: BinaryIO) -> Iterator[dict[str, object]]:
    header = _read_frame(source)
    if header is None or len(header[1]) != 2 or header[1][0] != CHECKPOINT_FORMAT:
        raise ValidationError("provenance requires a UCDE history archive")
    cutoff = _normalized_timestamp(header[1][1], "archive cutoff")
    yield {"@id": _HISTORY, "@type": "prov:Collection", "ucde:knownAt": _date_time(cutoff)}

    current_id: str | None = None
    observation_id = revision_prefix = ""
    retained_revisions: set[int] = set()
    while frame := _read_frame(source):
        _, values = frame
        identifier, revision = _revision_key(values, cutoff)
        _, _, recorded, observed, retracted, restored, payload, _, _ = values
        if identifier != current_id:
            current_id = identifier
            token = sha256(identifier.encode("utf-8")).hexdigest()
            observation_id = f"#observation-{token}"
            revision_prefix = f"#revision-{token}-"
            retained_revisions.clear()
            yield {"@id": observation_id, "@type": "prov:Entity", "ucde:observationId": identifier}

        citation_id, citation = _citation(json.loads(payload))
        yield citation
        derivations = [_reference(citation_id)]
        entity: dict[str, object] = {
            "@id": f"{revision_prefix}{revision}",
            "@type": "prov:Entity",
            "@reverse": {"prov:hadMember": _reference(_HISTORY)},
            "prov:specializationOf": _reference(observation_id),
            "prov:generatedAtTime": _date_time(recorded),
            "prov:wasDerivedFrom": derivations,
            "ucde:revision": revision,
            "ucde:observedAt": _date_time(observed),
            "ucde:retracted": bool(retracted),
        }
        if restored is not None:
            entity["ucde:restoredFromRevision"] = restored
            if restored in retained_revisions:
                origin = _reference(f"{revision_prefix}{restored}")
                entity["ucde:restoredFrom"] = origin
                derivations.append(origin)
        elif revision - 1 in retained_revisions:
            entity["prov:wasRevisionOf"] = _reference(f"{revision_prefix}{revision - 1}")
        yield entity
        retained_revisions.add(revision)


def write_provenance(archive_path: Path, destination: Path) -> None:
    """Stream the provenance graph of an independently verified history archive."""
    with archive_path.open("rb") as source, destination.open("x", encoding="utf-8", newline="\n") as output:
        context = json.dumps(_CONTEXT, ensure_ascii=False, separators=(",", ":"))
        output.write(f'{{"@context":{context},"@graph":[\n')
        for index, entity in enumerate(_archive_entities(source)):
            if index:
                output.write(",\n")
            output.write(json.dumps(entity, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
        output.write("\n]}\n")
