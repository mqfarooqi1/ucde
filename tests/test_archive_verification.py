from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ucde.archive import CHECKPOINT_FORMAT, MAX_ARCHIVE_LINE_BYTES, checkpoint_line, verify_archive
from ucde.model import LedgerCheckpoint, ValidationError


CUTOFF = "2025-01-10T00:00:00.000000Z"
OBSERVED = "2025-01-02T00:00:00.000000Z"


def frame(values: tuple[object, ...]) -> bytes:
    encoded = json.dumps(values, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return encoded.encode("utf-8") + b"\n"


HEADER = frame(("ucde.ledger-checkpoint.v1", CUTOFF))


def row(identifier: str, revision: int, locator: str = "row:4",
        recorded_at: str = CUTOFF) -> tuple[object, ...]:
    payload = json.dumps({"id": identifier, "locator": locator}, ensure_ascii=False)
    return identifier, revision, recorded_at, OBSERVED, 0, None, payload, 2, None


class ArchiveVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        workdir = TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.path = Path(workdir.name) / "study.jsonl"

    def verify(self, raw: bytes, expected: str | None = None) -> LedgerCheckpoint:
        self.path.write_bytes(raw)
        return verify_archive(self.path, expected_sha256=expected or sha256(raw).hexdigest())

    def test_detached_match_and_counts_use_the_exact_checkpoint_stream(self) -> None:
        frames = (row("alpha", 1), row("alpha", 2, "row:5"), row("β", 1))
        raw = HEADER + b"".join(frame(item) for item in frames)
        expected = sha256(raw).hexdigest()
        self.assertEqual(checkpoint_line((CHECKPOINT_FORMAT, CUTOFF)), HEADER)
        self.assertEqual(checkpoint_line(frames[-1]), frame(frames[-1]))
        self.assertEqual(self.verify(raw, expected.upper()),
                         LedgerCheckpoint(CHECKPOINT_FORMAT, CUTOFF, 2, 3, expected, True))
        self.assertEqual(self.path.read_bytes(), raw)

    def test_empty_archive_is_a_valid_checkpoint(self) -> None:
        report = self.verify(HEADER)
        self.assertEqual((report.observations, report.revisions, report.matched), (0, 0, True))

    def test_valid_citation_edit_and_complete_row_removal_are_digest_mismatches(self) -> None:
        raw = HEADER + frame(row("alpha", 1)) + frame(row("β", 1))
        expected = sha256(raw).hexdigest()
        for altered in (raw.replace(b"row:4", b"row:9", 1), HEADER + frame(row("alpha", 1))):
            with self.subTest(altered=altered):
                report = self.verify(altered, expected)
                self.assertFalse(report.matched)
                self.assertEqual(report.sha256, sha256(altered).hexdigest())

    def test_rejects_malformed_or_noncanonical_frames(self) -> None:
        first = row("alpha", 1)
        payload = first[:6] + ("[]",) + first[7:]
        retracted = first[:4] + (False,) + first[5:]
        cases = {
            "empty": b"",
            "unsupported format": frame(("ucde.ledger-checkpoint.v2", CUTOFF)),
            "noncanonical cutoff": frame(("ucde.ledger-checkpoint.v1", "2025-01-10T00:00:00Z")),
            "noncanonical encoding": HEADER.replace(b",", b", "),
            "noncanonical line ending": HEADER.replace(b"\n", b"\r\n"),
            "invalid UTF-8": HEADER + b"[\xff]\n",
            "truncated": HEADER + frame(first)[:-1],
            "extra blank": HEADER + b"\n",
            "wrong row size": HEADER + frame(first[:-1]),
            "wrong field type": HEADER + frame(retracted),
            "payload is not an object": HEADER + frame(payload),
        }
        for case, raw in cases.items():
            with self.subTest(case=case), self.assertRaises(ValidationError):
                self.verify(raw)

    def test_rejects_disordered_or_out_of_cutoff_records(self) -> None:
        first = frame(row("alpha", 1))
        second = frame(row("alpha", 2))
        last = frame(row("β", 1))
        after_cutoff = frame(row("alpha", 1, recorded_at="2025-01-10T00:00:00.000001Z"))
        for raw in (HEADER + last + first, HEADER + second + first, HEADER + first * 2, HEADER + after_cutoff):
            with self.subTest(raw=raw), self.assertRaises(ValidationError):
                self.verify(raw)

    def test_binary_id_order_can_follow_utf16_but_must_be_consistent(self) -> None:
        a = frame(row("A", 1))
        b = frame(row("B", 1))
        macron = frame(row("Ā", 1))
        self.assertTrue(self.verify(HEADER + macron + a + b).matched)
        with self.assertRaises(ValidationError):
            self.verify(HEADER + a + macron + b)

    def test_bounds_individual_archive_frames_and_checks_expected_digest(self) -> None:
        with self.assertRaises(ValidationError):
            self.verify(HEADER + b" " * MAX_ARCHIVE_LINE_BYTES + b"\n")
        with self.assertRaises(ValidationError):
            self.verify(HEADER, "ab")


if __name__ == "__main__":
    unittest.main()
