from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ucde import Evidence, MemoryStore, verify_archive
from ucde.archive import CHECKPOINT_FORMAT, checkpoint_line
from ucde.provenance import write_provenance


class ProvenanceTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = datetime.fromisoformat("2025-03-01T15:00:00Z")
        self.store = MemoryStore(self.root / "ledger.db", clock=lambda: self.now)
        self.evidence = Evidence(
            id="sample:/β", text="Measured 14 cm", subject="sample A", variable="height",
            method="ruler", scale="cm", observed_at=self.now, source="source file.csv",
            locator="row:10 / β", source_sha256="a" * 64,
        )

    def test_provenance_tracks_revisions_sources_retraction_and_restore(self) -> None:
        original = self.store.put(self.evidence)
        self.now += timedelta(days=1)
        correction = self.store.put(replace(self.evidence, locator="row:11"), expected_revision=1)
        self.now += timedelta(days=1)
        self.store.retract(self.evidence.id, expected_revision=2, source="notes.txt", locator="line:4")
        self.now += timedelta(days=1)
        self.store.restore(self.evidence.id, revision=1, expected_revision=3, source="notes.txt", locator="line:7")
        archive = self.root / "history.jsonl"
        receipt = self.store.export_archive(archive)
        self.assertTrue(verify_archive(archive, expected_sha256=receipt.sha256).matched)

        destination = self.root / "provenance.jsonld"
        write_provenance(archive, destination)
        document = json.loads(destination.read_bytes())
        graph = {node["@id"]: node for node in document["@graph"]}
        revisions = {node["ucde:revision"]: node for node in graph.values() if "ucde:revision" in node}

        self.assertEqual(document["@context"]["prov"], "http://www.w3.org/ns/prov#")
        self.assertEqual(graph["history.jsonl"]["@type"], "prov:Collection")
        self.assertEqual(set(revisions), {1, 2, 3, 4})
        self.assertEqual(revisions[1]["@type"], "prov:Entity")
        self.assertEqual(revisions[1]["prov:generatedAtTime"]["@value"], original.recorded_at)
        self.assertEqual(revisions[2]["ucde:observedAt"]["@value"], original.evidence.observed_at)
        self.assertEqual(revisions[2]["prov:generatedAtTime"]["@value"], correction.recorded_at)
        self.assertEqual(revisions[2]["prov:wasRevisionOf"]["@id"], revisions[1]["@id"])
        self.assertTrue(revisions[3]["ucde:retracted"])
        self.assertNotIn("prov:invalidatedAtTime", revisions[3])
        self.assertEqual(revisions[4]["ucde:restoredFrom"]["@id"], revisions[1]["@id"])
        self.assertIn({"@id": revisions[1]["@id"]}, revisions[4]["prov:wasDerivedFrom"])
        source = graph[revisions[1]["prov:wasDerivedFrom"][0]["@id"]]
        self.assertEqual(source["ucde:source"], self.evidence.source)
        self.assertEqual(source["ucde:locator"], self.evidence.locator)
        self.assertEqual(source["ucde:sourceSha256"], self.evidence.source_sha256)
        observation = graph[revisions[1]["prov:specializationOf"]["@id"]]
        self.assertEqual(observation["ucde:observationId"], self.evidence.id)
        self.assertRegex(revisions[1]["@id"], r"^#revision-[0-9a-f]{64}-1$")
        self.assertEqual(revisions[1]["@reverse"]["prov:hadMember"]["@id"], "history.jsonl")

        second_copy = self.root / "repeated.jsonld"
        write_provenance(archive, second_copy)
        self.assertEqual(destination.read_bytes(), second_copy.read_bytes())
        with self.assertRaises(FileExistsError):
            write_provenance(archive, destination)

    def test_an_omitted_restore_target_is_kept_as_a_revision_number(self) -> None:
        stamp = "2025-03-01T15:00:00.000000Z"
        payload = json.dumps({"source": "notes.txt", "locator": "line:7"})
        archive = self.root / "history.jsonl"
        archive.write_bytes(checkpoint_line((CHECKPOINT_FORMAT, stamp)) + checkpoint_line((
            "sample", 3, stamp, stamp, 0, 1, payload, 0, None,
        )))
        self.assertTrue(verify_archive(archive, expected_sha256=sha256(archive.read_bytes()).hexdigest()).matched)
        destination = self.root / "provenance.jsonld"
        write_provenance(archive, destination)
        graph = json.loads(destination.read_bytes())["@graph"]
        revision, = [node for node in graph if "ucde:revision" in node]
        self.assertEqual(revision["ucde:restoredFromRevision"], 1)
        self.assertNotIn("ucde:restoredFrom", revision)

    def test_empty_archive_still_names_the_collection_and_cutoff(self) -> None:
        archive = self.root / "history.jsonl"
        receipt = self.store.export_archive(archive)
        destination = self.root / "provenance.jsonld"
        write_provenance(archive, destination)
        root, = json.loads(destination.read_bytes())["@graph"]
        self.assertEqual(root["ucde:knownAt"]["@value"], receipt.known_at)


if __name__ == "__main__":
    unittest.main()
