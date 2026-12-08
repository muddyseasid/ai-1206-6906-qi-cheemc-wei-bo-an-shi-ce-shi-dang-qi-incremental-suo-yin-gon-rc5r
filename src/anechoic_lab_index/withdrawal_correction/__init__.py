"""Erroneous withdrawal correction: scope analysis and local-patch vs rollback-replay planning."""

from .contracts import (
    DECISION_FULL_REPLAY_ROLLBACK,
    DECISION_LOCAL_PATCH,
    STRATEGY_FULL_REPLAY_ROLLBACK,
    STRATEGY_LOCAL_PATCH,
    CorrectionPlan,
    CorrectionThresholds,
    WithdrawalScope,
    normalize_strategy,
)
from .service import (
    WithdrawalCorrectionPlanner,
    alias_map_digest,
    compute_withdrawal_fingerprint,
    withdrawal_fingerprint_digest,
)

__all__ = [
    "DECISION_FULL_REPLAY_ROLLBACK",
    "DECISION_LOCAL_PATCH",
    "STRATEGY_FULL_REPLAY_ROLLBACK",
    "STRATEGY_LOCAL_PATCH",
    "CorrectionPlan",
    "CorrectionThresholds",
    "WithdrawalScope",
    "WithdrawalCorrectionPlanner",
    "alias_map_digest",
    "compute_withdrawal_fingerprint",
    "normalize_strategy",
    "withdrawal_fingerprint_digest",
]
