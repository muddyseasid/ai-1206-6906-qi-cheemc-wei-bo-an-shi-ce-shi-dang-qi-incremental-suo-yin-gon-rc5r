"""Contracts for RF power amplifier fault tombstones and half-open schedule window filtering."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

VALID_FAULT_REASONS: frozenset[str] = frozenset(
    {"AMP_PA_FAULT", "CAL_EXPIRED", "VSWR_TRIP", "THERMAL_SHUTDOWN", "CHAMBER_MAINT"}
)


@dataclass(frozen=True)
class AmpFaultRecord:
    tombstone_id: str
    chamber_id: str
    amp_unit: str
    start_min: int
    end_min: int
    reason_code: str
    severity: str = "HIGH"
    active: bool = True
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RevokedSlotRejection:
    chamber_id: str
    slot_start: int
    slot_end: int
    tombstone_id: str
    amp_unit: str
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WindowCheckResult:
    chamber_id: str
    start_min: int
    end_min: int
    blocked: bool
    reason_code: str
    blocking_tombstones: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "chamber_id": self.chamber_id,
            "start_min": self.start_min,
            "end_min": self.end_min,
            "blocked": self.blocked,
            "reason_code": self.reason_code,
            "blocking_tombstones": list(self.blocking_tombstones),
        }


@dataclass(frozen=True)
class RevocationBatchResult:
    applied_tombstones: tuple[AmpFaultRecord, ...]
    rejected_faults: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    active_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "applied_tombstones": [t.to_dict() for t in self.applied_tombstones],
            "rejected_faults": list(self.rejected_faults),
            "active_count": self.active_count,
        }
