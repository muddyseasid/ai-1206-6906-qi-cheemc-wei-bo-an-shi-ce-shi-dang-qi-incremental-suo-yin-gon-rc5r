"""Manages PA fault tombstones and filters test windows using strict [start, end) half-open bounds."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

from .contracts import (
    VALID_FAULT_REASONS,
    AmpFaultRecord,
    RevocationBatchResult,
    RevokedSlotRejection,
    WindowCheckResult,
)


def windows_overlap(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    """Return True iff half-open intervals [start_a, end_a) and [start_b, end_b) intersect."""
    if start_a >= end_a or start_b >= end_b:
        return False
    return start_a < end_b and start_b < end_a


class AmpFaultRevokerService:
    """Tracks PA fault / calibration expiry tombstones and filters chamber schedule slots."""

    def __init__(self, initial_faults: Iterable[AmpFaultRecord] = ()) -> None:
        self._tombstones: dict[str, AmpFaultRecord] = {}
        for fault in initial_faults:
            self._tombstones[fault.tombstone_id] = fault

    def clear_all(self) -> None:
        self._tombstones.clear()

    def load_snapshot(self, records: Iterable[dict[str, Any]]) -> None:
        self._tombstones.clear()
        for raw in records:
            rec = AmpFaultRecord(
                tombstone_id=str(raw["tombstone_id"]),
                chamber_id=str(raw["chamber_id"]).upper(),
                amp_unit=str(raw.get("amp_unit", "PA-DEFAULT")).upper(),
                start_min=int(raw["start_min"]),
                end_min=int(raw["end_min"]),
                reason_code=str(raw.get("reason_code", "AMP_PA_FAULT")).upper(),
                severity=str(raw.get("severity", "HIGH")).upper(),
                active=bool(raw.get("active", True)),
                note=str(raw.get("note", "")),
            )
            if rec.start_min < rec.end_min:
                self._tombstones[rec.tombstone_id] = rec

    def register_faults(self, raw_faults: Iterable[dict[str, Any]]) -> RevocationBatchResult:
        applied: list[AmpFaultRecord] = []
        rejected: list[dict[str, Any]] = []
        for idx, raw in enumerate(raw_faults):
            tombstone_id = str(raw.get("tombstone_id") or f"TS-{idx}")
            chamber_id = str(raw.get("chamber_id") or "").strip().upper()
            if not chamber_id:
                rejected.append(
                    {"tombstone_id": tombstone_id, "reason_code": "MISSING_CHAMBER_ID", "raw": raw}
                )
                continue
            try:
                start_min = int(raw["start_min"])
                end_min = int(raw["end_min"])
            except (KeyError, TypeError, ValueError):
                rejected.append(
                    {"tombstone_id": tombstone_id, "reason_code": "INVALID_WINDOW", "raw": raw}
                )
                continue
            if start_min >= end_min:
                rejected.append(
                    {
                        "tombstone_id": tombstone_id,
                        "chamber_id": chamber_id,
                        "reason_code": "INVALID_WINDOW",
                        "detail": f"half-open interval requires start_min < end_min, got [{start_min}, {end_min})",
                    }
                )
                continue
            reason = str(raw.get("reason_code") or "AMP_PA_FAULT").strip().upper()
            if reason not in VALID_FAULT_REASONS:
                reason = "AMP_PA_FAULT"
            rec = AmpFaultRecord(
                tombstone_id=tombstone_id,
                chamber_id=chamber_id,
                amp_unit=str(raw.get("amp_unit") or "PA-MAIN").strip().upper(),
                start_min=start_min,
                end_min=end_min,
                reason_code=reason,
                severity=str(raw.get("severity") or "HIGH").strip().upper(),
                active=bool(raw.get("active", True)),
                note=str(raw.get("note") or ""),
            )
            self._tombstones[rec.tombstone_id] = rec
            applied.append(rec)

        return RevocationBatchResult(
            applied_tombstones=tuple(applied),
            rejected_faults=tuple(rejected),
            active_count=sum(1 for t in self._tombstones.values() if t.active),
        )

    def clear_tombstone(self, tombstone_id: str) -> bool:
        rec = self._tombstones.get(tombstone_id)
        if rec is None:
            return False
        self._tombstones[tombstone_id] = AmpFaultRecord(
            tombstone_id=rec.tombstone_id,
            chamber_id=rec.chamber_id,
            amp_unit=rec.amp_unit,
            start_min=rec.start_min,
            end_min=rec.end_min,
            reason_code=rec.reason_code,
            severity=rec.severity,
            active=False,
            note=rec.note,
        )
        return True

    def remove_tombstone_ids(self, tombstone_ids: Iterable[str]) -> list[str]:
        """Physically remove tombstone records by id and return the ids that were present.

        Used by the local-patch correction path: only the fingerprinted erroneous withdrawal
        scope is dropped; every other (including later legitimate) tombstone stays intact.
        Historical withdrawal state remains available in generation snapshots and the ledger.
        """
        wanted = {str(tid) for tid in tombstone_ids}
        removed = [tid for tid in list(self._tombstones) if tid in wanted]
        for tid in removed:
            del self._tombstones[tid]
        return sorted(removed)

    def active_tombstones(self, chamber_id: str | None = None) -> list[AmpFaultRecord]:
        items = [t for t in self._tombstones.values() if t.active]
        if chamber_id is not None:
            target = chamber_id.strip().upper()
            items = [t for t in items if t.chamber_id == target]
        items.sort(key=lambda t: (t.chamber_id, t.start_min, t.end_min, t.tombstone_id))
        return items

    def export_tombstones_dicts(self) -> list[dict[str, Any]]:
        return [
            t.to_dict()
            for t in sorted(
                self._tombstones.values(),
                key=lambda item: (item.chamber_id, item.start_min, item.tombstone_id),
            )
        ]

    def tombstone_digest(self) -> str:
        payload = json.dumps(
            [t.to_dict() for t in self.active_tombstones()],
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def check_window(self, chamber_id: str, start_min: int, end_min: int) -> WindowCheckResult:
        cid = chamber_id.strip().upper()
        if start_min >= end_min:
            return WindowCheckResult(
                chamber_id=cid,
                start_min=start_min,
                end_min=end_min,
                blocked=True,
                reason_code="INVALID_WINDOW",
                blocking_tombstones=(),
            )
        blockers = [
            t
            for t in self.active_tombstones(cid)
            if windows_overlap(start_min, end_min, t.start_min, t.end_min)
        ]
        if blockers:
            return WindowCheckResult(
                chamber_id=cid,
                start_min=start_min,
                end_min=end_min,
                blocked=True,
                reason_code=blockers[0].reason_code,
                blocking_tombstones=tuple(b.tombstone_id for b in blockers),
            )
        return WindowCheckResult(
            chamber_id=cid,
            start_min=start_min,
            end_min=end_min,
            blocked=False,
            reason_code="CLEAR",
            blocking_tombstones=(),
        )

    def filter_chamber_slots(
        self,
        chamber_id: str,
        slots: Iterable[tuple[int, int]],
    ) -> tuple[list[tuple[int, int]], list[RevokedSlotRejection]]:
        cid = chamber_id.strip().upper()
        available: list[tuple[int, int]] = []
        rejections: list[RevokedSlotRejection] = []
        active = self.active_tombstones(cid)
        for start_min, end_min in slots:
            if start_min >= end_min:
                rejections.append(
                    RevokedSlotRejection(
                        chamber_id=cid,
                        slot_start=start_min,
                        slot_end=end_min,
                        tombstone_id="WINDOW_CHECK",
                        amp_unit="NONE",
                        reason_code="INVALID_WINDOW",
                    )
                )
                continue
            hit = next(
                (t for t in active if windows_overlap(start_min, end_min, t.start_min, t.end_min)),
                None,
            )
            if hit is not None:
                rejections.append(
                    RevokedSlotRejection(
                        chamber_id=cid,
                        slot_start=start_min,
                        slot_end=end_min,
                        tombstone_id=hit.tombstone_id,
                        amp_unit=hit.amp_unit,
                        reason_code=hit.reason_code,
                    )
                )
            else:
                available.append((start_min, end_min))
        return available, rejections
