import math
import unittest


class BenchmarkTests(unittest.TestCase):
    def test_metrics_keep_a_fixed_precision_denominator_and_grade_order(self):
        from benchmarks.run_memory import ranking_metrics

        grades = {("a", 1): 3, ("b", 2): 2, ("c", 1): 1}
        ranked = [("unjudged", 1), ("b", 2), ("a", 1)]
        metrics = ranking_metrics(ranked, grades, k=4)
        self.assertAlmostEqual(metrics["recall_at_k"], 2 / 3)
        self.assertEqual(metrics["precision_at_k"], 0.5)
        self.assertEqual(metrics["mrr_at_k"], 0.5)
        dcg = 3 / math.log2(3) + 7 / math.log2(4)
        ideal = 7 + 3 / math.log2(3) + 1 / math.log2(4)
        self.assertAlmostEqual(metrics["ndcg_at_k"], dcg / ideal)
        self.assertIsNone(ranking_metrics([], {}, k=4))

    def test_fixture_audits_same_id_before_and_after_scope_correction(self):
        from benchmarks.fixtures import build_workload, eligible_snapshot

        events, cases = build_workload(seed=72, cohorts=4)
        by_name = {case.name: case for case in cases}
        previous = eligible_snapshot(events, by_name["wheat-00/historical-audit"])
        current = eligible_snapshot(events, by_name["wheat-00/current-audit"])
        self.assertEqual(previous["wheat-00-adjusted"].revision, 1)
        self.assertEqual(previous["wheat-00-adjusted"].locator, "observations:adjusted")
        self.assertNotIn("wheat-00-adjusted", current)
        self.assertIn("wheat-00-withdrawn", previous)
        self.assertNotIn("wheat-00-withdrawn", current)
        self.assertTrue(any(case.domain == "assay" for case in cases))

    def test_paired_bootstrap_uses_cohorts_as_sampling_units(self):
        from benchmarks.run_memory import paired_interval

        low, high = paired_interval({"A": [0.75] * 12, "B": [-0.25]}, draws=400, seed=11)
        self.assertEqual((low, high), (-0.25, 0.75))

    def test_benchmark_exercises_each_strategy_and_audits_returned_versions(self):
        from benchmarks.run_memory import STRATEGIES, run

        report = run(seed=72, cohorts=4, repeats=1, k=3, candidate_limit=10, bootstrap_draws=50)
        self.assertEqual(set(report["strategies"]), set(STRATEGIES))
        self.assertGreater(report["fixture"]["negative_queries"], 0)
        self.assertTrue(report["integrity_passed"])
        for strategy in report["strategies"].values():
            self.assertEqual(strategy["timing"]["samples"], report["fixture"]["queries"])
            self.assertIn("historical-audit", strategy["by_question_type"])
            self.assertGreater(strategy["quality"]["recall_at_k"], 0)

    def test_walkthrough_reconstructs_original_and_corrected_evidence_packets(self):
        from examples.evidence_walkthrough import walkthrough

        report = walkthrough()
        wheat = report["wheat"]
        self.assertEqual([item["revision"] for item in wheat["archived_packet"]], [1])
        self.assertEqual(wheat["archived_packet"][0]["locator"], "csv-row:18")
        self.assertEqual(wheat["current_packet_with_archived_scope"], [])
        self.assertEqual([item["revision"] for item in wheat["current_packet_with_corrected_scope"]], [2])
        self.assertEqual(wheat["current_packet_with_corrected_scope"][0]["locator"], "correction:7")
        self.assertEqual(report["assay"][0]["id"], "reference-slide-07")
