"""Welford online robust fit calibration, batch-invariant scoring, and OOD band rejection."""

from .contracts import (
    CalibratedFitResult,
    FitCandidateInput,
    OodCheckResult,
    WelfordFeatureStats,
)
from .service import TestFitCalibratorService, WelfordAccumulator

__all__ = [
    "CalibratedFitResult",
    "FitCandidateInput",
    "OodCheckResult",
    "TestFitCalibratorService",
    "WelfordAccumulator",
    "WelfordFeatureStats",
]
