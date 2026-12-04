from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ucde import Evidence, MemoryStore, ValidationError, create_crate, verify_archive


class ResearchCrateTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        now = datetime.fromisoformat("2025-03-01T15:00:00Z")
        store = MemoryStore(self.root / "research.db", clock=lambda: now)
        store.put(Evidence(id="sample β", text="Archived measurement", subject="sample", variable="height",
                           method="ruler", scale="cm", observed_at=now, source="archive.csv", locator="row:17"))
        self.input = self.root / "anchored.jsonl"
        self.receipt = store.export_archive(self.input)
        self.output = self.root / "research-crate"
        self.metadata = {
            "name": "Archive example",
            "description": "A historical research evidence checkpoint.",
            "date_published": "2025-03-02",
            "license": "https://creativecommons.org/licenses/by/4.0/",
        }

    def test_package_preserves_the_checkpoint_and_has_the_ro_crate_root(self) -> None:
        result = create_crate(self.input, self.output, expected_sha256=self.receipt.sha256, **self.metadata)

        self.assertEqual(result, verify_archive(self.output / "history.jsonl", expected_sha256=self.receipt.sha256))
        self.assertTrue(result.matched)
        self.assertEqual((self.output / "history.jsonl").read_bytes(), self.input.read_bytes())
        self.assertEqual(json.loads((self.output / "checkpoint.json").read_text(encoding="utf-8")), asdict(result))
        metadata = json.loads((self.output / "ro-crate-metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["@context"], "https://w3id.org/ro/crate/1.2/context")
        entities = {item["@id"]: item for item in metadata["@graph"]}
        descriptor = entities["ro-crate-metadata.json"]
        self.assertEqual(descriptor["@type"], "CreativeWork")
        self.assertEqual(descriptor["about"], {"@id": "./"})
        self.assertEqual(descriptor["conformsTo"], {"@id": "https://w3id.org/ro/crate/1.2"})
        root = entities["./"]
        self.assertEqual(root["@type"], "Dataset")
        self.assertEqual(root["datePublished"], "2025-03-02")
        self.assertEqual(root["license"], {"@id": self.metadata["license"]})
        files = {item["@id"] for item in root["hasPart"]}
        self.assertEqual(files, {"history.jsonl", "checkpoint.json", "provenance.jsonld"})
        self.assertTrue(all((self.output / name).is_file() and entities[name]["@type"] == "File" for name in files))
        provenance = json.loads((self.output / "provenance.jsonld").read_text(encoding="utf-8"))
        self.assertIn("@graph", provenance)

    def test_rejects_a_valid_archive_with_the_wrong_anchor_and_cleans_up(self) -> None:
        self.input.write_bytes(self.input.read_bytes().replace(b"row:17", b"row:18"))
        with self.assertRaisesRegex(ValidationError, "digest"):
            create_crate(self.input, self.output, expected_sha256=self.receipt.sha256, **self.metadata)
        self.assertFalse(self.output.exists())

    def test_preserves_an_existing_output_directory(self) -> None:
        self.output.mkdir()
        sentinel = self.output / "history.jsonl"
        sentinel.write_bytes(b"prior file")
        with self.assertRaises(FileExistsError):
            create_crate(self.input, self.output, expected_sha256=self.receipt.sha256, **self.metadata)
        self.assertEqual(sentinel.read_bytes(), b"prior file")

    def test_rejects_invalid_publication_metadata_before_creating_files(self) -> None:
        for metadata in ({**self.metadata, "date_published": "2025-02-30"}, {**self.metadata, "license": " "}):
            with self.subTest(metadata=metadata), self.assertRaises(ValidationError):
                create_crate(self.input, self.output, expected_sha256=self.receipt.sha256, **metadata)
            self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
