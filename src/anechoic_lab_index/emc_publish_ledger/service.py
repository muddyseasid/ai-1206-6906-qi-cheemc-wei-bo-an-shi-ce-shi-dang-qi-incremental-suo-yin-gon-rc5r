"""Records generation receipts and atomically exports JSON snapshots via os.replace."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from anechoic_lab_index.wal_store import SQLiteWalStore

from .contracts import (
    VALID_LEDGER_ACTIONS,
    LedgerExportReport,
    LedgerReceipt,
    LedgerSummaryView,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class EmcPublishLedgerService:
    """Maintains an ordered audit ledger of publish/revoke/rollback receipts."""

    def __init__(self, wal_store: SQLiteWalStore | None = None) -> None:
        self.wal_store = wal_store
        self._memory_receipts: list[LedgerReceipt] = []
        self._next_seq: int = 1
        self._active_config_hash: str = "bootstrap"
        self._summary_cache: dict[str, LedgerSummaryView] = {}
        self._invalidation_count: int = 0

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    @property
    def cache_size(self) -> int:
        return len(self._summary_cache)

    def invalidate_for_config(self, new_config_hash: str) -> int:
        if new_config_hash == self._active_config_hash:
            return 0
        cleared = len(self._summary_cache)
        self._summary_cache.clear()
        self._active_config_hash = new_config_hash
        self._invalidation_count += 1
        return cleared

    def append_receipt(
        self,
        action: str,
        generation: int,
        config_hash: str,
        chamber_ids: Iterable[str],
        reason_code: str = "OK",
        detail: dict[str, Any] | None = None,
        receipt_id: str | None = None,
    ) -> LedgerReceipt:
        norm_action = action.strip().upper()
        if norm_action not in VALID_LEDGER_ACTIONS:
            raise ValueError(f"Unsupported ledger action: {action}")
        if config_hash != self._active_config_hash:
            self.invalidate_for_config(config_hash)

        cids = tuple(sorted(str(c).upper() for c in chamber_ids))
        created_at = _utc_now()
        detail_dict = dict(detail or {})
        rid = receipt_id or self._generate_receipt_id(norm_action, generation, config_hash, cids)

        if self.wal_store is not None:
            seq_no = self.wal_store.record_ledger_entry(
                receipt_id=rid,
                action=norm_action,
                generation=generation,
                config_hash=config_hash,
                chamber_ids=list(cids),
                reason_code=reason_code,
                detail=detail_dict,
                created_at=created_at,
            )
        else:
            seq_no = self._next_seq
            self._next_seq += 1

        receipt = LedgerReceipt(
            seq_no=seq_no,
            receipt_id=rid,
            action=norm_action,
            generation=generation,
            config_hash=config_hash,
            chamber_ids=cids,
            reason_code=reason_code,
            created_at=created_at,
            detail=detail_dict,
        )
        self._memory_receipts.append(receipt)
        self._summary_cache.clear()
        return receipt

    def _generate_receipt_id(
        self,
        action: str,
        generation: int,
        config_hash: str,
        chamber_ids: tuple[str, ...],
    ) -> str:
        seq_hint = len(self._memory_receipts) + 1
        if self.wal_store is not None:
            seq_hint = max(seq_hint, len(self.wal_store.fetch_ledger_entries(limit=1000)) + 1)
        seed = json.dumps(
            {
                "seq": seq_hint,
                "action": action,
                "gen": generation,
                "cfg": config_hash,
                "chambers": list(chamber_ids),
            },
            sort_keys=True,
        ).encode("utf-8")
        digest = hashlib.sha256(seed).hexdigest()[:10]
        return f"RCPT-G{generation}-{seq_hint:04d}-{digest}"

    def list_receipts(self, limit: int = 100) -> list[LedgerReceipt]:
        if self.wal_store is not None:
            rows = self.wal_store.fetch_ledger_entries(limit=limit)
            return [
                LedgerReceipt(
                    seq_no=r["seq_no"],
                    receipt_id=r["receipt_id"],
                    action=r["action"],
                    generation=r["generation"],
                    config_hash=r["config_hash"],
                    chamber_ids=tuple(r["chamber_ids"]),
                    reason_code=r["reason_code"],
                    created_at=r["created_at"],
                    detail=r["detail"],
                )
                for r in rows
            ]
        return list(self._memory_receipts[:limit])

    def summarize(self, config_hash: str | None = None) -> LedgerSummaryView:
        effective_hash = config_hash or self._active_config_hash
        if effective_hash != self._active_config_hash:
            self.invalidate_for_config(effective_hash)

        cached = self._summary_cache.get(effective_hash)
        if cached is not None:
            return LedgerSummaryView(
                config_hash=cached.config_hash,
                total_receipts=cached.total_receipts,
                action_counts=dict(cached.action_counts),
                latest_generation=cached.latest_generation,
                latest_receipt_id=cached.latest_receipt_id,
                cache_hit=True,
            )

        receipts = self.list_receipts(limit=10000)
        counts: dict[str, int] = {}
        latest_gen = 0
        latest_id: str | None = None
        for r in receipts:
            counts[r.action] = counts.get(r.action, 0) + 1
            latest_gen = r.generation
            latest_id = r.receipt_id

        summary = LedgerSummaryView(
            config_hash=effective_hash,
            total_receipts=len(receipts),
            action_counts=counts,
            latest_generation=latest_gen,
            latest_receipt_id=latest_id,
            cache_hit=False,
        )
        self._summary_cache[effective_hash] = summary
        return summary

    def export_snapshot_json(self, target_path: str | Path) -> LedgerExportReport:
        dest = Path(target_path)
        receipts = self.list_receipts(limit=10000)
        payload_obj = {
            "config_hash": self._active_config_hash,
            "receipt_count": len(receipts),
            "exported_at": _utc_now(),
            "receipts": [r.to_dict() for r in receipts],
        }
        serialized = json.dumps(payload_obj, ensure_ascii=False, indent=2, sort_keys=True)
        payload_sha = hashlib.sha256(serialized.encode("utf-8")).hexdigest()

        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".ledger_", suffix=".tmp", dir=str(dest.parent)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(serialized)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, dest)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise
        except OSError as exc:
            return LedgerExportReport(
                target_path=str(dest),
                receipt_count=len(receipts),
                config_hash=self._active_config_hash,
                payload_sha256=payload_sha,
                atomic_replaced=False,
                status="EXPORT_IO_ERROR",
                error=str(exc),
            )

        return LedgerExportReport(
            target_path=str(dest),
            receipt_count=len(receipts),
            config_hash=self._active_config_hash,
            payload_sha256=payload_sha,
            atomic_replaced=True,
            status="EXPORTED_OK",
        )
