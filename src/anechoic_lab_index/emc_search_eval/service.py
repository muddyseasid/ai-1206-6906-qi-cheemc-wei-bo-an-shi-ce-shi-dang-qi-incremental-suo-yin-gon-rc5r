"""Computes Recall@K and NDCG@K safely across empty hits, zero relevant sets, and zero gains."""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from anechoic_lab_index.chamber_slot_search.contracts import SearchResponse

from .contracts import BatchEvalSummary, EvalQueryCase, QueryEvalMetric


class EmcSearchEvalService:
    """Offline evaluation harness for multi-channel EMC chamber retrieval."""

    def __init__(self, default_k: int = 5) -> None:
        if default_k <= 0:
            raise ValueError("default_k must be positive")
        self.default_k = default_k

    @staticmethod
    def _dcg(gains: Sequence[float]) -> float:
        total = 0.0
        for rank, gain in enumerate(gains, start=1):
            if gain > 0.0:
                total += (2.0**gain - 1.0) / math.log2(rank + 1.0)
        return total

    def evaluate_query(self, case: EvalQueryCase) -> QueryEvalMetric:
        k = max(int(case.k or self.default_k), 1)
        positive_rel = {
            cid.upper(): float(grade)
            for cid, grade in case.relevant_grades.items()
            if float(grade) > 0.0
        }
        rel_count = len(positive_rel)

        # Deduplicate retrieved IDs while preserving ranking order
        seen: set[str] = set()
        top_ids: list[str] = []
        for raw_cid in case.retrieved_ids:
            cid = str(raw_cid).upper()
            if cid not in seen:
                seen.add(cid)
                top_ids.append(cid)
            if len(top_ids) >= k:
                break

        if rel_count == 0:
            return QueryEvalMetric(
                query_id=case.query_id,
                k=k,
                recall_at_k=0.0,
                ndcg_at_k=0.0,
                dcg_at_k=0.0,
                idcg_at_k=0.0,
                hit_count=0,
                relevant_count=0,
                status_code="EMPTY_RELEVANT",
            )

        if not top_ids:
            ideal_gains = sorted(positive_rel.values(), reverse=True)[:k]
            idcg = round(self._dcg(ideal_gains), 8)
            return QueryEvalMetric(
                query_id=case.query_id,
                k=k,
                recall_at_k=0.0,
                ndcg_at_k=0.0,
                dcg_at_k=0.0,
                idcg_at_k=idcg,
                hit_count=0,
                relevant_count=rel_count,
                status_code="EMPTY_RETRIEVED",
            )

        gains = [positive_rel.get(cid, 0.0) for cid in top_ids]
        hits = sum(1 for g in gains if g > 0.0)
        recall = hits / rel_count

        dcg = self._dcg(gains)
        ideal_gains = sorted(positive_rel.values(), reverse=True)[:k]
        idcg = self._dcg(ideal_gains)

        if idcg <= 0.0:
            return QueryEvalMetric(
                query_id=case.query_id,
                k=k,
                recall_at_k=round(recall, 8),
                ndcg_at_k=0.0,
                dcg_at_k=round(dcg, 8),
                idcg_at_k=0.0,
                hit_count=hits,
                relevant_count=rel_count,
                status_code="ALL_ZERO_GAINS",
            )

        ndcg = dcg / idcg
        return QueryEvalMetric(
            query_id=case.query_id,
            k=k,
            recall_at_k=round(recall, 8),
            ndcg_at_k=round(ndcg, 8),
            dcg_at_k=round(dcg, 8),
            idcg_at_k=round(idcg, 8),
            hit_count=hits,
            relevant_count=rel_count,
            status_code="OK",
        )

    def evaluate_batch(self, cases: Iterable[EvalQueryCase]) -> BatchEvalSummary:
        metrics = [self.evaluate_query(case) for case in cases]
        total = len(metrics)
        if total == 0:
            return BatchEvalSummary(
                total_queries=0,
                scorable_queries=0,
                empty_relevant_count=0,
                empty_retrieved_count=0,
                all_zero_gain_count=0,
                macro_recall_at_k=0.0,
                macro_ndcg_at_k=0.0,
                all_queries_mean_recall=0.0,
                all_queries_mean_ndcg=0.0,
                per_query=(),
            )

        empty_rel = sum(1 for m in metrics if m.status_code == "EMPTY_RELEVANT")
        empty_ret = sum(1 for m in metrics if m.status_code == "EMPTY_RETRIEVED")
        zero_gain = sum(1 for m in metrics if m.status_code == "ALL_ZERO_GAINS")

        scorable = [m for m in metrics if m.status_code not in {"EMPTY_RELEVANT", "ALL_ZERO_GAINS"}]
        scorable_count = len(scorable)
        macro_recall = (
            sum(m.recall_at_k for m in scorable) / scorable_count if scorable_count > 0 else 0.0
        )
        macro_ndcg = (
            sum(m.ndcg_at_k for m in scorable) / scorable_count if scorable_count > 0 else 0.0
        )
        all_mean_recall = sum(m.recall_at_k for m in metrics) / total
        all_mean_ndcg = sum(m.ndcg_at_k for m in metrics) / total

        return BatchEvalSummary(
            total_queries=total,
            scorable_queries=scorable_count,
            empty_relevant_count=empty_rel,
            empty_retrieved_count=empty_ret,
            all_zero_gain_count=zero_gain,
            macro_recall_at_k=round(macro_recall, 8),
            macro_ndcg_at_k=round(macro_ndcg, 8),
            all_queries_mean_recall=round(all_mean_recall, 8),
            all_queries_mean_ndcg=round(all_mean_ndcg, 8),
            per_query=tuple(metrics),
        )

    def evaluate_search_responses(
        self,
        responses: Sequence[SearchResponse],
        ground_truth: dict[str, dict[str, float]],
        k: int | None = None,
    ) -> BatchEvalSummary:
        eff_k = k or self.default_k
        cases = [
            EvalQueryCase(
                query_id=resp.query_id,
                retrieved_ids=tuple(hit.chamber_id for hit in resp.hits),
                relevant_grades=ground_truth.get(resp.query_id, {}),
                k=eff_k,
            )
            for resp in responses
        ]
        return self.evaluate_batch(cases)
