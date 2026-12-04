from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from benchmarks.real_data.date_validation import _validate_scope_disjoint
from benchmarks.real_data.evaluate import Question, evaluate
from ucde import Evidence, MemoryStore


DAY = "2025-10-02T00:00:00Z"
RELEASE = "2025-11-01T00:00:00Z"
AS_OF = "2025-11-01T23:59:59Z"
DAY_AFTER = "2025-10-03T00:00:00Z"


def record() -> Evidence:
    return Evidence(
        id="x", text="A tagged observation", subject="item", variable="value",
        method="instrument", scale="unit", observed_at=DAY, source="https://example.org/a",
        locator="data.csv:line:2", source_sha256="a" * 64, context={"sensor": "1"},
    )


class LowerBoundIgnoringStore(MemoryStore):
    def search(self, query: str, *, observed_after: str | None = None, **filters):
        return super().search(query, **filters)


class RealDataEvaluationTests(unittest.TestCase):
    def test_metrics_and_release_check_use_original_locator(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "memory.db", clock=lambda: datetime.fromisoformat(RELEASE))
            row = record()
            store.put(row)
            questions = [
                Question("answer", "source", "Find the tagged observation.", "tagged", {}, {row.locator: 3}),
                Question("negative", "release", "Find it before release.", "tagged",
                         {"known_at": "2025-10-31T00:00:00Z"}, {}),
            ]
            result = evaluate(store, [row], questions, as_of=AS_OF, repeats=1)
        self.assertTrue(result["integrity_passed"])
        self.assertEqual(result["strategies"]["adaptive"]["quality"]["recall_at_k"], 1)
        self.assertEqual(result["strategies"]["adaptive"]["cases"][0]["hits"][0]["locator"], row.locator)

    def test_audit_detects_a_different_source_for_same_returned_id(self) -> None:
        with TemporaryDirectory() as directory:
            store = MemoryStore(Path(directory) / "memory.db", clock=lambda: datetime.fromisoformat(RELEASE))
            row = record()
            store.put(replace(row, source="https://example.org/different"))
            question = Question("check", "source", "Find it.", "tagged", {}, {row.locator: 3})
            result = evaluate(store, [row], [question], as_of=AS_OF, repeats=1)
        self.assertFalse(result["integrity_passed"])
        self.assertEqual(result["strategies"]["adaptive"]["integrity"]["provenance_errors"], 1)

    def test_audit_detects_a_returned_record_before_the_lower_bound(self) -> None:
        with TemporaryDirectory() as directory:
            store = LowerBoundIgnoringStore(Path(directory) / "memory.db", clock=lambda: datetime.fromisoformat(RELEASE))
            row = record()
            store.put(row)
            question = Question("check", "date", "Find it in the window.", "tagged",
                                {"observed_after": DAY_AFTER}, {})
            result = evaluate(store, [row], [question], as_of=AS_OF, repeats=1)
        self.assertFalse(result["integrity_passed"])
        self.assertEqual(result["strategies"]["adaptive"]["integrity"]["observation_cutoff_errors"], 1)

    def test_observation_endpoints_are_inclusive_for_judgments_and_results(self) -> None:
        with TemporaryDirectory() as directory:
            store = LowerBoundIgnoringStore(Path(directory) / "memory.db", clock=lambda: datetime.fromisoformat(RELEASE))
            row = record()
            store.put(row)
            question = Question("check", "date", "Find it on this day.", "tagged",
                                {"observed_after": DAY, "observed_before": DAY}, {row.locator: 3})
            result = evaluate(store, [row], [question], as_of=AS_OF, repeats=1, strategies=("lexical",))
        self.assertTrue(result["integrity_passed"])
        self.assertEqual(set(result["strategies"]), {"lexical"})
        self.assertEqual(result["strategies"]["lexical"]["quality"]["recall_at_k"], 1)

    def test_rejects_a_judgment_for_a_record_before_the_lower_bound(self) -> None:
        with TemporaryDirectory() as directory:
            store = LowerBoundIgnoringStore(Path(directory) / "memory.db", clock=lambda: datetime.fromisoformat(RELEASE))
            row = record()
            store.put(row)
            question = Question("check", "date", "Find it in the window.", "tagged",
                                {"observed_after": DAY_AFTER}, {row.locator: 3})
            with self.assertRaisesRegex(ValueError, "source judgment outside the query scope"):
                evaluate(store, [row], [question], as_of=AS_OF, repeats=1)

    def test_holdout_disallows_prior_scope_even_with_different_source_rows(self) -> None:
        context = {"wheat": "spring", "sensor": "1", "rep_var": "2", "rep_pic": "3", "vi": "NDVI"}
        prior_row = replace(record(), context=context)
        holdout_row = replace(prior_row, id="y", observed_at=DAY_AFTER, locator="data.csv:line:3")
        prior = Question("prior", "date", "Find it first.", "tagged", {}, {prior_row.locator: 3})
        holdout = Question("holdout", "date", "Find it later.", "tagged", {}, {holdout_row.locator: 3})
        with self.assertRaisesRegex(ValueError, "overlap prior AGIcam scopes"):
            _validate_scope_disjoint([prior_row, holdout_row], [prior], [holdout])


if __name__ == "__main__":
    unittest.main()
