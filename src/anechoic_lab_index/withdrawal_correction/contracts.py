"""Contracts for erroneous-withdrawal scope analysis and correction strategy planning."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: Surgical forward correction: only the fingerprinted withdrawal scope is reversed on the
#: current effective version; later normal schedules are untouched and the alias/index view
#: is rebuilt from the effective alias map.
DECISION_LOCAL_PATCH = "LOCAL_PATCH"
STRATEGY_LOCAL_PATCH = "local_patch"

#: Full version rollback to the generation before the erroneous withdrawal, followed by a
#: monotonic re-publish that replays the later legitimate lineage. Historical generations are
#: preserved and never overwritten.
DECISION_FULL_REPLAY_ROLLBACK = "FULL_REPLAY_ROLLBACK"
STRATEGY_FULL_REPLAY_ROLLBACK = "full_replay_rollback"

STRATEGY_ALIASES: dict[str, str] = {
    "auto": "auto",
    "": "auto",
    "local": STRATEGY_LOCAL_PATCH,
    "local_patch": STRATEGY_LOCAL_PATCH,
    "LOCAL_PATCH": STRATEGY_LOCAL_PATCH,
    "patch": STRATEGY_LOCAL_PATCH,
    "局部修补": STRATEGY_LOCAL_PATCH,
    "rollback": STRATEGY_FULL_REPLAY_ROLLBACK,
    "full": STRATEGY_FULL_REPLAY_ROLLBACK,
    "full_rollback": STRATEGY_FULL_REPLAY_ROLLBACK,
    "full_replay": STRATEGY_FULL_REPLAY_ROLLBACK,
    "full_replay_rollback": STRATEGY_FULL_REPLAY_ROLLBACK,
    "FULL_REPLAY_ROLLBACK": STRATEGY_FULL_REPLAY_ROLLBACK,
    "整版回退": STRATEGY_FULL_REPLAY_ROLLBACK,
}

#: Planner reason codes (also surfaced in the correction result and ledger detail).
REASON_FINGERPRINT_UNRESOLVED = "WITHDRAWAL_FINGERPRINT_UNRESOLVED"
REASON_TOMBSTONES_WIDE = "CORRECTION_SCOPE_TOMBSTONES_WIDE"
REASON_CHAMBERS_WIDE = "CORRECTION_SCOPE_CHAMBERS_WIDE"
REASON_SLOTS_WIDE = "CORRECTION_SCOPE_SLOTS_WIDE"
REASON_ALIAS_CLASSES_WIDE = "CORRECTION_ALIAS_SCOPE_WIDE"
REASON_ALIAS_DRIFT = "CORRECTION_ALIAS_MAP_DRIFT"
REASON_WITHIN_LOCAL_LIMITS = "CORRECTION_SCOPE_WITHIN_LOCAL_LIMITS"
REASON_EXPLICIT_OVERRIDE = "CORRECTION_STRATEGY_EXPLICIT_OVERRIDE"


def normalize_strategy(value: str | None) -> str:
    """Normalize user/API strategy tokens to ``auto`` / ``local_patch`` / ``full_replay_rollback``."""
    if value is None:
        return "auto"
    key = str(value).strip()
    return STRATEGY_ALIASES.get(key, STRATEGY_ALIASES.get(key.upper(), "auto"))


@dataclass(frozen=True)
class CorrectionThresholds:
    max_local_tombstones: int = 2
    max_local_chambers: int = 1
    max_local_slots: int = 2
    max_local_alias_classes: int = 3

    def to_dict(self) -> dict[str, int]:
        return {
            "max_local_tombstones": self.max_local_tombstones,
            "max_local_chambers": self.max_local_chambers,
            "max_local_slots": self.max_local_slots,
            "max_local_alias_classes": self.max_local_alias_classes,
        }


@dataclass(frozen=True)
class WithdrawalScope:
    """Blast radius of one fingerprinted withdrawal batch across schedules and band aliases."""

    withdrawal_fingerprint: str
    resolved: bool
    withdrawal_receipt_seq: int | None = None
    withdrawal_generation: int | None = None
    base_generation: int | None = None
    tombstone_ids: tuple[str, ...] = ()
    tombstones: tuple[dict[str, Any], ...] = ()
    affected_chamber_ids: tuple[str, ...] = ()
    affected_slots: tuple[dict[str, Any], ...] = ()
    affected_band_codes: tuple[str, ...] = ()
    alias_class_tokens: dict[str, tuple[str, ...]] = field(default_factory=dict)
    alias_map_digest_withdrawal: str = ""
    alias_map_digest_effective: str = ""
    alias_drift_classes: tuple[str, ...] = ()
    later_generations: tuple[int, ...] = ()
    resolution_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "withdrawal_fingerprint": self.withdrawal_fingerprint,
            "resolved": self.resolved,
            "withdrawal_receipt_seq": self.withdrawal_receipt_seq,
            "withdrawal_generation": self.withdrawal_generation,
            "base_generation": self.base_generation,
            "tombstone_ids": list(self.tombstone_ids),
            "tombstones": [dict(t) for t in self.tombstones],
            "affected_chamber_ids": list(self.affected_chamber_ids),
            "affected_slots": [dict(s) for s in self.affected_slots],
            "affected_band_codes": list(self.affected_band_codes),
            "alias_class_tokens": {k: list(v) for k, v in sorted(self.alias_class_tokens.items())},
            "alias_map_digest_withdrawal": self.alias_map_digest_withdrawal,
            "alias_map_digest_effective": self.alias_map_digest_effective,
            "alias_drift_classes": list(self.alias_drift_classes),
            "later_generations": list(self.later_generations),
            "resolution_note": self.resolution_note,
        }


@dataclass(frozen=True)
class CorrectionPlan:
    """Decision output: whether the erroneous withdrawal is patched locally or replayed via rollback."""

    decision: str
    strategy: str
    forced: bool
    scope: WithdrawalScope
    reasons: tuple[str, ...]
    thresholds: CorrectionThresholds

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "strategy": self.strategy,
            "forced": self.forced,
            "reasons": list(self.reasons),
            "thresholds": self.thresholds.to_dict(),
            "scope": self.scope.to_dict(),
        }
