"""Portable receipts for scoped historical evidence searches."""

from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
from hmac import compare_digest
import json
import re
from typing import Any

from .model import Evidence, ValidationError, bounded_integer, checked_context, checked_text, timestamp, validated_evidence
from .ranking import STRATEGIES
from .store import MAX_REVISION, MemoryStore


PACKET_FORMAT = "ucde.evidence-packet.v1"
PACKET_MAX_BYTES = 128 * 1024 * 1024
PACKET_STRATEGIES = STRATEGIES - {"dense"}
_CITATION_FIELDS = {"source", "locator", "source_sha256"}


class DigestMismatchError(ValidationError):
    """An intact packet that is not the one an independently obtained digest names."""


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _digest(document: dict[str, Any]) -> str:
    try:
        return sha256(_canonical_json(document).encode("utf-8")).hexdigest()
    except (ValueError, RecursionError) as error:
        raise ValidationError("packet must contain finite JSON values and valid Unicode") from error


def _checked_digest(value: object, name: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-fA-F]{64}", value) is None:
        raise ValidationError(f"{name} must be a 64-character hexadecimal digest")
    return value.lower()


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError("packet JSON contains a duplicate object key")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValidationError(f"packet JSON contains an invalid number: {value}")


def _fields(value: object, fields: set[str], name: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise ValidationError(f"invalid packet {name} fields")
    return value


def _validate_payload(payload: object) -> None:
    body = _fields(payload, {"request", "result"}, "payload")
    request = _fields(body["request"], {
        "query", "known_at", "observed_after", "observed_before", "target_at", "context", "subject",
        "variable", "method", "scale", "strategy", "limit", "candidate_limit",
    }, "request")
    known = timestamp(request["known_at"], "known_at")
    if request["query"] != "":
        checked_text(request["query"], "query", 4096)
    limit = bounded_integer(request["limit"], "limit", 1, 200)
    result = _fields(body["result"], {"hits", "lexical_candidates", "dense_candidates", "vector_scan_truncated"}, "result")
    if not isinstance(result["hits"], list) or len(result["hits"]) > limit:
        raise ValidationError("invalid packet hits")
    seen_ids: set[str] = set()
    for item in result["hits"]:
        hit = _fields(item, {"revision", "score", "lexical_rank", "dense_similarity", "temporal", "quality"}, "hit")
        revision = _fields(hit["revision"], {"evidence", "revision", "recorded_at", "retracted", "restored_from"}, "revision")
        number = bounded_integer(revision["revision"], "revision", 1, MAX_REVISION)
        restored = revision["restored_from"]
        if restored is not None and (type(restored) is not int or not 1 <= restored < number):
            raise ValidationError("restored_from must name an earlier revision")
        if revision["retracted"] is not False or timestamp(revision["recorded_at"], "recorded_at") > known:
            raise ValidationError("packet record must be active at the recording cutoff")
        evidence = _fields(revision["evidence"], {
            "id", "text", "subject", "variable", "method", "scale", "observed_at", "source", "locator",
            "context", "confidence", "importance", "source_sha256",
        }, "evidence")
        validated_evidence(Evidence(**evidence))
        identifier = evidence["id"]
        if identifier in seen_ids:
            raise ValidationError(f"duplicate evidence ID in packet: {identifier}")
        seen_ids.add(identifier)


def export_packet(
    store: MemoryStore, query: str, *, known_at: datetime | str,
    context: dict[str, str] | None = None, subject: str | None = None, variable: str | None = None,
    method: str | None = None, scale: str | None = None, observed_after: datetime | str | None = None,
    observed_before: datetime | str | None = None, target_at: datetime | str | None = None,
    strategy: str = "adaptive", limit: int = 10, candidate_limit: int = 200,
) -> dict[str, Any]:
    """Capture the ordered results of one text search at an explicit recording cutoff."""
    if not isinstance(strategy, str) or strategy not in PACKET_STRATEGIES:
        raise ValidationError("evidence packets require a text search strategy")
    known = timestamp(known_at, "known_at")
    lower = timestamp(observed_after, "observed_after") if observed_after is not None else None
    upper = timestamp(observed_before, "observed_before") if observed_before is not None else None
    target = timestamp(target_at, "target_at") if target_at is not None else None
    scope = checked_context(context) if context is not None else {}
    result = asdict(store.search(
        query, known_at=known, context=scope, subject=subject, variable=variable, method=method, scale=scale,
        observed_after=lower, observed_before=upper, target_at=target, strategy=strategy,
        limit=limit, candidate_limit=candidate_limit,
    ))
    result["hits"] = list(result["hits"])
    for hit in result["hits"]:
        evidence = hit["revision"]["evidence"]
        del evidence["embedding"], evidence["embedding_space"]
    request = {
        "query": query, "known_at": known, "observed_after": lower, "observed_before": upper, "target_at": target,
        "context": scope, "subject": subject, "variable": variable, "method": method,
        "scale": scale, "strategy": strategy, "limit": limit, "candidate_limit": candidate_limit,
    }
    document = {"format": PACKET_FORMAT, "payload": {"request": request, "result": result}}
    return {**document, "sha256": _digest(document)}


def verify_packet(raw: bytes | str, *, expected_sha256: str | None = None) -> dict[str, Any]:
    """Read a packet and verify its content digest, optionally against an independent digest."""
    if not isinstance(raw, (bytes, str)):
        raise ValidationError("packet input must be UTF-8 bytes or text")
    try:
        if len(raw) > PACKET_MAX_BYTES or (isinstance(raw, str) and len(raw.encode("utf-8")) > PACKET_MAX_BYTES):
            raise ValidationError("packet exceeds the input size limit")
        text = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw.removeprefix("\ufeff")
        envelope = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    except ValidationError:
        raise
    except (ValueError, RecursionError) as error:
        raise ValidationError("packet must be valid UTF-8 JSON") from error
    envelope = _fields(envelope, {"format", "payload", "sha256"}, "envelope")
    if envelope["format"] != PACKET_FORMAT:
        raise ValidationError("unsupported evidence packet format")
    payload = envelope["payload"]
    stored = _checked_digest(envelope["sha256"], "packet digest")
    actual = _digest({"format": PACKET_FORMAT, "payload": payload})
    if not compare_digest(stored, actual):
        raise ValidationError("packet content digest does not match")
    if expected_sha256 is not None and not compare_digest(_checked_digest(expected_sha256, "expected digest"), actual):
        raise DigestMismatchError("packet digest does not match the expected digest")
    _validate_payload(payload)
    return envelope


def _comparison_input(raw: bytes | str, expected_sha256: str | None, side: str) -> dict[str, Any]:
    try:
        return verify_packet(raw, expected_sha256=expected_sha256)
    except ValidationError as error:
        raise ValidationError(f"{side} packet: {error}") from error


def _positioned_hits(packet: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        hit["revision"]["evidence"]["id"]: {"position": position, **hit}
        for position, hit in enumerate(packet["payload"]["result"]["hits"], start=1)
    }


def _packet_reference(packet: dict[str, Any]) -> dict[str, str]:
    request = packet["payload"]["request"]
    return {
        "sha256": packet["sha256"].lower(), "known_at": request["known_at"],
        "effective_observed_before": request["observed_before"] or request["known_at"],
    }


def _hit_reference(hit: dict[str, Any]) -> dict[str, Any]:
    revision = hit["revision"]
    evidence = revision["evidence"]
    return {
        "id": evidence["id"], "position": hit["position"], "revision": revision["revision"],
        "source": evidence["source"], "locator": evidence["locator"], "source_sha256": evidence["source_sha256"],
    }


def _field_changes(before: dict[str, Any], after: dict[str, Any], fields: set[str]) -> dict[str, Any]:
    return {
        field: {"before": before[field], "after": after[field]}
        for field in sorted(fields) if _canonical_json(before[field]) != _canonical_json(after[field])
    }


def _hit_changes(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    old_revision, new_revision = before["revision"], after["revision"]
    old_evidence, new_evidence = old_revision["evidence"], new_revision["evidence"]
    categories = {
        "evidence": _field_changes(old_evidence, new_evidence, old_evidence.keys() - _CITATION_FIELDS - {"id"}),
        "citation": _field_changes(old_evidence, new_evidence, _CITATION_FIELDS),
        "revision": _field_changes(old_revision, new_revision, old_revision.keys() - {"evidence"}),
        "ranking": _field_changes(before, after, before.keys() - {"revision"}),
    }
    return {name: changes for name, changes in categories.items() if changes}


def _compare_verified(earlier: dict[str, Any], later: dict[str, Any]) -> dict[str, Any]:
    original = _positioned_hits(earlier)
    updated = _positioned_hits(later)
    before_only = [_hit_reference(original[key]) for key in sorted(original.keys() - updated.keys())]
    after_only = [_hit_reference(updated[key]) for key in sorted(updated.keys() - original.keys())]
    changed = []
    unchanged = []
    for identifier in sorted(original.keys() & updated.keys()):
        old_hit, new_hit = original[identifier], updated[identifier]
        changes = _hit_changes(old_hit, new_hit)
        if changes:
            changed.append({
                "id": identifier, "before": _hit_reference(old_hit), "after": _hit_reference(new_hit), "changes": changes,
            })
        else:
            unchanged.append(identifier)
    old_request, new_request = earlier["payload"]["request"], later["payload"]["request"]
    return {
        "format": "ucde.evidence-comparison.v1",
        "before": _packet_reference(earlier), "after": _packet_reference(later),
        "request_changes": _field_changes(old_request, new_request, old_request.keys() - {"known_at"}),
        "counts": {
            "before_only": len(before_only), "after_only": len(after_only), "shared": len(changed) + len(unchanged),
            "changed": len(changed), "unchanged": len(unchanged),
        },
        "before_only": before_only, "after_only": after_only, "changed": changed, "unchanged": unchanged,
    }


def compare_packets(
    before: bytes | str, after: bytes | str, *,
    before_sha256: str | None = None, after_sha256: str | None = None,
) -> dict[str, Any]:
    """Verify two packets and describe differences among the records they returned."""
    earlier = _comparison_input(before, before_sha256, "before")
    later = _comparison_input(after, after_sha256, "after")
    return _compare_verified(earlier, later)


def replay_packet(
    store: MemoryStore, raw: bytes | str, *, expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Rerun a verified packet's exact search and compare it with the retained ledger."""
    archived = verify_packet(raw, expected_sha256=expected_sha256)
    replayed = export_packet(store, **archived["payload"]["request"])
    original_result = archived["payload"]["result"]
    replayed_result = replayed["payload"]["result"]
    return {
        "format": "ucde.evidence-replay.v1",
        "matched": compare_digest(archived["sha256"].lower(), replayed["sha256"]),
        "comparison": _compare_verified(archived, replayed),
        "result_changes": _field_changes(original_result, replayed_result, original_result.keys() - {"hits"}),
    }
