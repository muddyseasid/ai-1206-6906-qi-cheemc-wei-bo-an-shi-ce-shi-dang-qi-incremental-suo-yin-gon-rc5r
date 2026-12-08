"""Offline retrieval evaluation (Recall@K / NDCG@K) with empty-set zero-division safety."""

from .contracts import (
    BatchEvalSummary,
    EvalQueryCase,
    QueryEvalMetric,
)
from .service import EmcSearchEvalService

__all__ = [
    "BatchEvalSummary",
    "EmcSearchEvalService",
    "EvalQueryCase",
    "QueryEvalMetric",
]
