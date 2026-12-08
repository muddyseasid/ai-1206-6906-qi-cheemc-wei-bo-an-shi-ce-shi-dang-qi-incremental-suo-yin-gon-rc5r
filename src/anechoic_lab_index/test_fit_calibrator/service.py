"""Welford single-pass variance stabilization, batch-invariant scoring, and OOD gating."""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from anechoic_lab_index.chamber_slot_search.contracts import ChamberSearchHit

from .contracts import (
    CalibratedFitResult,
    FitCandidateInput,
    OodCheckResult,
    WelfordFeatureStats,
)


class WelfordAccumulator:
    """Single-pass Welford online mean/M2 accumulator immune to catastrophic cancellation."""

    def __init__(self, dims: int, eps: float = 1e-8) -> None:
        if dims <= 0:
            raise ValueError("dims must be positive")
        self.dims = dims
        self.eps = eps
        self.count = 0
        self.means = [0.0] * dims
        self.m2s = [0.0] * dims

    def update(self, vector: Sequence[float]) -> None:
        if len(vector) != self.dims:
            raise ValueError(f"Expected {self.dims} dimensions, got {len(vector)}")
        self.count += 1
        n = self.count
        for i, raw in enumerate(vector):
            x = float(raw)
            delta = x - self.means[i]
            self.means[i] += delta / n
            delta2 = x - self.means[i]
            self.m2s[i] += delta * delta2

    def update_many(self, vectors: Iterable[Sequence[float]]) -> None:
        for vec in vectors:
            self.update(vec)

    def snapshot(self) -> WelfordFeatureStats:
        denom = max(self.count, 1)
        variances = tuple(max(m2 / denom, 0.0) for m2 in self.m2s)
        stds = tuple(math.sqrt(var + self.eps) for var in variances)
        return WelfordFeatureStats(
            count=self.count,
            means=tuple(self.means),
            m2s=tuple(self.m2s),
            variances=variances,
            stds=stds,
        )


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


class TestFitCalibratorService:
    """Scores EMC chamber suitability with locked Welford baseline stats and batch invariance."""

    def __init__(
        self,
        dims: int = 5,
        eps: float = 1e-8,
        ood_threshold: float = 3.5,
        freq_min_mhz: float = 26.0,
        freq_max_mhz: float = 40000.0,
        max_allowed_field_vm: float = 400.0,
    ) -> None:
        self.dims = dims
        self.eps = eps
        self.ood_threshold = ood_threshold
        self.freq_min_mhz = freq_min_mhz
        self.freq_max_mhz = freq_max_mhz
        self.max_allowed_field_vm = max_allowed_field_vm
        self._accumulator = WelfordAccumulator(dims=dims, eps=eps)
        self._locked_stats: WelfordFeatureStats | None = None
        # Default feature weights: +quiet_zone, +shield_db, +max_field, -vswr, +max_load
        self.feature_weights: tuple[float, ...] = (0.25, 0.30, 0.25, -0.15, 0.20)

    def fit_baseline(self, vectors: Iterable[Sequence[float]]) -> WelfordFeatureStats:
        self._accumulator = WelfordAccumulator(dims=self.dims, eps=self.eps)
        self._accumulator.update_many(vectors)
        self._locked_stats = self._accumulator.snapshot()
        return self._locked_stats

    def lock_stats(self, stats: WelfordFeatureStats) -> None:
        if len(stats.means) != self.dims or len(stats.stds) != self.dims:
            raise ValueError("Stats dimensionality mismatch")
        self._locked_stats = stats

    def get_stats(self) -> WelfordFeatureStats:
        if self._locked_stats is not None:
            return self._locked_stats
        return self._accumulator.snapshot()

    def check_ood(
        self,
        candidate: FitCandidateInput,
        z_scores: tuple[float, ...],
    ) -> OodCheckResult:
        if candidate.min_freq_mhz > candidate.max_freq_mhz:
            return OodCheckResult(
                rejected=True,
                reason_code="INVALID_FREQ_RANGE",
                distance=float("inf"),
                detail="min_freq_mhz exceeds max_freq_mhz",
            )
        if candidate.min_freq_mhz < self.freq_min_mhz or candidate.max_freq_mhz > self.freq_max_mhz:
            return OodCheckResult(
                rejected=True,
                reason_code="OOD_FREQUENCY_BAND",
                distance=999.0,
                detail=f"requested band [{candidate.min_freq_mhz}, {candidate.max_freq_mhz}] MHz outside [{self.freq_min_mhz}, {self.freq_max_mhz}]",
            )
        if candidate.required_field_vm <= 0.0 or candidate.required_field_vm > self.max_allowed_field_vm:
            return OodCheckResult(
                rejected=True,
                reason_code="OOD_FIELD_STRENGTH",
                distance=999.0,
                detail=f"required_field_vm={candidate.required_field_vm} outside (0, {self.max_allowed_field_vm}]",
            )
        if any(math.isnan(v) or math.isinf(v) for v in candidate.feature_vector):
            return OodCheckResult(
                rejected=True,
                reason_code="OOD_NON_FINITE_FEATURE",
                distance=999.0,
                detail="non-finite feature entry",
            )
        rms_dist = math.sqrt(sum(z * z for z in z_scores) / max(len(z_scores), 1))
        if rms_dist > self.ood_threshold:
            return OodCheckResult(
                rejected=True,
                reason_code="OOD_FEATURE_DISTANCE",
                distance=round(rms_dist, 6),
                detail=f"rms z-distance {rms_dist:.4f} exceeds threshold {self.ood_threshold}",
            )
        return OodCheckResult(
            rejected=False,
            reason_code="IN_DISTRIBUTION",
            distance=round(rms_dist, 6),
            detail="ok",
        )

    def _compute_z_scores(
        self,
        feature_vector: Sequence[float],
        stats: WelfordFeatureStats,
    ) -> tuple[float, ...]:
        z_vals: list[float] = []
        for idx, raw in enumerate(feature_vector):
            x = float(raw)
            if not math.isfinite(x):
                z_vals.append(0.0)
                continue
            z = (x - stats.means[idx]) / stats.stds[idx]
            z_vals.append(round(z, 10))
        return tuple(z_vals)

    def score_single(self, candidate: FitCandidateInput) -> CalibratedFitResult:
        """Score one candidate strictly against locked baseline stats (never batch-normalized)."""
        if not candidate.is_valid:
            return CalibratedFitResult(
                chamber_id=candidate.chamber_id,
                fit_score=0.0,
                calibrated_prob=0.0,
                z_scores=tuple(0.0 for _ in range(self.dims)),
                ood_rejected=True,
                reason_code="PADDING_MASKED",
                ood_distance=0.0,
                is_valid=False,
            )

        if len(candidate.feature_vector) != self.dims:
            raise ValueError(f"Expected {self.dims} features, got {len(candidate.feature_vector)}")

        stats = self.get_stats()
        if stats.count == 0:
            # Cold-start safe fallback without mutating inference state
            stats = WelfordFeatureStats(
                count=1,
                means=tuple(float(v) for v in candidate.feature_vector),
                m2s=tuple(0.0 for _ in range(self.dims)),
                variances=tuple(0.0 for _ in range(self.dims)),
                stds=tuple(math.sqrt(self.eps) for _ in range(self.dims)),
            )

        z_scores = self._compute_z_scores(candidate.feature_vector, stats)
        ood = self.check_ood(candidate, z_scores)
        if ood.rejected:
            return CalibratedFitResult(
                chamber_id=candidate.chamber_id,
                fit_score=0.0,
                calibrated_prob=0.0,
                z_scores=z_scores,
                ood_rejected=True,
                reason_code=ood.reason_code,
                ood_distance=ood.distance,
                is_valid=True,
                metadata={"detail": ood.detail},
            )

        linear_logit = sum(w * z for w, z in zip(self.feature_weights, z_scores))
        rrf_boost = 12.0 * float(candidate.rrf_score)
        fit_score = round(linear_logit + rrf_boost, 10)
        prob = round(_sigmoid(fit_score), 10)
        return CalibratedFitResult(
            chamber_id=candidate.chamber_id,
            fit_score=fit_score,
            calibrated_prob=prob,
            z_scores=z_scores,
            ood_rejected=False,
            reason_code="CALIBRATED_OK",
            ood_distance=ood.distance,
            is_valid=True,
        )

    def score_batch(self, candidates: Sequence[FitCandidateInput]) -> list[CalibratedFitResult]:
        """Score a potentially padded batch while guaranteeing exact invariance with score_single."""
        results: list[CalibratedFitResult] = []
        for item in candidates:
            # Each valid entry uses strictly identical single-sample inference path and locked stats
            results.append(self.score_single(item))
        return results

    def score_search_hits(
        self,
        hits: Iterable[ChamberSearchHit],
        min_freq_mhz: float = 26.0,
        max_freq_mhz: float = 40000.0,
        required_field_vm: float = 150.0,
    ) -> list[CalibratedFitResult]:
        inputs = [
            FitCandidateInput(
                chamber_id=h.chamber_id,
                feature_vector=h.feature_vector,
                min_freq_mhz=min_freq_mhz,
                max_freq_mhz=max_freq_mhz,
                required_field_vm=required_field_vm,
                rrf_score=h.rrf_score,
                is_valid=True,
            )
            for h in hits
        ]
        return self.score_batch(inputs)
