"""Multi-channel chamber slot search with RRF fusion, IPS debiasing, and fault filtering."""

from .contracts import (
    ChamberSearchHit,
    ChamberSearchQuery,
    SearchResponse,
    VectorRecallCandidate,
)
from .service import ChamberSlotSearchService

__all__ = [
    "ChamberSearchHit",
    "ChamberSearchQuery",
    "ChamberSlotSearchService",
    "SearchResponse",
    "VectorRecallCandidate",
]
