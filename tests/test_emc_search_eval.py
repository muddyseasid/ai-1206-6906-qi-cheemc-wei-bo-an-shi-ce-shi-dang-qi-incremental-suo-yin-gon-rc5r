"""Unit tests for emc_search_eval module."""

from __future__ import annotations

import unittest

from anechoic_lab_index.chamber_slot_search import ChamberSearchHit, SearchResponse
from anechoic_lab_index.emc_search_eval import EmcSearchEvalService, EvalQueryCase


class TestEmcSearchEval(unittest.TestCase):
    def test_exact_ideal_ranking_gives_recall_and_ndcg_one(self) -> None:
        svc = EmcSearchEvalService(default_k=3)
        case = EvalQueryCase(
            query_id="Q-IDEAL",
            retrieved_ids=("C1", "C2", "C3"),
            relevant_grades={"C1": 3.0, "C2": 2.0, "C3": 1.0},
            k=3,
        )
        res = svc.evaluate_query(case)
        self.assertEqual(res.status_code, "OK")
        self.assertAlmostEqual(res.recall_at_k, 1.0, places=6)
        self.assertAlmostEqual(res.ndcg_at_k, 1.0, places=6)

    def test_zero_division_empty_relevant_and_empty_hits(self) -> None:
        svc = EmcSearchEvalService(default_k=5)
        empty_rel = EvalQueryCase(
            query_id="Q-EMPTY-REL",
            retrieved_ids=("C1", "C2"),
            relevant_grades={},
            k=5,
        )
        res_rel = svc.evaluate_query(empty_rel)
        self.assertEqual(res_rel.status_code, "EMPTY_RELEVANT")
        self.assertEqual(res_rel.recall_at_k, 0.0)
        self.assertEqual(res_rel.ndcg_at_k, 0.0)

        empty_hits = EvalQueryCase(
            query_id="Q-EMPTY-HITS",
            retrieved_ids=(),
            relevant_grades={"C1": 2.0},
            k=5,
        )
        res_hits = svc.evaluate_query(empty_hits)
        self.assertEqual(res_hits.status_code, "EMPTY_RETRIEVED")
        self.assertEqual(res_hits.recall_at_k, 0.0)
        self.assertEqual(res_hits.ndcg_at_k, 0.0)
        self.assertGreater(res_hits.idcg_at_k, 0.0)

    def test_all_zero_grades_treated_as_empty_relevant(self) -> None:
        svc = EmcSearchEvalService(default_k=5)
        case = EvalQueryCase(
            query_id="Q-ZERO-GRADES",
            retrieved_ids=("C1",),
            relevant_grades={"C1": 0.0, "C2": 0.0},
            k=5,
        )
        res = svc.evaluate_query(case)
        self.assertEqual(res.status_code, "EMPTY_RELEVANT")
        self.assertEqual(res.ndcg_at_k, 0.0)

    def test_duplicate_retrieved_ids_deduplicated_before_scoring(self) -> None:
        svc = EmcSearchEvalService(default_k=3)
        case = EvalQueryCase(
            query_id="Q-DEDUP",
            retrieved_ids=("C1", "C1", "C2"),
            relevant_grades={"C1": 2.0, "C2": 1.0},
            k=3,
        )
        res = svc.evaluate_query(case)
        self.assertEqual(res.hit_count, 2)
        self.assertAlmostEqual(res.recall_at_k, 1.0, places=6)

    def test_batch_evaluation_separates_scorable_from_empty_buckets(self) -> None:
        svc = EmcSearchEvalService(default_k=3)
        summary = svc.evaluate_batch(
            [
                EvalQueryCase("Q1", ("C1", "C2"), {"C1": 3.0, "C2": 1.0}, k=3),
                EvalQueryCase("Q2", (), {"C1": 3.0}, k=3),
                EvalQueryCase("Q3", ("C1",), {}, k=3),
            ]
        )
        self.assertEqual(summary.total_queries, 3)
        self.assertEqual(summary.scorable_queries, 2)
        self.assertEqual(summary.empty_relevant_count, 1)
        self.assertEqual(summary.empty_retrieved_count, 1)
        self.assertAlmostEqual(summary.macro_recall_at_k, 0.5, places=6)
        self.assertAlmostEqual(summary.all_queries_mean_recall, 1.0 / 3.0, places=6)

    def test_evaluate_search_responses_adapter(self) -> None:
        svc = EmcSearchEvalService(default_k=2)
        hit = ChamberSearchHit(
            chamber_id="ALSE-10M-EV2",
            name="EV2",
            rrf_score=0.032,
            bitmap_rank=1,
            vector_rank=1,
            bitmap_raw_score=0.95,
            vector_raw_score=0.99,
            ips_weight=1.4,
            available_slots=((600, 720),),
            feature_vector=(4.5, 112.0, 220.0, 1.18, 5200.0),
            canonical_bands=("B01_HF_26_80M",),
        )
        resp = SearchResponse(
            query_id="Q-RESP",
            generation=1,
            config_hash="cfg",
            rrf_k=60,
            hits=(hit,),
        )
        summary = svc.evaluate_search_responses([resp], {"Q-RESP": {"ALSE-10M-EV2": 3.0}}, k=2)
        self.assertAlmostEqual(summary.macro_recall_at_k, 1.0, places=6)
        self.assertAlmostEqual(summary.macro_ndcg_at_k, 1.0, places=6)


if __name__ == "__main__":
    unittest.main()
