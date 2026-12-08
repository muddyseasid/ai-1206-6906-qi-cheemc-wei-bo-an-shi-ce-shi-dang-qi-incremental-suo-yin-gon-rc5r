"""Plans erroneous-withdrawal correction: local patch vs full rollback + lineage replay.

The decision is driven by the concrete blast radius of the fingerprinted withdrawal batch:
how many tombstones / chambers / schedule slots it touches and how many standard band alias
equivalence classes are involved, plus whether the alias map of the withdrawal generation and
the effective generation agree on those classes.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

from anechoic_lab_index.amp_fault_revoker.service import windows_overlap

from .contracts import (
    DECISION_FULL_REPLAY_ROLLBACK,
    DECISION_LOCAL_PATCH,
    REASON_ALIAS_CLASSES_WIDE,
    REASON_ALIAS_DRIFT,
    REASON_CHAMBERS_WIDE,
    REASON_EXPLICIT_OVERRIDE,
    REASON_FINGERPRINT_UNRESOLVED,
    REASON_SLOTS_WIDE,
    REASON_TOMBSTONES_WIDE,
    REASON_WITHIN_LOCAL_LIMITS,
    STRATEGY_FULL_REPLAY_ROLLBACK,
    STRATEGY_LOCAL_PATCH,
    CorrectionPlan,
    CorrectionThresholds,
    WithdrawalScope,
    normalize_strategy,
)

#: Core identity fields of a withdrawal batch. Notes/severity/active flags are operational
#: metadata and must not change the fingerprint of the same撤排 batch.
_FINGERPRINT_FIELDS: tuple[str, ...] = (
    "tombstone_id",
    "chamber_id",
    "amp_unit",
    "start_min",
    "end_min",
    "reason_code",
)


def _canonical_tombstone_entry(record: Any) -> dict[str, Any]:
    if isinstance(record, dict):
        get = record.get
    else:  # AmpFaultRecord
        get = lambda key, default=None: getattr(record, key, default)  # noqa: E731
    return {
        "tombstone_id": str(get("tombstone_id", "") or ""),
        "chamber_id": str(get("chamber_id", "") or "").strip().upper(),
        "amp_unit": str(get("amp_unit", "") or "").strip().upper(),
        "start_min": int(get("start_min", 0) or 0),
        "end_min": int(get("end_min", 0) or 0),
        "reason_code": str(get("reason_code", "") or "").strip().upper(),
    }


def compute_withdrawal_fingerprint(tombstones: Iterable[Any]) -> str:
    """Deterministic ``WD-FP-<sha256:16>`` fingerprint of a withdrawal (撤排) batch."""
    entries = sorted(
        (_canonical_tombstone_entry(t) for t in tombstones),
        key=lambda e: (e["tombstone_id"], e["chamber_id"], e["start_min"], e["end_min"]),
    )
    canonical = json.dumps(entries, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return f"WD-FP-{hashlib.sha256(canonical).hexdigest()[:16]}"


def withdrawal_fingerprint_digest(tombstones: Iterable[Any]) -> str:
    """Raw sha256 hex of the canonical withdrawal batch (without the ``WD-FP-`` prefix)."""
    entries = sorted(
        (_canonical_tombstone_entry(t) for t in tombstones),
        key=lambda e: (e["tombstone_id"], e["chamber_id"], e["start_min"], e["end_min"]),
    )
    canonical = json.dumps(entries, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def alias_map_digest(alias_map: dict[str, str] | None) -> str:
    """Stable ``ALIAS-<sha256:16>`` fingerprint of an effective band-alias map."""
    payload = json.dumps(
        dict(sorted((str(k), str(v)) for k, v in (alias_map or {}).items())),
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return f"ALIAS-{hashlib.sha256(payload).hexdigest()[:16]}"


def _chamber_band_codes(chamber_rec: dict[str, Any] | None) -> tuple[str, ...]:
    if not chamber_rec:
        return ()
    bands = chamber_rec.get("canonical_bands") or chamber_rec.get("bands") or ()
    return tuple(sorted({str(b) for b in bands if b}))


class WithdrawalCorrectionPlanner:
    """Resolve a withdrawal fingerprint to its scope and choose the correction strategy."""

    def __init__(
        self,
        wal_store: Any = None,
        ledger_service: Any = None,
        thresholds: CorrectionThresholds | dict[str, int] | None = None,
    ) -> None:
        self.wal_store = wal_store
        self.ledger_service = ledger_service
        if thresholds is None:
            self.thresholds = CorrectionThresholds()
        elif isinstance(thresholds, CorrectionThresholds):
            self.thresholds = thresholds
        else:
            self.thresholds = CorrectionThresholds(**dict(thresholds))

    # ------------------------------------------------------------------ resolution

    #: Ledger actions that represent an original撤排 batch (never a correction receipt).
    WITHDRAWAL_ACTIONS: frozenset[str] = frozenset({"REVOKE_PA_FAULT"})

    def _find_withdrawal_receipt(
        self, fingerprint: str, tombstone_ids: tuple[str, ...]
    ) -> tuple[Any | None, list[Any]]:
        if self.ledger_service is None:
            return None, []
        receipts = self.ledger_service.list_receipts(limit=10000)
        fp_candidates: list[Any] = []
        id_candidates: list[Any] = []
        for receipt in receipts:
            detail = dict(getattr(receipt, "detail", {}) or {})
            action = str(getattr(receipt, "action", "") or "").upper()
            fp = str(detail.get("withdrawal_fingerprint", "") or "")
            ids = tuple(str(i) for i in detail.get("tombstone_ids", []) or [])
            is_withdrawal_receipt = action in self.WITHDRAWAL_ACTIONS
            if fingerprint and fp == fingerprint:
                fp_candidates.append(receipt)
            if is_withdrawal_receipt and tombstone_ids and set(ids) & set(tombstone_ids):
                id_candidates.append(receipt)
        # Prefer the original withdrawal release order; correction receipts also echo the
        # fingerprint but do not carry the original batch payload/base generation.
        withdrawal_fp = [r for r in fp_candidates if str(getattr(r, "action", "")).upper() in self.WITHDRAWAL_ACTIONS]
        pool = withdrawal_fp or fp_candidates or id_candidates
        if not pool:
            return None, receipts
        pool.sort(key=lambda r: int(getattr(r, "seq_no", 0)))
        return pool[-1], receipts

    def _load_snapshot(self, generation: int | None) -> dict[str, Any] | None:
        if generation is None or self.wal_store is None:
            return None
        try:
            return self.wal_store.load_snapshot(int(generation))
        except Exception:
            return None

    # ---------------------------------------------------------------------- plan

    def plan(
        self,
        *,
        withdrawal_fingerprint: str | None = None,
        tombstone_ids: Iterable[str] | None = None,
        strategy: str | None = "auto",
        current_generation: int | None = None,
        effective_alias_map: dict[str, str] | None = None,
        current_tombstones: Iterable[dict[str, Any]] | None = None,
        current_chambers: Iterable[dict[str, Any]] | None = None,
    ) -> CorrectionPlan:
        fp = str(withdrawal_fingerprint or "").strip()
        requested_ids = tuple(sorted({str(i) for i in (tombstone_ids or ()) if i}))
        wanted = normalize_strategy(strategy)
        forced = wanted in (STRATEGY_LOCAL_PATCH, STRATEGY_FULL_REPLAY_ROLLBACK)

        receipt, _receipts = self._find_withdrawal_receipt(fp, requested_ids)
        receipt_detail: dict[str, Any] = {}
        withdrawal_generation: int | None = None
        base_generation: int | None = None
        batch: list[dict[str, Any]] = []
        batch_ids: tuple[str, ...] = requested_ids
        resolution_note = ""

        if receipt is not None:
            receipt_detail = dict(getattr(receipt, "detail", {}) or {})
            withdrawal_generation = int(getattr(receipt, "generation", 0) or 0) or None
            base_generation = receipt_detail.get("base_generation")
            base_generation = int(base_generation) if base_generation is not None else None
            stored_ids = tuple(str(i) for i in receipt_detail.get("tombstone_ids", []) or [])
            if stored_ids:
                batch_ids = tuple(sorted(set(stored_ids) | set(requested_ids)))
            stored_batch = receipt_detail.get("withdrawal_tombstones") or []
            if isinstance(stored_batch, list) and stored_batch:
                batch = [dict(t) for t in stored_batch if isinstance(t, dict)]
            resolution_note = (
                f"matched ledger receipt seq={getattr(receipt, 'seq_no', '?')} "
                f"action={getattr(receipt, 'action', '?')} generation={withdrawal_generation}"
            )

        wd_snapshot = self._load_snapshot(withdrawal_generation)
        if not batch and wd_snapshot is not None:
            snap_tombs = list(wd_snapshot.get("tombstones", []) or [])
            if batch_ids:
                batch = [dict(t) for t in snap_tombs if str(t.get("tombstone_id")) in set(batch_ids)]
            elif fp:
                # Last resort: fingerprint every plausible subset is impossible; match the
                # snapshot batch whose recomputed fingerprint equals the requested one.
                for size in range(len(snap_tombs), 0, -1):
                    for start in range(0, len(snap_tombs) - size + 1):
                        subset = snap_tombs[start : start + size]
                        if compute_withdrawal_fingerprint(subset) == fp:
                            batch = [dict(t) for t in subset]
                            batch_ids = tuple(sorted(str(t["tombstone_id"]) for t in batch))
                            break
                    if batch:
                        break

        if not batch and current_tombstones is not None:
            live = [dict(t) for t in current_tombstones]
            if batch_ids:
                batch = [t for t in live if str(t.get("tombstone_id")) in set(batch_ids)]
            elif fp:
                batch = [t for t in live if compute_withdrawal_fingerprint([t]) == fp]

        resolved = bool(batch)
        if resolved and fp:
            recomputed = compute_withdrawal_fingerprint(batch)
            if recomputed != fp:
                resolution_note += f" | fingerprint recompute mismatch {recomputed} != {fp}"
        if not resolved:
            resolution_note = resolution_note or (
                "no ledger receipt, snapshot batch, or live tombstone scope matched the fingerprint"
            )

        # ------------------------------------------------------------- scope build
        wd_chambers: dict[str, dict[str, Any]] = {}
        if wd_snapshot is not None:
            for rec in wd_snapshot.get("chambers", []) or []:
                if isinstance(rec, dict) and rec.get("chamber_id"):
                    wd_chambers[str(rec["chamber_id"]).strip().upper()] = rec
        current_chamber_map: dict[str, dict[str, Any]] = {}
        for rec in current_chambers or []:
            if isinstance(rec, dict) and rec.get("chamber_id"):
                current_chamber_map[str(rec["chamber_id"]).strip().upper()] = rec

        affected_chamber_ids = tuple(
            sorted({_canonical_tombstone_entry(t)["chamber_id"] for t in batch})
        )

        affected_slots: list[dict[str, Any]] = []
        band_union: set[str] = set()
        for tomb in batch:
            t_entry = _canonical_tombstone_entry(tomb)
            cid = t_entry["chamber_id"]
            chamber_rec = wd_chambers.get(cid) or current_chamber_map.get(cid)
            band_union.update(_chamber_band_codes(chamber_rec))
            slots = list((chamber_rec or {}).get("slots", []) or [])
            overlapping = False
            for slot in slots:
                try:
                    s0, s1 = int(slot[0]), int(slot[1])
                except (TypeError, ValueError, IndexError):
                    continue
                if windows_overlap(s0, s1, t_entry["start_min"], t_entry["end_min"]):
                    overlapping = True
                    affected_slots.append(
                        {
                            "chamber_id": cid,
                            "slot_start_min": s0,
                            "slot_end_min": s1,
                            "tombstone_id": t_entry["tombstone_id"],
                            "tombstone_start_min": t_entry["start_min"],
                            "tombstone_end_min": t_entry["end_min"],
                            "kind": "schedule_slot",
                        }
                    )
            if not overlapping:
                affected_slots.append(
                    {
                        "chamber_id": cid,
                        "slot_start_min": t_entry["start_min"],
                        "slot_end_min": t_entry["end_min"],
                        "tombstone_id": t_entry["tombstone_id"],
                        "tombstone_start_min": t_entry["start_min"],
                        "tombstone_end_min": t_entry["end_min"],
                        "kind": "tombstone_window",
                    }
                )

        affected_band_codes = tuple(sorted(band_union))
        map_wd = dict((wd_snapshot or {}).get("alias_map", {}) or {})
        map_eff = dict(effective_alias_map or {})

        alias_class_tokens: dict[str, tuple[str, ...]] = {}
        for code in affected_band_codes:
            tokens = sorted({tok for tok, root in map_eff.items() if str(root) == code})
            alias_class_tokens[code] = tuple(tokens)

        # Drift = a token belonging to an affected class was re-rooted between the withdrawal
        # version's alias map and the effective map (the classic alias/index misalignment).
        drift_classes: set[str] = set()
        for code in affected_band_codes:
            wd_roots = {tok: root for tok, root in map_wd.items() if str(root) == code}
            eff_roots = {tok: root for tok, root in map_eff.items() if str(root) == code}
            for tok, root in wd_roots.items():
                if tok in map_eff and str(map_eff[tok]) != str(root):
                    drift_classes.add(code)
            if code not in map_eff.values() and code not in map_eff:
                drift_classes.add(code)
        alias_drift_classes = tuple(sorted(drift_classes))

        later_generations: tuple[int, ...] = ()
        if self.wal_store is not None and withdrawal_generation is not None:
            all_gens = [int(item["generation"]) for item in self.wal_store.list_generations()]
            upper = int(current_generation) if current_generation is not None else max(all_gens, default=withdrawal_generation)
            later_generations = tuple(sorted(g for g in all_gens if withdrawal_generation < g <= upper))

        scope = WithdrawalScope(
            withdrawal_fingerprint=fp,
            resolved=resolved,
            withdrawal_receipt_seq=int(receipt.seq_no) if receipt is not None else None,
            withdrawal_generation=withdrawal_generation,
            base_generation=base_generation,
            tombstone_ids=tuple(sorted(batch_ids or {str(t.get("tombstone_id")) for t in batch})),
            tombstones=tuple(batch),
            affected_chamber_ids=affected_chamber_ids,
            affected_slots=tuple(affected_slots),
            affected_band_codes=affected_band_codes,
            alias_class_tokens=alias_class_tokens,
            alias_map_digest_withdrawal=alias_map_digest(map_wd),
            alias_map_digest_effective=alias_map_digest(map_eff),
            alias_drift_classes=alias_drift_classes,
            later_generations=later_generations,
            resolution_note=resolution_note,
        )

        # ------------------------------------------------------------- decision
        reasons: list[str] = []
        violations: list[str] = []
        th = self.thresholds
        if not resolved:
            violations.append(REASON_FINGERPRINT_UNRESOLVED)
        if len(scope.tombstone_ids) > th.max_local_tombstones:
            violations.append(REASON_TOMBSTONES_WIDE)
        if len(scope.affected_chamber_ids) > th.max_local_chambers:
            violations.append(REASON_CHAMBERS_WIDE)
        if len(scope.affected_slots) > th.max_local_slots:
            violations.append(REASON_SLOTS_WIDE)
        if len(scope.affected_band_codes) > th.max_local_alias_classes:
            violations.append(REASON_ALIAS_CLASSES_WIDE)
        if alias_drift_classes:
            violations.append(REASON_ALIAS_DRIFT)

        if wanted == STRATEGY_LOCAL_PATCH:
            decision = DECISION_LOCAL_PATCH
            reasons.extend(violations)
            reasons.append(REASON_EXPLICIT_OVERRIDE)
        elif wanted == STRATEGY_FULL_REPLAY_ROLLBACK:
            decision = DECISION_FULL_REPLAY_ROLLBACK
            reasons.extend(violations)
            reasons.append(REASON_EXPLICIT_OVERRIDE)
        else:
            if violations:
                decision = DECISION_FULL_REPLAY_ROLLBACK
                reasons.extend(violations)
            else:
                decision = DECISION_LOCAL_PATCH
                reasons.append(REASON_WITHIN_LOCAL_LIMITS)

        strategy = (
            STRATEGY_LOCAL_PATCH
            if decision == DECISION_LOCAL_PATCH
            else STRATEGY_FULL_REPLAY_ROLLBACK
        )
        return CorrectionPlan(
            decision=decision,
            strategy=strategy,
            forced=wanted in (STRATEGY_LOCAL_PATCH, STRATEGY_FULL_REPLAY_ROLLBACK),
            scope=scope,
            reasons=tuple(reasons),
            thresholds=th,
        )
