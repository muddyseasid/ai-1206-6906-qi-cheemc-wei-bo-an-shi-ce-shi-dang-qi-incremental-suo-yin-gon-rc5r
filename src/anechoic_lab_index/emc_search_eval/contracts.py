"""Contracts for offline EMC chamber search evaluation metrics."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class EvalQueryCase:
    query_id: str
    retrieved_ids: tuple[str, ...]
    relevant_grades: dict[str, float]
    k: int = 5

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "retrieved_ids": list(self.retrieved_ids),
            "relevant_grades": dict(self.relevant_grades),
            "k": self.k,
        }


@dataclass(frozen=True)
class QueryEvalMetric:
    query_id: str
    k: int
    recall_at_k: float
    ndcg_at_k: float
    dcg_at_k: float
    idcg_at_k: float
    hit_count: int
    relevant_count: int
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BatchEvalSummary:
    total_queries: int
    scorable_queries: int
    empty_relevant_count: int
    empty_retrieved_count: int
    all_zero_gain_count: int
    macro_recall_at_k: float
    macro_ndcg_at_k: float
    all_queries_mean_recall: float
    all_queries_mean_ndcg: float
    per_query: tuple[QueryEvalMetric, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_queries": self.total_queries,
            "scorable_queries": self.scorable_queries,
            "empty_relevant_count": self.empty_relevant_count,
            "empty_retrieved_count": self.empty_retrieved_count,
            "all_zero_gain_count": self.all_zero_gain_count,
            "macro_recall_at_k": self.macro_recall_at_k,
            "macro_ndcg_at_k": self.macro_ndcg_at_k,
            "all_queries_mean_recall": self.all_queries_mean_recall,
            "all_queries_mean_ndcg": self.all_queries_mean_ndcg,
            "per_query": [q.to_dict() for q in self.per_query],
        }
