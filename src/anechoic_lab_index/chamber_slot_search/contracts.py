"""Contracts for multi-channel EMC chamber retrieval, RRF fusion, and conflict filtering."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ChamberSearchQuery:
    query_id: str
    required_bands: tuple[str, ...] = ()
    min_freq_mhz: float = 26.0
    max_freq_mhz: float = 40000.0
    required_load_kg: float = 0.0
    min_field_vm: float = 0.0
    target_vector: tuple[float, float, float, float, float] = (3.0, 105.0, 160.0, 1.25, 2500.0)
    window_start: int | None = None
    window_end: int | None = None
    top_k: int = 5
    rrf_k: int = 60
    use_ips: bool = True
    bitmap_weight: float = 1.0
    vector_weight: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "required_bands": list(self.required_bands),
            "min_freq_mhz": self.min_freq_mhz,
            "max_freq_mhz": self.max_freq_mhz,
            "required_load_kg": self.required_load_kg,
            "min_field_vm": self.min_field_vm,
            "target_vector": list(self.target_vector),
            "window_start": self.window_start,
            "window_end": self.window_end,
            "top_k": self.top_k,
            "rrf_k": self.rrf_k,
            "use_ips": self.use_ips,
            "bitmap_weight": self.bitmap_weight,
            "vector_weight": self.vector_weight,
        }


@dataclass(frozen=True)
class VectorRecallCandidate:
    chamber_id: str
    cosine_similarity: float
    feature_vector: tuple[float, float, float, float, float]


@dataclass(frozen=True)
class ChamberSearchHit:
    chamber_id: str
    name: str
    rrf_score: float
    bitmap_rank: int | None
    vector_rank: int | None
    bitmap_raw_score: float
    vector_raw_score: float
    ips_weight: float
    available_slots: tuple[tuple[int, int], ...]
    feature_vector: tuple[float, float, float, float, float]
    canonical_bands: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "chamber_id": self.chamber_id,
            "name": self.name,
            "rrf_score": self.rrf_score,
            "bitmap_rank": self.bitmap_rank,
            "vector_rank": self.vector_rank,
            "bitmap_raw_score": self.bitmap_raw_score,
            "vector_raw_score": self.vector_raw_score,
            "ips_weight": self.ips_weight,
            "available_slots": [list(s) for s in self.available_slots],
            "feature_vector": list(self.feature_vector),
            "canonical_bands": list(self.canonical_bands),
        }


@dataclass(frozen=True)
class SearchResponse:
    query_id: str
    generation: int
    config_hash: str
    rrf_k: int
    hits: tuple[ChamberSearchHit, ...]
    filtered_out_chambers: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    cache_hit: bool = False
    status: str = "OK"

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "generation": self.generation,
            "config_hash": self.config_hash,
            "rrf_k": self.rrf_k,
            "hits": [h.to_dict() for h in self.hits],
            "filtered_out_chambers": list(self.filtered_out_chambers),
            "cache_hit": self.cache_hit,
            "status": self.status,
        }
