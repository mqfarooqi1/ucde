from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from ucde import ConflictError, Evidence, MemoryStore, ValidationError


def instant(day: int) -> datetime:
    return datetime(2025, 1, day, tzinfo=timezone.utc)


class MemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "evidence.db"
        self.now = instant(10)
        self.store = MemoryStore(self.path, clock=lambda: self.now)
        self.record = Evidence(
            id="wheat-01", subject="W01", variable="plant height", method="ruler-v1", scale="cm",
            text="Winter wheat plant height was recorded at the dry field trial.",
            observed_at=instant(2), source="fieldbook-1.csv", locator="row:18",
            context={"field": "dry"}, confidence=0.9,
        )

    def test_recording_watermark_is_the_latest_recorded_write(self) -> None:
        self.assertEqual(self.store.recording_watermark(), "0001-01-01T00:00:00.000000Z")
        self.store.put(self.record)
        self.assertEqual(self.store.recording_watermark(), "2025-01-10T00:00:00.000000Z")
        # A second write at the same clock instant records one microsecond later.
        self.store.put(replace(self.record, id="wheat-02"))
        self.assertEqual(self.store.recording_watermark(), "2025-01-10T00:00:00.000001Z")
        self.assertEqual(MemoryStore(self.path, read_only=True).recording_watermark(), "2025-01-10T00:00:00.000001Z")

    def test_recording_watermark_refuses_a_malformed_stored_value(self) -> None:
        self.store.put(self.record)
        for stored in ("garbage", "2025-01-10", "2025-01-10T00:00:00+00:00", b"2025"):
            with self.subTest(stored=stored):
                with closing(sqlite3.connect(self.path)) as connection:
                    connection.execute("UPDATE ledger_state SET last_recorded = ?", (stored,))
                    connection.commit()
                with self.assertRaisesRegex(ValidationError, "recording watermark"):
                    self.store.recording_watermark()

    def test_historical_revision_and_context_after_correction(self) -> None:
        self.store.put(self.record)
        self.now = instant(15)
        self.store.put(replace(self.record, context={"field": "wet"}, locator="row:22"), expected_revision=1)
        old = self.store.search("plant height", context={"field": "dry"}, known_at=instant(11))
        self.assertEqual(old.hits[0].revision.evidence.locator, "row:18")
        self.assertEqual(self.store.search("height", context={"field": "dry"}).hits, ())
        new = MemoryStore(self.path).search("height", context={"field": "wet"})
        self.assertEqual(new.hits[0].revision.revision, 2)

    def test_independent_observations_remain_visible(self) -> None:
        self.store.put(self.record)
        self.store.put(replace(self.record, id="independent", text="The wheat height estimate differed."))
        self.assertEqual(len(self.store.search("wheat", method="ruler-v1", scale="cm").hits), 2)

    def test_retract_restore_and_purge(self) -> None:
        self.store.put(self.record)
        self.now = instant(11)
        self.store.retract(self.record.id, expected_revision=1, source="ledger.txt", locator="line:9")
        self.assertEqual(self.store.search("wheat").hits, ())
        self.assertEqual(len(self.store.search("wheat", known_at=instant(10)).hits), 1)
        self.now = instant(12)
        restored = self.store.restore(self.record.id, 1, expected_revision=2, source="ledger.txt", locator="line:11")
        self.assertEqual((restored.restored_from, restored.evidence.locator), (1, "line:11"))
        self.assertEqual(len(self.store.history(self.record.id)), 3)
        self.store.purge(self.record.id, expected_revision=3)
        self.assertEqual(self.store.history(self.record.id), ())
        self.assertEqual(self.store.search("wheat", known_at=instant(10)).hits, ())

    def test_concurrent_corrections_enforce_compare_and_swap(self) -> None:
        self.store.put(self.record)

        def correct(locator: str) -> str:
            try:
                self.store.put(replace(self.record, locator=locator), expected_revision=1)
            except ConflictError:
                return "conflict"
            return "ok"

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(correct, ["row:20", "row:21"]))
        self.assertCountEqual(results, ["ok", "conflict"])
        self.assertEqual(len(self.store.history(self.record.id)), 2)

    def test_hard_observed_cutoff_and_read_only(self) -> None:
        self.store.put(self.record)
        readonly = MemoryStore(self.path, clock=lambda: self.now, read_only=True)
        self.assertEqual(readonly.search("wheat", observed_before=instant(1)).hits, ())
        self.assertEqual(len(readonly.search("wheat").hits), 1)
        with self.assertRaises(PermissionError):
            readonly.put(replace(self.record, id="new"))

    def test_query_is_data_and_context_is_required(self) -> None:
        self.store.put(self.record)
        results = self.store.search('wheat" OR * : -(height)', context={"field": "dry"})
        self.assertEqual(len(results.hits), 1)
        self.assertEqual(self.store.search("wheat", context={"field": "wrong"}).hits, ())
        self.assertEqual(self.store.search("wheat", scale="mm").hits, ())

    def test_optional_dense_channel_uses_matching_space_and_limits_scan(self) -> None:
        self.store.put(replace(self.record, embedding=(1.0, 0.0), embedding_space="fixture-v1"))
        self.store.put(replace(self.record, id="second", observed_at=instant(1),
                               embedding=(0.8, 0.2), embedding_space="fixture-v1"))
        hit = self.store.search("stature", embedding=(1.0, 0.0), embedding_space="fixture-v1",
                                vector_scan_limit=1)
        self.assertTrue(hit.vector_scan_truncated)
        self.assertEqual(hit.hits[0].revision.evidence.id, self.record.id)
        self.assertEqual(hit.hits[0].dense_similarity, 1.0)
        wrong = self.store.search("stature", embedding=(1.0, 0.0), embedding_space="other")
        self.assertEqual(wrong.hits, ())
        with self.assertRaises(ValidationError):
            self.store.search("wheat", embedding=(float("nan"), 1.0), embedding_space="fixture-v1")
        with self.assertRaises(ValidationError):
            self.store.search("wheat", embedding=(1.0, 2.0, 3.0), embedding_space="fixture-v1")

    def test_target_date_changes_rank_without_overriding_context(self) -> None:
        dated = replace(self.record, observed_at="2023-01-02T00:00:00Z")
        self.store.put(dated)
        self.store.put(replace(self.record, id="recent"))
        old = self.store.search("wheat", target_at=dated.observed_at, limit=1)
        recent = self.store.search("wheat", strategy="recent", limit=1)
        self.assertEqual(old.hits[0].revision.evidence.id, dated.id)
        self.assertEqual(recent.hits[0].revision.evidence.id, "recent")

    def test_observation_window_is_inclusive_and_rejects_reversed_bounds(self) -> None:
        for day in (1, 2, 3, 4):
            self.store.put(replace(self.record, id=f"day-{day}", observed_at=instant(day)))
        window = self.store.search("wheat", observed_after="2025-01-02T11:00:00+11:00", observed_before=instant(3))
        self.assertEqual({hit.revision.evidence.id for hit in window.hits}, {"day-2", "day-3"})
        self.assertEqual(self.store.search("wheat", known_at=instant(1), observed_after=instant(2)).hits, ())
        with self.assertRaisesRegex(ValidationError, "observed_after"):
            self.store.search("wheat", observed_after=instant(4), observed_before=instant(3))

    def test_window_uses_corrected_observation_date_for_each_snapshot(self) -> None:
        initial = self.store.put(self.record)
        self.now = instant(12)
        self.store.put(replace(self.record, observed_at=instant(1)), expected_revision=initial.revision)
        cutoffs = {"observed_after": instant(2), "observed_before": instant(3)}
        self.assertEqual(self.store.search("wheat", **cutoffs).hits, ())
        archived = self.store.search("wheat", known_at=initial.recorded_at, **cutoffs)
        self.assertEqual(archived.hits[0].revision.revision, initial.revision)

    def test_nearest_target_selects_before_truncation_and_browses_by_exact_distance(self) -> None:
        self.store.put(replace(self.record, id="near", observed_at=instant(2), text="Wheat at the target."))
        self.store.put(replace(self.record, id="far", observed_at=instant(8), text="Wheat wheat wheat wheat"))
        self.store.put(replace(self.record, id="out-of-scope", observed_at=instant(2), context={"field": "wet"}))
        for query in ("wheat", ""):
            hit = self.store.search(query, context={"field": "dry"}, target_at=instant(2),
                                    strategy="nearest", limit=1, candidate_limit=1).hits[0]
            self.assertEqual(hit.revision.evidence.id, "near")
            self.assertEqual(hit.score, 1.0)
        self.assertEqual(self.store.search("unmatched", target_at=instant(2), strategy="nearest").hits, ())
        with self.assertRaisesRegex(ValidationError, "target_at"):
            self.store.search("wheat", strategy="nearest")

    def test_nearest_uses_lexical_tie_break_and_exact_microsecond_order(self) -> None:
        self.store.put(replace(self.record, id="older", text="wheat wheat wheat wheat",
                               observed_at="2025-01-02T00:00:00.000001Z"))
        self.store.put(replace(self.record, id="newer", text="wheat",
                               observed_at="2025-01-02T00:00:00.000003Z"))
        midpoint = "2025-01-02T00:00:00.000002Z"
        results = self.store.search("wheat", target_at=midpoint, strategy="nearest", limit=1, candidate_limit=1)
        self.assertEqual(results.hits[0].revision.evidence.id, "older")
        browse = self.store.search("", target_at=midpoint, strategy="nearest", limit=1, candidate_limit=1)
        self.assertEqual(browse.hits[0].revision.evidence.id, "newer")

    def test_nearest_dense_dates_respect_scope_and_report_scan_cap(self) -> None:
        self.store.put(replace(self.record, id="earlier", embedding=(0.8, 0.6), embedding_space="fixture"))
        self.store.put(replace(self.record, id="later", observed_at=instant(8),
                               embedding=(1.0, 0.0), embedding_space="fixture"))
        filters = {"target_at": instant(2), "strategy": "nearest", "candidate_limit": 1,
                   "embedding": (1.0, 0.0), "embedding_space": "fixture"}
        result = self.store.search("stature", **filters)
        self.assertEqual(result.hits[0].revision.evidence.id, "earlier")
        self.assertFalse(result.vector_scan_truncated)
        truncated = self.store.search("stature", vector_scan_limit=1, **filters)
        self.assertEqual(truncated.hits[0].revision.evidence.id, "later")
        self.assertTrue(truncated.vector_scan_truncated)

    def test_invalid_input_and_clock_regression_do_not_commit(self) -> None:
        with self.assertRaises(ValidationError):
            self.store.put(replace(self.record, observed_at="2025-01-01"))
        self.store.put(self.record)
        self.now = instant(9)
        with self.assertRaises(ConflictError):
            self.store.put(self.record, expected_revision=1)
        self.assertEqual(len(self.store.history(self.record.id)), 1)

    def test_historical_scores_ignore_future_corpus_statistics(self) -> None:
        query = "wheat barley"
        self.store.put(replace(self.record, text="wheat"))
        second = self.store.put(replace(self.record, id="z-barley", text="barley"))
        snapshot = self.store.search(query, known_at=second.recorded_at, strategy="lexical")
        self.now = instant(12)
        for index in range(6):
            self.store.put(replace(self.record, id=f"future-{index}", text="wheat"))
        replay = self.store.search(query, known_at=second.recorded_at, strategy="lexical")
        self.assertEqual(snapshot, replay)

    def test_equal_clock_commits_and_regressions_do_not_change_pinned_snapshot(self) -> None:
        first = self.store.put(self.record)
        later = self.store.put(replace(self.record, locator="row:19"), expected_revision=first.revision)
        self.assertGreater(later.recorded_at, first.recorded_at)
        self.assertEqual(self.store.search("wheat").hits[0].revision, later)
        self.now = instant(9)
        with self.assertRaises(ConflictError):
            self.store.put(replace(self.record, id="late-entry"))
        replay = self.store.search("wheat", known_at=first.recorded_at)
        self.assertEqual(tuple(hit.revision for hit in replay.hits), (first,))

    def test_purge_does_not_reissue_a_write_token_for_the_same_id(self) -> None:
        prior = self.store.put(self.record)
        self.store.purge(self.record.id, expected_revision=prior.revision)
        recreated = self.store.put(self.record)
        self.assertGreater(recreated.revision, prior.revision)
        with self.assertRaises(ConflictError):
            self.store.put(self.record, expected_revision=prior.revision)

    def test_embedding_registration_respects_the_historical_cutoff(self) -> None:
        first = self.store.put(self.record)
        query = dict(known_at=first.recorded_at, embedding=[1.0, 0.0], embedding_space="new-encoder")
        snapshot = self.store.search("wheat", **query)
        self.now = instant(12)
        self.store.put(replace(self.record, id="new", embedding=[1.0, 0.0, 0.0], embedding_space="new-encoder"))
        self.assertEqual(self.store.search("wheat", **query), snapshot)

    def test_dense_candidate_ties_use_recency_and_empty_query_can_browse(self) -> None:
        old = replace(self.record, id="a-old", observed_at=instant(1), embedding=[1.0, 0.0], embedding_space="fixed")
        new = replace(old, id="z-new", observed_at=instant(2))
        self.store.put(old)
        self.store.put(new)
        dense = self.store.search("stature", embedding=[1.0, 0.0], embedding_space="fixed", candidate_limit=1)
        browse = self.store.search("", embedding=[-1.0, 0.0], embedding_space="fixed", candidate_limit=1)
        self.assertEqual([hit.revision.evidence.id for hit in dense.hits], [new.id])
        self.assertEqual([hit.revision.evidence.id for hit in browse.hits], [new.id])

    def test_opening_a_v1_file_for_writing_preserves_history_and_initializes_clock(self) -> None:
        first = self.store.put(self.record)
        connection = sqlite3.connect(self.path)
        try:
            connection.execute("DROP TABLE ledger_state")
            connection.execute("PRAGMA user_version = 1")
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(ValidationError):
            MemoryStore(self.path, read_only=True)
        upgraded = MemoryStore(self.path, clock=lambda: self.now)
        revised = upgraded.put(self.record, expected_revision=first.revision)
        self.assertGreater(revised.recorded_at, first.recorded_at)
        self.assertEqual(upgraded.history(self.record.id), (first, revised))


if __name__ == "__main__":
    unittest.main()
