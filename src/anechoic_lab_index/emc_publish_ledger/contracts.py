"""Contracts for EMC publish, revocation, and rollback receipt ledgers."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

VALID_LEDGER_ACTIONS: frozenset[str] = frozenset(
    {
        "PUBLISH",
        "REVOKE_PA_FAULT",
        "ROLLBACK",
        "SEED_INIT",
        "EVAL_SNAPSHOT",
        "CORRECT_WITHDRAWAL",
    }
)


@dataclass(frozen=True)
class LedgerReceipt:
    seq_no: int
    receipt_id: str
    action: str
    generation: int
    config_hash: str
    chamber_ids: tuple[str, ...]
    reason_code: str
    created_at: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "receipt_id": self.receipt_id,
            "action": self.action,
            "generation": self.generation,
            "config_hash": self.config_hash,
            "chamber_ids": list(self.chamber_ids),
            "reason_code": self.reason_code,
            "created_at": self.created_at,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class LedgerSummaryView:
    config_hash: str
    total_receipts: int
    action_counts: dict[str, int]
    latest_generation: int
    latest_receipt_id: str | None
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LedgerExportReport:
    target_path: str
    receipt_count: int
    config_hash: str
    payload_sha256: str
    atomic_replaced: bool
    status: str
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
