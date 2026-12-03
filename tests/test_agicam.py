import csv
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class AGIcamTests(unittest.TestCase):
    def test_offline_excerpt_search_returns_published_row_and_day_precision(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "examples" / "agicam_wheat.py"),
             "--wheat", "spring", "--sensor", "AG13", "--variety", "9", "--vi", "NDVI",
             "--through", "2022-06-10"],
            cwd=ROOT, capture_output=True, text=True, check=True,
        )
        report = json.loads(result.stdout)
        self.assertEqual(report["input_kind"], "published_excerpt")
        self.assertEqual(report["imported_observations"], 1)
        hit = report["hits"][0]
        self.assertEqual(hit["locator"], "Spring_wheat_data.csv:line:5")
        self.assertEqual(hit["source"],
                         "https://zenodo.org/records/17970104/files/Spring_wheat_data.csv?download=1")
        self.assertEqual(hit["context"]["published_doi"], "10.5281/zenodo.17970104")
        self.assertEqual(hit["context"]["capture_hour"], "13")
        self.assertEqual(hit["context"]["capture_date"], "2022-06-10")
        self.assertEqual(hit["context"]["observation_time_precision"], "day")
        self.assertEqual(hit["context"]["source_integrity"], "published_excerpt")
        self.assertIn("0.19806", hit["text"])
        self.assertIsNone(hit["source_sha256"])
        self.assertNotIn("recorded_at", hit)

    def test_full_csv_checks_original_bytes_and_binds_sha256_to_source(self):
        from examples.agicam_wheat import PUBLISHED_FILES, read_evidence

        excerpt = ROOT / "examples" / "data" / "agicam_spring_excerpt.csv"
        with excerpt.open(encoding="utf-8", newline="") as handle:
            reader = csv.reader(handle)
            header = next(reader)[1:]
            row = next(reader)[1:]
        data = (",".join(header) + "\r\n" + ",".join(row) + "\r\n").encode("utf-8")
        with tempfile.TemporaryDirectory(prefix="ucde-test-") as directory:
            path = Path(directory) / "Spring_wheat_data.csv"
            path.write_bytes(data)
            publisher = PUBLISHED_FILES["spring"]
            with self.assertRaisesRegex(ValueError, "published MD5"):
                read_evidence(path, publisher)
            verified = replace(publisher, md5=hashlib.md5(data, usedforsecurity=False).hexdigest())
            evidence, = read_evidence(path, verified)
            self.assertEqual(evidence.locator, "Spring_wheat_data.csv:line:2")
            self.assertEqual(evidence.source_sha256, hashlib.sha256(data).hexdigest())
            self.assertEqual(evidence.context["source_integrity"], "published_md5_verified")
            path.write_bytes(data.replace(b"\r\n", b"\n"))
            with self.assertRaisesRegex(ValueError, "published MD5"):
                read_evidence(path, verified)

    def test_day_cutoff_does_not_import_a_later_capture(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "examples" / "agicam_wheat.py"),
             "--wheat", "spring", "--sensor", "AG14", "--vi", "NDVI",
             "--through", "2022-06-10"],
            cwd=ROOT, capture_output=True, text=True, check=True,
        )
        report = json.loads(result.stdout)
        self.assertEqual(report["imported_observations"], 0)
        self.assertEqual(report["hits"], [])
