"""Data contracts for EMC anechoic chamber schedule delta ingestion."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

NULL_SENTINELS: frozenset[str] = frozenset(
    {"", "-", "--", "N/A", "NA", "NULL", "NONE", "NIL", "未知", "未填写", "待定"}
)


@dataclass(frozen=True)
class SlotWindowSpec:
    start_min: int
    end_min: int

    def to_list(self) -> list[int]:
        return [self.start_min, self.end_min]


@dataclass(frozen=True)
class NormalizedChamberDelta:
    event_id: str
    chamber_id: str
    op: str
    canonical_bands: tuple[str, ...]
    max_load_kg: float | None
    quiet_zone_m: float | None
    shield_db: float | None
    max_field_vm: float | None
    vswr: float | None
    slots: tuple[SlotWindowSpec, ...]
    payload_digest: str
    amp_units: tuple[str, ...] = ()
    propensity: float | None = None
    name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "chamber_id": self.chamber_id,
            "op": self.op,
            "canonical_bands": list(self.canonical_bands),
            "max_load_kg": self.max_load_kg,
            "quiet_zone_m": self.quiet_zone_m,
            "shield_db": self.shield_db,
            "max_field_vm": self.max_field_vm,
            "vswr": self.vswr,
            "slots": [s.to_list() for s in self.slots],
            "payload_digest": self.payload_digest,
            "amp_units": list(self.amp_units),
            "propensity": self.propensity,
            "name": self.name,
        }


@dataclass(frozen=True)
class QuarantinedDelta:
    event_id: str
    chamber_id: str | None
    reason_code: str
    detail: str
    raw_record: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DeltaIngestResult:
    accepted_events: tuple[NormalizedChamberDelta, ...]
    quarantined_records: tuple[QuarantinedDelta, ...]
    deduplicated_count: int
    alias_map: dict[str, str]
    batch_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted_events": [item.to_dict() for item in self.accepted_events],
            "quarantined_records": [item.to_dict() for item in self.quarantined_records],
            "deduplicated_count": self.deduplicated_count,
            "alias_map": dict(self.alias_map),
            "batch_digest": self.batch_digest,
        }
