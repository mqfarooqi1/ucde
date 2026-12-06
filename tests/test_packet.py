import hashlib
import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ucde import Evidence, MemoryStore, ValidationError, compare_packets, export_packet, replay_packet, verify_packet
from ucde.packet import DigestMismatchError


EARLY = "2025-03-01T00:00:00Z"
LATE = "2025-04-01T00:00:00Z"


class EvidencePacketTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = datetime.fromisoformat(EARLY)
        self.store = MemoryStore(Path(directory.name) / "evidence.sqlite", clock=lambda: self.now)
        self.original = self.store.put(Evidence(
            id="sample-1", text="Initial field measurement, 81 cm", subject="W-017", variable="height",
            method="ruler", scale="cm", observed_at=EARLY, source="archive.csv", locator="row:18",
            context={"trial": "T-4", "site": "north"}, source_sha256="a" * 64,
            embedding=[1.0, 2.0], embedding_space="local-model",
        ))

    def export(self, known_at: str = EARLY) -> dict:
        return export_packet(self.store, "measurement", known_at=known_at, context={"site": "north"},
                             observed_after=EARLY, limit=4)

    def test_packet_pins_query_and_citation_across_later_writes(self) -> None:
        before = self.export()
        self.now = datetime.fromisoformat(LATE)
        self.store.put(replace(self.original.evidence, text="Corrected measurement, 79 cm", locator="row:24"),
                       expected_revision=self.original.revision)

        self.assertEqual(before, self.export("2025-03-01T10:00:00+10:00"))
        self.assertEqual(before["format"], "ucde.evidence-packet.v1")
        self.assertEqual(before["payload"]["request"]["known_at"], "2025-03-01T00:00:00.000000Z")
        self.assertEqual(before["payload"]["request"]["context"], {"site": "north"})
        hit, = before["payload"]["result"]["hits"]
        self.assertEqual(hit["revision"]["revision"], 1)
        self.assertEqual(hit["revision"]["evidence"]["locator"], "row:18")
        self.assertEqual(hit["revision"]["evidence"]["source_sha256"], "a" * 64)
        self.assertNotIn("embedding", hit["revision"]["evidence"])
        self.assertNotIn("embedding_space", hit["revision"]["evidence"])
        self.assertEqual(self.export(LATE)["payload"]["result"]["hits"][0]["revision"]["revision"], 2)
        self.assertEqual(verify_packet(json.dumps(before).encode("utf-8")), before)

    def test_hash_ignores_layout_but_detects_citation_changes(self) -> None:
        packet = self.export()
        receipt = packet["sha256"]
        self.assertEqual(verify_packet(json.dumps(packet, indent=4, sort_keys=True), expected_sha256=receipt), packet)
        signed = {"format": packet["format"], "payload": packet["payload"]}
        canonical = json.dumps(signed, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(hashlib.sha256(canonical).hexdigest(), receipt)

        packet["payload"]["result"]["hits"][0]["revision"]["evidence"]["locator"] = "row:999"
        with self.assertRaisesRegex(ValidationError, "digest"):
            verify_packet(json.dumps(packet))
        signed["payload"] = packet["payload"]
        canonical = json.dumps(signed, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        packet["sha256"] = hashlib.sha256(canonical).hexdigest()
        with self.assertRaisesRegex(ValidationError, "expected"):
            verify_packet(json.dumps(packet), expected_sha256=receipt)

    def test_expected_digest_mismatch_has_its_own_validation_error(self) -> None:
        packet = self.export()
        with self.assertRaises(DigestMismatchError) as caught:
            verify_packet(json.dumps(packet), expected_sha256="0" * 64)
        self.assertIsInstance(caught.exception, ValidationError)
        self.assertEqual(str(caught.exception), "packet digest does not match the expected digest")
        tampered = json.loads(json.dumps(packet))
        tampered["payload"]["result"]["hits"][0]["revision"]["evidence"]["text"] = "Edited"
        with self.assertRaises(ValidationError) as caught:
            verify_packet(json.dumps(tampered), expected_sha256=packet["sha256"])
        self.assertNotIsInstance(caught.exception, DigestMismatchError)

    def test_empty_packet_and_strict_json(self) -> None:
        packet = self.export("2025-02-28T23:59:59Z")
        self.assertEqual(packet["payload"]["result"]["hits"], [])
        self.assertEqual(verify_packet(json.dumps(packet)), packet)
        raw = json.dumps(packet)
        for malformed in (
            raw.replace('"payload":', '"payload": null, "payload":', 1),
            raw.replace('"limit": 4', '"limit": NaN', 1),
            raw.replace('"limit": 4', '"limit": 1e999', 1),
            raw.replace('"measurement"', '"\\ud800"', 1),
            raw.replace("ucde.evidence-packet.v1", "ucde.evidence-packet.v99", 1),
        ):
            with self.subTest(malformed=malformed), self.assertRaises(ValidationError):
                verify_packet(malformed)

    def test_export_requires_a_timezone_aware_recording_cutoff(self) -> None:
        with self.assertRaisesRegex(ValidationError, "known_at"):
            self.export("2025-03-01")
        packet = export_packet(self.store, "", known_at=datetime(2025, 3, 1, tzinfo=timezone.utc))
        self.assertEqual(len(packet["payload"]["result"]["hits"]), 1)
        with self.assertRaisesRegex(ValidationError, "text search"):
            export_packet(self.store, "", known_at=EARLY, strategy="dense")

    def test_valid_digest_does_not_make_a_malformed_record_a_packet(self) -> None:
        packet = self.export()
        packet["payload"]["result"]["hits"][0]["revision"]["evidence"].pop("locator")
        document = {"format": packet["format"], "payload": packet["payload"]}
        canonical = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        packet["sha256"] = hashlib.sha256(canonical).hexdigest()
        with self.assertRaisesRegex(ValidationError, "evidence fields"):
            verify_packet(json.dumps(packet))

    def test_valid_digest_does_not_make_an_impossible_revision_a_packet(self) -> None:
        # Replay reports carry these numbers, and their schema requires a revision of at least 1.
        for number, restored_from in ((0, None), (True, None), (2**63, None), (1, 1), (3, 0), (3, 3)):
            with self.subTest(revision=number, restored_from=restored_from):
                packet = self.export()
                record = packet["payload"]["result"]["hits"][0]["revision"]
                record["revision"], record["restored_from"] = number, restored_from
                document = {"format": packet["format"], "payload": packet["payload"]}
                canonical = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
                packet["sha256"] = hashlib.sha256(canonical).hexdigest()
                with self.assertRaisesRegex(ValidationError, "revision|restored_from"):
                    verify_packet(json.dumps(packet))

    def test_comparison_tracks_membership_revision_content_and_citation(self) -> None:
        retired = self.store.put(replace(self.original.evidence, id="retired", locator="row:19"))
        before = self.export("2025-03-01T00:00:00.000001Z")
        self.now = datetime.fromisoformat(LATE)
        corrected = self.store.put(
            replace(self.original.evidence, text="Corrected measurement, 79 cm", locator="row:24"),
            expected_revision=self.original.revision,
        )
        self.store.retract(retired.evidence.id, expected_revision=retired.revision, source="archive.csv", locator="row:25")
        arrived = self.store.put(replace(self.original.evidence, id="arrived", locator="row:26"))
        after = self.export(arrived.recorded_at)
        diff = compare_packets(json.dumps(before), json.dumps(after), before_sha256=before["sha256"])

        self.assertEqual(diff["counts"], {"before_only": 1, "after_only": 1, "shared": 1, "changed": 1, "unchanged": 0})
        self.assertEqual([row["id"] for row in diff["before_only"]], ["retired"])
        self.assertEqual([row["id"] for row in diff["after_only"]], ["arrived"])
        self.assertEqual(diff["request_changes"], {})
        self.assertEqual(diff["before"]["effective_observed_before"], before["payload"]["request"]["known_at"])
        row, = diff["changed"]
        self.assertEqual(row["id"], "sample-1")
        self.assertEqual(row["changes"]["citation"], {"locator": {"before": "row:18", "after": "row:24"}})
        self.assertEqual(row["changes"]["revision"]["revision"], {"before": 1, "after": 2})
        self.assertEqual(row["changes"]["evidence"]["text"]["after"], corrected.evidence.text)
        self.assertEqual(diff["after"]["sha256"], after["sha256"])

    def test_comparison_distinguishes_reranking_from_evidence_changes(self) -> None:
        self.now = datetime.fromisoformat(LATE)
        other = self.store.put(replace(self.original.evidence, id="sample-2", observed_at=LATE))
        before, after = [
            json.dumps(export_packet(self.store, "", known_at=other.recorded_at, strategy="nearest", target_at=target))
            for target in (EARLY, LATE)
        ]
        diff = compare_packets(before, after)
        self.assertEqual(diff["counts"], {"before_only": 0, "after_only": 0, "shared": 2, "changed": 2, "unchanged": 0})
        self.assertEqual(set(diff["request_changes"]), {"target_at"})
        self.assertEqual([row["id"] for row in diff["changed"]], ["sample-1", "sample-2"])
        self.assertEqual(set(diff["changed"][0]["changes"]), {"ranking"})
        self.assertEqual(diff["changed"][0]["changes"]["ranking"]["position"], {"before": 1, "after": 2})
        self.assertEqual(compare_packets(before, before)["counts"]["unchanged"], 2)

    def test_comparison_labels_errors_and_rejects_duplicate_ids(self) -> None:
        packet = self.export()
        raw = json.dumps(packet)
        with self.assertRaisesRegex(ValidationError, "before packet.*expected digest"):
            compare_packets(raw, raw, before_sha256="0" * 64)
        packet["payload"]["result"]["hits"] *= 2
        document = {"format": packet["format"], "payload": packet["payload"]}
        canonical = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        packet["sha256"] = hashlib.sha256(canonical).hexdigest()
        with self.assertRaisesRegex(ValidationError, "after packet.*duplicate evidence ID"):
            compare_packets(raw, json.dumps(packet))

    def test_replay_matches_the_archived_packet_after_a_later_correction(self) -> None:
        packet = self.export()
        self.now = datetime.fromisoformat(LATE)
        self.store.put(replace(self.original.evidence, locator="row:42"), expected_revision=self.original.revision)
        before_bytes = self.store.path.read_bytes()
        read_only = MemoryStore(self.store.path, read_only=True)

        report = replay_packet(read_only, json.dumps(packet, indent=2), expected_sha256=packet["sha256"])

        self.assertTrue(report["matched"])
        self.assertEqual(report["format"], "ucde.evidence-replay.v1")
        self.assertEqual(report["comparison"]["counts"]["unchanged"], 1)
        self.assertEqual(report["comparison"]["before"]["sha256"], report["comparison"]["after"]["sha256"])
        self.assertEqual(report["result_changes"], {})
        self.assertEqual(self.store.path.read_bytes(), before_bytes)

    def test_replay_reports_a_citation_difference_and_missing_historical_evidence(self) -> None:
        packet = self.export()
        raw = json.dumps(packet)
        other = MemoryStore(self.store.path.with_name("other.sqlite"), clock=lambda: self.now)
        other.put(replace(self.original.evidence, locator="row:999"))
        report = replay_packet(other, raw)
        self.assertFalse(report["matched"])
        change, = report["comparison"]["changed"]
        self.assertEqual(change["changes"], {"citation": {"locator": {"before": "row:18", "after": "row:999"}}})

        self.store.purge(self.original.evidence.id, expected_revision=self.original.revision)
        missing = replay_packet(self.store, raw)
        self.assertFalse(missing["matched"])
        self.assertEqual(missing["comparison"]["before_only"][0]["id"], self.original.evidence.id)
        self.assertEqual(missing["result_changes"]["lexical_candidates"], {"before": 1, "after": 0})

    def test_replay_checks_packet_integrity_before_querying(self) -> None:
        packet = self.export()
        raw = json.dumps(packet)
        with self.assertRaisesRegex(ValidationError, "expected digest"):
            replay_packet(self.store, raw, expected_sha256="0" * 64)
        with self.assertRaisesRegex(ValidationError, "content digest"):
            replay_packet(self.store, raw.replace("row:18", "row:22"))

    def test_replay_explains_equal_numeric_values_with_different_encodings(self) -> None:
        original = MemoryStore(self.store.path.with_name("original.sqlite"), clock=lambda: self.now)
        replica = MemoryStore(self.store.path.with_name("replica.sqlite"), clock=lambda: self.now)
        original.put(replace(self.original.evidence, confidence=1))
        replica.put(replace(self.original.evidence, confidence=1.0))
        packet = export_packet(original, "measurement", known_at=EARLY)

        report = replay_packet(replica, json.dumps(packet))

        self.assertFalse(report["matched"])
        change, = report["comparison"]["changed"]
        values = change["changes"]["evidence"]["confidence"]
        self.assertIs(type(values["before"]), int)
        self.assertIs(type(values["after"]), float)


if __name__ == "__main__":
    unittest.main()
