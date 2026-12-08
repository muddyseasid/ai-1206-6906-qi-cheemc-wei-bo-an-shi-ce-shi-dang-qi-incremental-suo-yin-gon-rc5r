"""Contracts for Welford online feature calibration, batch-invariant scoring, and OOD detection."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class WelfordFeatureStats:
    count: int
    means: tuple[float, ...]
    m2s: tuple[float, ...]
    variances: tuple[float, ...]
    stds: tuple[float, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "means": list(self.means),
            "m2s": list(self.m2s),
            "variances": list(self.variances),
            "stds": list(self.stds),
        }


@dataclass(frozen=True)
class FitCandidateInput:
    chamber_id: str
    feature_vector: tuple[float, ...]
    min_freq_mhz: float = 26.0
    max_freq_mhz: float = 40000.0
    required_field_vm: float = 150.0
    rrf_score: float = 0.0
    is_valid: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "chamber_id": self.chamber_id,
            "feature_vector": list(self.feature_vector),
            "min_freq_mhz": self.min_freq_mhz,
            "max_freq_mhz": self.max_freq_mhz,
            "required_field_vm": self.required_field_vm,
            "rrf_score": self.rrf_score,
            "is_valid": self.is_valid,
        }


@dataclass(frozen=True)
class OodCheckResult:
    rejected: bool
    reason_code: str
    distance: float
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CalibratedFitResult:
    chamber_id: str
    fit_score: float
    calibrated_prob: float
    z_scores: tuple[float, ...]
    ood_rejected: bool
    reason_code: str
    ood_distance: float
    is_valid: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chamber_id": self.chamber_id,
            "fit_score": self.fit_score,
            "calibrated_prob": self.calibrated_prob,
            "z_scores": list(self.z_scores),
            "ood_rejected": self.ood_rejected,
            "reason_code": self.reason_code,
            "ood_distance": self.ood_distance,
            "is_valid": self.is_valid,
            "metadata": dict(self.metadata),
        }
