"""Contracts for generation snapshots, optimistic commits, rollbacks, and invalidation broadcasts."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class InvalidationBroadcast:
    old_config_hash: str
    new_config_hash: str
    bitmap_cleared: int
    search_cleared: int
    ledger_cleared: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class VaultSnapshotView:
    active_generation: int
    config_hash: str
    tx_seq: int
    status: str
    updated_at: str
    available_generations: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_generation": self.active_generation,
            "config_hash": self.config_hash,
            "tx_seq": self.tx_seq,
            "status": self.status,
            "updated_at": self.updated_at,
            "available_generations": list(self.available_generations),
        }


@dataclass(frozen=True)
class GenerationCommitResult:
    generation: int
    config_hash: str
    tx_seq: int
    status: str
    invalidation: InvalidationBroadcast
    receipt_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation": self.generation,
            "config_hash": self.config_hash,
            "tx_seq": self.tx_seq,
            "status": self.status,
            "invalidation": self.invalidation.to_dict(),
            "receipt_id": self.receipt_id,
        }


@dataclass(frozen=True)
class GenerationRollbackResult:
    restored_generation: int
    previous_generation: int
    config_hash: str
    tx_seq: int
    chambers: list[dict[str, Any]] = field(default_factory=list)
    tombstones: list[dict[str, Any]] = field(default_factory=list)
    invalidation: InvalidationBroadcast | None = None
    receipt_id: str | None = None
    alias_map: dict[str, str] = field(default_factory=dict)
    lineage: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "restored_generation": self.restored_generation,
            "previous_generation": self.previous_generation,
            "config_hash": self.config_hash,
            "tx_seq": self.tx_seq,
            "chamber_count": len(self.chambers),
            "tombstone_count": len(self.tombstones),
            "invalidation": self.invalidation.to_dict() if self.invalidation else None,
            "receipt_id": self.receipt_id,
            "alias_map": dict(self.alias_map),
            "lineage": dict(self.lineage),
        }
