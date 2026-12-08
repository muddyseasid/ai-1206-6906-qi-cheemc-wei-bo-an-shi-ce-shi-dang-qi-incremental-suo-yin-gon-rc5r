"""Manages monotonic/optimistic generation snapshots and broadcasts config_hash invalidations."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable, Iterable

from anechoic_lab_index.band_shield_bitmap.service import BandShieldBitmapService
from anechoic_lab_index.chamber_slot_search.service import ChamberSlotSearchService
from anechoic_lab_index.emc_publish_ledger.service import EmcPublishLedgerService
from anechoic_lab_index.wal_store import SQLiteWalStore, StaleGenerationError

from .contracts import (
    GenerationCommitResult,
    GenerationRollbackResult,
    InvalidationBroadcast,
    VaultSnapshotView,
)


def compute_config_hash(
    policy_params: dict[str, Any],
    generation: int,
    tombstone_digest: str = "",
) -> str:
    """Compute a deterministic SHA-256 fingerprint for policy, generation, and fault state."""
    canonical = json.dumps(
        {
            "policy": policy_params,
            "generation": generation,
            "tombstone_digest": tombstone_digest,
        },
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


class ChamberGenVaultService:
    """Coordinates SQLite WAL optimistic generation switching and downstream cache invalidation."""

    def __init__(
        self,
        wal_store: SQLiteWalStore,
        bitmap_service: BandShieldBitmapService | None = None,
        search_service: ChamberSlotSearchService | None = None,
        ledger_service: EmcPublishLedgerService | None = None,
        policy_params: dict[str, Any] | None = None,
    ) -> None:
        self.wal_store = wal_store
        self.bitmap_service = bitmap_service
        self.search_service = search_service
        self.ledger_service = ledger_service
        self.policy_params: dict[str, Any] = dict(policy_params or {"rrf_k": 60, "ood_threshold": 3.5})
        self._extra_listeners: list[Callable[[str], None]] = []

    def register_invalidation_listener(self, callback: Callable[[str], None]) -> None:
        self._extra_listeners.append(callback)

    def broadcast_config_hash(self, old_hash: str, new_hash: str) -> InvalidationBroadcast:
        bitmap_cleared = (
            self.bitmap_service.invalidate_for_config(new_hash)
            if self.bitmap_service is not None
            else 0
        )
        search_cleared = (
            self.search_service.invalidate_for_config(new_hash)
            if self.search_service is not None
            else 0
        )
        ledger_cleared = (
            self.ledger_service.invalidate_for_config(new_hash)
            if self.ledger_service is not None
            else 0
        )
        for listener in self._extra_listeners:
            listener(new_hash)
        return InvalidationBroadcast(
            old_config_hash=old_hash,
            new_config_hash=new_hash,
            bitmap_cleared=bitmap_cleared,
            search_cleared=search_cleared,
            ledger_cleared=ledger_cleared,
        )

    def update_policy_and_broadcast(
        self,
        updated_params: dict[str, Any],
        tombstone_digest: str = "",
    ) -> InvalidationBroadcast:
        state = self.wal_store.get_pointer()
        old_hash = state.config_hash
        self.policy_params.update(updated_params)
        new_hash = compute_config_hash(
            policy_params=self.policy_params,
            generation=state.active_generation,
            tombstone_digest=tombstone_digest,
        )
        return self.broadcast_config_hash(old_hash=old_hash, new_hash=new_hash)

    def current_view(self) -> VaultSnapshotView:
        ptr = self.wal_store.get_pointer()
        gens = tuple(item["generation"] for item in self.wal_store.list_generations())
        return VaultSnapshotView(
            active_generation=ptr.active_generation,
            config_hash=ptr.config_hash,
            tx_seq=ptr.tx_seq,
            status=ptr.status,
            updated_at=ptr.updated_at,
            available_generations=gens,
        )

    def commit_generation(
        self,
        expected_generation: int,
        chambers_payload: list[dict[str, Any]],
        tombstones_payload: list[dict[str, Any]] | None = None,
        tombstone_digest: str = "",
        note: str = "",
        action: str = "PUBLISH",
        reason_code: str = "OK",
        generation: int | None = None,
        alias_map: dict[str, str] | None = None,
        delta_events: list[dict[str, Any]] | None = None,
        lineage: dict[str, Any] | None = None,
        ledger_detail: dict[str, Any] | None = None,
    ) -> GenerationCommitResult:
        prior = self.wal_store.get_pointer()
        if prior.active_generation != expected_generation:
            raise StaleGenerationError(expected=expected_generation, actual=prior.active_generation)

        # Monotonic history allocation: after a pointer rollback the active generation may be an
        # old id, so the next snapshot must take MAX(history)+1 instead of expected+1. This is
        # what prevents a re-publish from overwriting a historical generation snapshot.
        new_gen = generation if generation is not None else self.wal_store.peek_next_generation()
        tomb_list = list(tombstones_payload or [])
        new_hash = compute_config_hash(
            policy_params=self.policy_params,
            generation=new_gen,
            tombstone_digest=tombstone_digest,
        )
        new_state = self.wal_store.commit_snapshot_if_expected(
            expected_generation=expected_generation,
            new_generation=new_gen,
            config_hash=new_hash,
            chambers_payload=chambers_payload,
            tombstones_payload=tomb_list,
            note=note,
            alias_map=alias_map,
            delta_events=delta_events,
            lineage=lineage,
        )
        broadcast = self.broadcast_config_hash(old_hash=prior.config_hash, new_hash=new_hash)
        receipt_id: str | None = None
        if self.ledger_service is not None:
            chamber_ids = [str(c.get("chamber_id", "")) for c in chambers_payload if c.get("chamber_id")]
            detail = {"note": note, "tx_seq": new_state.tx_seq}
            if ledger_detail:
                detail.update(ledger_detail)
            receipt = self.ledger_service.append_receipt(
                action=action,
                generation=new_state.active_generation,
                config_hash=new_hash,
                chamber_ids=chamber_ids,
                reason_code=reason_code,
                detail=detail,
            )
            receipt_id = receipt.receipt_id

        return GenerationCommitResult(
            generation=new_state.active_generation,
            config_hash=new_hash,
            tx_seq=new_state.tx_seq,
            status=new_state.status,
            invalidation=broadcast,
            receipt_id=receipt_id,
        )

    def rollback_to_generation(
        self,
        expected_generation: int,
        target_generation: int,
        reason_code: str = "AMP_PA_FAULT_ROLLBACK",
        note: str = "",
    ) -> GenerationRollbackResult:
        prior = self.wal_store.get_pointer()
        if prior.active_generation != expected_generation:
            raise StaleGenerationError(expected=expected_generation, actual=prior.active_generation)

        target_snap = self.wal_store.load_snapshot(target_generation)
        if target_snap is None:
            raise KeyError(f"ROLLBACK_TARGET_NOT_FOUND:{target_generation}")

        restored_hash = compute_config_hash(
            policy_params=self.policy_params,
            generation=target_generation,
            tombstone_digest=f"rollback_from_{expected_generation}",
        )
        new_state, payload = self.wal_store.rollback_if_expected(
            expected_generation=expected_generation,
            target_generation=target_generation,
            new_config_hash=restored_hash,
        )
        broadcast = self.broadcast_config_hash(old_hash=prior.config_hash, new_hash=restored_hash)
        receipt_id: str | None = None
        if self.ledger_service is not None:
            chamber_ids = [
                str(c.get("chamber_id", "")) for c in payload.get("chambers", []) if c.get("chamber_id")
            ]
            receipt = self.ledger_service.append_receipt(
                action="ROLLBACK",
                generation=target_generation,
                config_hash=restored_hash,
                chamber_ids=chamber_ids,
                reason_code=reason_code,
                detail={
                    "previous_generation": expected_generation,
                    "restored_generation": target_generation,
                    "note": note,
                    "tx_seq": new_state.tx_seq,
                },
            )
            receipt_id = receipt.receipt_id

        return GenerationRollbackResult(
            restored_generation=target_generation,
            previous_generation=expected_generation,
            config_hash=restored_hash,
            tx_seq=new_state.tx_seq,
            chambers=list(payload.get("chambers", [])),
            tombstones=list(payload.get("tombstones", [])),
            invalidation=broadcast,
            receipt_id=receipt_id,
            alias_map=dict(payload.get("alias_map", {}) or {}),
            lineage=dict(payload.get("lineage", {}) or {}),
        )

    def validate_stage_dag(self, dependency_edges: dict[str, Iterable[str]]) -> tuple[bool, list[str]]:
        """Detect cycles across index/search/ledger invalidation stages."""
        state: dict[str, int] = {}
        stack: list[str] = []

        def _dfs(node: str) -> list[str] | None:
            state[node] = 1
            stack.append(node)
            for dep in sorted(dependency_edges.get(node, ())):
                st = state.get(dep, 0)
                if st == 1:
                    idx = stack.index(dep)
                    return stack[idx:] + [dep]
                if st == 0:
                    cyc = _dfs(dep)
                    if cyc is not None:
                        return cyc
            stack.pop()
            state[node] = 2
            return None

        for node in sorted(dependency_edges):
            if state.get(node, 0) == 0:
                cycle = _dfs(node)
                if cycle is not None:
                    return False, cycle
        return True, []
