from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from benchmarks.real_data.release_replay import ReleaseSnapshot, replay
from ucde import Evidence


OLDER = "2021-03-13T19:25:26Z"
NEWER = "2022-12-12T18:44:41Z"


def record(jid: str, gap: float | int, *, later: bool = False, spacegroup: str = "164") -> Evidence:
    version = "8" if later else "7"
    return Evidence(
        id=jid,
        text=f"JARVIS-DFT 2D Si ({jid}). Calculated OptB88-vdW band gap {gap} eV. Space group {spacegroup}.",
        subject="Si", variable="band gap", method="OptB88-vdW", scale="eV",
        observed_at="2022-12-12T00:00:00Z" if later else "2021-03-13T00:00:00Z",
        source=f"https://doi.org/10.1234/materials.v{version}", locator=jid,
        context={"jid": jid, "spacegroup": spacegroup, "source_release": f"figshare-v{version}",
                 "published_doi": f"10.1234/materials.v{version}", "observation_time_encoding": "dataset_release_day"},
        source_sha256=("b" if later else "a") * 64,
    )


def snapshots() -> tuple[ReleaseSnapshot, ReleaseSnapshot]:
    return (
        ReleaseSnapshot(OLDER, "10.1234/materials.v7", "a" * 64, [
            record("JVASP-1", 0), record("JVASP-2", 0.1), record("JVASP-3", 0.2), record("JVASP-4", 0.3),
        ]),
        ReleaseSnapshot(NEWER, "10.1234/materials.v8", "b" * 64, [
            record("JVASP-1", 0.0, later=True), record("JVASP-2", 0.4, later=True),
            record("JVASP-4", 0.3, later=True, spacegroup="194"), record("JVASP-5", 0.5, later=True),
        ]),
    )


class ReleaseReplayTests(unittest.TestCase):
    def test_replay_audits_all_ids_at_exact_publication_boundaries(self):
        older, newer = snapshots()
        with TemporaryDirectory() as work:
            report = replay(Path(work) / "release.sqlite", older, newer)

        self.assertTrue(report["integrity_passed"])
        self.assertEqual(report["changes"]["counts"], {
            "added": 1, "removed": 1, "shared": 3, "projected_content_changed": 2,
            "band_gap_changed": 1, "formula_label_changed": 0, "crystallography_metadata_changed": 1,
            "provenance_only": 1,
        })
        checks = report["snapshots"]
        self.assertEqual([item["actual_present"] for item in checks], [0, 4, 4, 4])
        self.assertEqual([item["lookups"] for item in checks], [5, 5, 5, 5])
        self.assertEqual(checks[1]["known_at"], OLDER)
        self.assertEqual(checks[3]["known_at"], NEWER)
        self.assertEqual(sum(len(item["mismatches"]) for item in checks), 0)
        latest_only = report["latest_only_baseline_at_previous_release"]
        self.assertEqual(latest_only["unexpected_ids"], ["JVASP-5"])
        self.assertEqual(latest_only["missing_ids"], ["JVASP-3"])
        self.assertEqual(latest_only["projected_content_changed_ids"], ["JVASP-2", "JVASP-4"])
        self.assertEqual(latest_only["citation_changed_ids"], ["JVASP-1", "JVASP-2", "JVASP-4"])

    def test_lineage_keeps_both_releases_and_an_explicit_snapshot_removal(self):
        older, newer = snapshots()
        with TemporaryDirectory() as work:
            report = replay(Path(work) / "release.sqlite", older, newer)

        history = report["histories"]
        self.assertEqual(history["checks"], 5)
        self.assertEqual(history["versions"], 9)
        self.assertEqual(history["retractions"], 1)
        self.assertEqual(history["mismatches"], [])
        removed = report["changes"]["examples"]["removed"][0]
        self.assertEqual(removed["jid"], "JVASP-3")
        self.assertEqual(removed["before"]["locator"], "JVASP-3")
        self.assertEqual(removed["after"]["locator"], "missing-from-snapshot:JVASP-3")
        self.assertEqual(removed["after"]["source_sha256"], "b" * 64)
        self.assertTrue(removed["after"]["retracted"])

    def test_rejects_reversed_release_times_and_unpinned_inputs(self):
        older, newer = snapshots()
        cases = (
            (newer, older, "strictly increasing"),
            (older, replace(newer, source_sha256="a" * 64), "does not match release"),
            (older, replace(newer, records=[*newer.records, newer.records[0]]), "duplicate"),
        )
        with TemporaryDirectory() as work:
            path = Path(work) / "release.sqlite"
            for before, after, message in cases:
                with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                    replay(path, before, after)
                self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
