"""End-to-end orchestration pipeline connecting all eight EMC chamber index subsystems."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .amp_fault_revoker.service import AmpFaultRevokerService
from .band_shield_bitmap.contracts import BitmapSegment, ChamberBitmapRecord
from .band_shield_bitmap.service import BandShieldBitmapService
from .chamber_gen_vault.service import ChamberGenVaultService, compute_config_hash
from .chamber_slot_search.contracts import ChamberSearchQuery
from .chamber_slot_search.service import ChamberSlotSearchService
from .emc_delta_stream.contracts import NormalizedChamberDelta, SlotWindowSpec
from .emc_delta_stream.service import BandAliasResolver, EmcDeltaStreamService
from .emc_publish_ledger.service import EmcPublishLedgerService
from .emc_search_eval.service import EmcSearchEvalService
from .test_fit_calibrator.service import TestFitCalibratorService
from .wal_store import SQLiteWalStore
from .withdrawal_correction import (
    WithdrawalCorrectionPlanner,
    alias_map_digest,
    compute_withdrawal_fingerprint,
)
from .withdrawal_correction.contracts import (
    DECISION_LOCAL_PATCH,
    CorrectionThresholds,
)


def default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def delta_from_dict(raw: dict[str, Any]) -> NormalizedChamberDelta:
    """Reconstruct a normalized delta from its persisted ``to_dict`` payload for replay."""
    return NormalizedChamberDelta(
        event_id=str(raw["event_id"]),
        chamber_id=str(raw["chamber_id"]).upper(),
        op=str(raw.get("op", "UPSERT")).upper(),
        canonical_bands=tuple(str(b) for b in raw.get("canonical_bands", ())),
        max_load_kg=raw.get("max_load_kg"),
        quiet_zone_m=raw.get("quiet_zone_m"),
        shield_db=raw.get("shield_db"),
        max_field_vm=raw.get("max_field_vm"),
        vswr=raw.get("vswr"),
        slots=tuple(SlotWindowSpec(int(s[0]), int(s[1])) for s in raw.get("slots", [])),
        payload_digest=str(raw.get("payload_digest", "")),
        amp_units=tuple(str(a) for a in raw.get("amp_units", ())),
        propensity=raw.get("propensity"),
        name=raw.get("name"),
    )


def chamber_state_signature(chambers_payload: list[dict[str, Any]]) -> tuple[tuple[Any, ...], ...]:
    """Order-independent signature of schedule/band state for replay-vs-checkpoint comparison."""
    rows = []
    for rec in chambers_payload:
        cid = str(rec.get("chamber_id", "")).upper()
        bands = tuple(sorted(str(b) for b in (rec.get("canonical_bands") or rec.get("bands") or ())))
        slots = tuple(sorted((int(s[0]), int(s[1])) for s in rec.get("slots", [])))
        rows.append((cid, bands, slots, bool(rec.get("deleted", False))))
    return tuple(sorted(rows))


class AnechoicLabOrchestrator:
    """Coordinates incremental indexing, PA fault revocation, RRF search, calibration, and rollback."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        config_dir: str | Path | None = None,
        export_dir: str | Path | None = None,
    ) -> None:
        root = default_project_root()
        self.config_dir = Path(config_dir or os.environ.get("ANECHOIC_CONFIG_DIR", root / "configs"))
        self.sample_dir = root / "sample_data"
        self.export_dir = Path(export_dir or os.environ.get("ANECHOIC_EXPORT_DIR", root / "data" / "exports"))
        resolved_db = db_path or os.environ.get("ANECHOIC_DB_PATH", root / "data" / "anechoic_index.sqlite")

        self.policy = self._load_json(self.config_dir / "emc_policy.json", default={})
        self.seed_cfg = self._load_json(self.config_dir / "chamber_seed.json", default={"chambers": []})

        self.wal_store = SQLiteWalStore(resolved_db)
        self.resolver = BandAliasResolver(base_aliases=self.policy.get("default_band_aliases"))
        self.delta_stream = EmcDeltaStreamService(resolver=self.resolver, dedup_store=self.wal_store)
        self.bitmap_service = BandShieldBitmapService()
        self.revoker_service = AmpFaultRevokerService()
        self.search_service = ChamberSlotSearchService(
            bitmap_service=self.bitmap_service,
            revoker_service=self.revoker_service,
            ips_min_propensity=float(self.policy.get("ips_min_propensity", 0.05)),
        )
        self.calibrator = TestFitCalibratorService(
            eps=float(self.policy.get("welford_eps", 1e-8)),
            ood_threshold=float(self.policy.get("ood_threshold", 3.5)),
            freq_min_mhz=float(self.policy.get("freq_min_mhz", 26.0)),
            freq_max_mhz=float(self.policy.get("freq_max_mhz", 40000.0)),
        )
        self.ledger_service = EmcPublishLedgerService(wal_store=self.wal_store)
        self.vault = ChamberGenVaultService(
            wal_store=self.wal_store,
            bitmap_service=self.bitmap_service,
            search_service=self.search_service,
            ledger_service=self.ledger_service,
            policy_params={
                "rrf_k": int(self.policy.get("rrf_k", 60)),
                "ood_threshold": float(self.policy.get("ood_threshold", 3.5)),
            },
        )
        correction_cfg = self.policy.get("correction", {}) if isinstance(self.policy.get("correction", {}), dict) else {}
        self.correction_thresholds = CorrectionThresholds(
            max_local_tombstones=int(
                correction_cfg.get("max_local_tombstones", self.policy.get("correction_max_local_tombstones", 2))
            ),
            max_local_chambers=int(
                correction_cfg.get("max_local_chambers", self.policy.get("correction_max_local_chambers", 1))
            ),
            max_local_slots=int(
                correction_cfg.get("max_local_slots", self.policy.get("correction_max_local_slots", 2))
            ),
            max_local_alias_classes=int(
                correction_cfg.get("max_local_alias_classes", self.policy.get("correction_max_local_alias_classes", 3))
            ),
        )
        self.correction_planner = WithdrawalCorrectionPlanner(
            wal_store=self.wal_store,
            ledger_service=self.ledger_service,
            thresholds=self.correction_thresholds,
        )
        self.evaluator = EmcSearchEvalService(default_k=5)
        self._active_segment: BitmapSegment | None = None
        self._bootstrap_if_empty()

    def _apply_effective_alias_map(self, alias_map: dict[str, str] | None) -> BandAliasResolver:
        """Rebuild the effective band-alias resolver from a generation's persisted alias map.

        Search recalls via the active (effective) generation's alias vocabulary; after a
        rollback the older generation's alias scope becomes effective again.
        """
        resolver = BandAliasResolver(base_aliases=self.policy.get("default_band_aliases"))
        pairs = [[str(tok), str(root)] for tok, root in (alias_map or {}).items()]
        if pairs:
            resolver.register_pairs(pairs)
        self.resolver = resolver
        self.delta_stream.resolver = resolver
        return resolver

    @staticmethod
    def _load_json(path: Path, default: Any) -> Any:
        if not path.is_file():
            return default
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def _bootstrap_if_empty(self) -> None:
        ptr = self.wal_store.get_pointer()
        if ptr.active_generation == 0:
            seed_chambers = self.seed_cfg.get("chambers", [])
            seed_hash = compute_config_hash(
                policy_params=self.vault.policy_params,
                generation=1,
                tombstone_digest=self.revoker_service.tombstone_digest(),
            )
            seg = self.bitmap_service.build_segment_from_dicts(
                records=seed_chambers,
                generation=1,
                config_hash=seed_hash,
            )
            chambers_payload = [rec.to_dict() for rec in seg.chambers.values()]
            self.vault.commit_generation(
                expected_generation=0,
                chambers_payload=chambers_payload,
                tombstones_payload=[],
                tombstone_digest=self.revoker_service.tombstone_digest(),
                note="bootstrap seed chambers",
                action="SEED_INIT",
                reason_code="SEED_INITIALIZED",
                alias_map=self.resolver.snapshot_map(),
                delta_events=[],
                lineage={"bootstrap": True},
            )
            self._active_segment = seg
            self._recalibrate_from_segment(seg)
        else:
            snap = self.wal_store.load_snapshot(ptr.active_generation)
            if snap is not None:
                self.revoker_service.load_snapshot(snap.get("tombstones", []))
                self._apply_effective_alias_map(snap.get("alias_map") or {})
                seg = self.bitmap_service.build_segment_from_dicts(
                    records=snap.get("chambers", []),
                    generation=ptr.active_generation,
                    config_hash=ptr.config_hash,
                )
                self._active_segment = seg
                self._recalibrate_from_segment(seg)

    def _recalibrate_from_segment(self, segment: BitmapSegment) -> None:
        vectors: list[tuple[float, float, float, float, float]] = []
        for rec in segment.chambers.values():
            if not rec.deleted:
                vectors.append(
                    (rec.quiet_zone_m, rec.shield_db, rec.max_field_vm, rec.vswr, rec.max_load_kg)
                )
        if vectors:
            self.calibrator.fit_baseline(vectors)

    @property
    def active_segment(self) -> BitmapSegment:
        if self._active_segment is None:
            ptr = self.wal_store.get_pointer()
            self._active_segment = self.bitmap_service.build_segment_from_dicts(
                records=[],
                generation=ptr.active_generation,
                config_hash=ptr.config_hash,
            )
        return self._active_segment

    def ingest_and_publish(
        self,
        events: list[dict[str, Any]],
        alias_pairs: list[list[str]] | None = None,
        note: str = "incremental delta publish",
    ) -> dict[str, Any]:
        ingest_res = self.delta_stream.ingest_batch(events, alias_pairs=alias_pairs or [])
        if not ingest_res.accepted_events:
            # Every event was a durable/in-memory replay duplicate or was quarantined: the
            # same increment must take effect only once, so do not mint an empty generation.
            return {
                "ingest": ingest_res.to_dict(),
                "segment_id": None,
                "commit": None,
                "idempotent_replay": ingest_res.deduplicated_count > 0,
                "skipped_publish": True,
                "active_generation": self.wal_store.get_pointer().active_generation,
            }

        ptr = self.wal_store.get_pointer()
        base_chambers: dict[str, ChamberBitmapRecord] = dict(self.active_segment.chambers)
        next_gen = self.wal_store.peek_next_generation()
        tomb_digest = self.revoker_service.tombstone_digest()
        next_hash = compute_config_hash(
            policy_params=self.vault.policy_params,
            generation=next_gen,
            tombstone_digest=tomb_digest,
        )
        seg = self.bitmap_service.build_segment_from_deltas(
            deltas=ingest_res.accepted_events,
            generation=next_gen,
            config_hash=next_hash,
            base_chambers=base_chambers,
        )
        chambers_payload = [rec.to_dict() for rec in seg.chambers.values()]
        delta_payload = [event.to_dict() for event in ingest_res.accepted_events]
        commit_res = self.vault.commit_generation(
            expected_generation=ptr.active_generation,
            chambers_payload=chambers_payload,
            tombstones_payload=self.revoker_service.export_tombstones_dicts(),
            tombstone_digest=tomb_digest,
            note=note,
            action="PUBLISH",
            reason_code="DELTA_PUBLISHED",
            alias_map=self.resolver.snapshot_map(),
            delta_events=delta_payload,
            lineage={
                "event_ids": [event.event_id for event in ingest_res.accepted_events],
                "batch_digest": ingest_res.batch_digest,
            },
        )
        self._active_segment = seg
        self._recalibrate_from_segment(seg)
        return {
            "ingest": ingest_res.to_dict(),
            "segment_id": seg.segment_id,
            "commit": commit_res.to_dict(),
            "idempotent_replay": False,
        }

    def apply_faults_and_publish(
        self,
        faults: list[dict[str, Any]],
        note: str = "PA fault tombstone revocation",
    ) -> dict[str, Any]:
        revoke_res = self.revoker_service.register_faults(faults)
        # The withdrawal fingerprint identifies exactly this撤排 batch on the发版单/ledger,
        # so a later erroneous-withdrawal correction can scope and reverse it precisely.
        withdrawal_fingerprint = compute_withdrawal_fingerprint(revoke_res.applied_tombstones)
        applied_ids = [tomb.tombstone_id for tomb in revoke_res.applied_tombstones]
        batch_payload = [tomb.to_dict() for tomb in revoke_res.applied_tombstones]

        ptr = self.wal_store.get_pointer()
        base_generation = ptr.active_generation
        next_gen = self.wal_store.peek_next_generation()
        tomb_digest = self.revoker_service.tombstone_digest()
        next_hash = compute_config_hash(
            policy_params=self.vault.policy_params,
            generation=next_gen,
            tombstone_digest=tomb_digest,
        )
        seg = self.bitmap_service.build_segment_from_dicts(
            records=[rec.to_dict() for rec in self.active_segment.chambers.values()],
            generation=next_gen,
            config_hash=next_hash,
        )
        chambers_payload = [rec.to_dict() for rec in seg.chambers.values()]
        commit_res = self.vault.commit_generation(
            expected_generation=ptr.active_generation,
            chambers_payload=chambers_payload,
            tombstones_payload=self.revoker_service.export_tombstones_dicts(),
            tombstone_digest=tomb_digest,
            note=note,
            action="REVOKE_PA_FAULT",
            reason_code="AMP_FAULT_REVOKED",
            alias_map=self.resolver.snapshot_map(),
            delta_events=[],
            lineage={
                "withdrawal_fingerprint": withdrawal_fingerprint,
                "base_generation": base_generation,
                "tombstone_ids": applied_ids,
            },
            ledger_detail={
                "withdrawal_fingerprint": withdrawal_fingerprint,
                "tombstone_ids": applied_ids,
                "withdrawal_tombstones": batch_payload,
                "base_generation": base_generation,
                "applied_count": len(applied_ids),
                "rejected_count": len(revoke_res.rejected_faults),
            },
        )
        self._active_segment = seg
        return {
            "revocation": revoke_res.to_dict(),
            "withdrawal_fingerprint": withdrawal_fingerprint,
            "fingerprint": withdrawal_fingerprint,
            "withdrawal_tombstone_ids": applied_ids,
            "base_generation": base_generation,
            "commit": commit_res.to_dict(),
        }

    def query_and_calibrate(self, query_dict: dict[str, Any]) -> dict[str, Any]:
        vec = tuple(float(x) for x in query_dict.get("target_vector", [3.0, 105.0, 160.0, 1.25, 2500.0]))
        if len(vec) != 5:
            vec = (3.0, 105.0, 160.0, 1.25, 2500.0)
        query = ChamberSearchQuery(
            query_id=str(query_dict.get("query_id", "Q-API")),
            required_bands=tuple(
                self.resolver.resolve(b) or str(b) for b in query_dict.get("required_bands", [])
            ),
            min_freq_mhz=float(query_dict.get("min_freq_mhz", 26.0)),
            max_freq_mhz=float(query_dict.get("max_freq_mhz", 40000.0)),
            required_load_kg=float(query_dict.get("required_load_kg", 0.0)),
            min_field_vm=float(query_dict.get("min_field_vm", 0.0)),
            target_vector=(vec[0], vec[1], vec[2], vec[3], vec[4]),
            window_start=int(query_dict["window_start"]) if query_dict.get("window_start") is not None else None,
            window_end=int(query_dict["window_end"]) if query_dict.get("window_end") is not None else None,
            top_k=int(query_dict.get("top_k", 5)),
            rrf_k=int(query_dict.get("rrf_k", self.vault.policy_params.get("rrf_k", 60))),
            use_ips=bool(query_dict.get("use_ips", True)),
        )
        search_res = self.search_service.search(self.active_segment, query)
        calibrated = self.calibrator.score_search_hits(
            hits=search_res.hits,
            min_freq_mhz=query.min_freq_mhz,
            max_freq_mhz=query.max_freq_mhz,
            required_field_vm=max(query.min_field_vm, 1.0),
        )
        return {
            "search": search_res.to_dict(),
            "calibrated_scores": [item.to_dict() for item in calibrated],
            "alias": {
                "alias_map_digest": alias_map_digest(self.resolver.snapshot_map()),
                "resolved_required_bands": list(query.required_bands),
                "effective_generation": self.active_segment.generation,
            },
        }

    def rollback_generation(
        self,
        target_generation: int,
        expected_generation: int | None = None,
        reason_code: str = "AMP_PA_FAULT_ROLLBACK",
        note: str = "",
    ) -> dict[str, Any]:
        ptr = self.wal_store.get_pointer()
        exp = ptr.active_generation if expected_generation is None else expected_generation
        res = self.vault.rollback_to_generation(
            expected_generation=exp,
            target_generation=target_generation,
            reason_code=reason_code,
            note=note,
        )
        self.revoker_service.load_snapshot(res.tombstones)
        # The rolled-back generation becomes the effective version: its persisted band alias
        # vocabulary is what subsequent recall must resolve queries against.
        self._apply_effective_alias_map(res.alias_map or {})
        self._active_segment = self.bitmap_service.build_segment_from_dicts(
            records=res.chambers,
            generation=res.restored_generation,
            config_hash=res.config_hash,
        )
        self._recalibrate_from_segment(self._active_segment)
        return res.to_dict()

    # ------------------------------------------------------------------ withdrawal correction

    def _alignment_probe(self, scope: Any, phase: str) -> dict[str, Any]:
        """Run a real recall probe for the first affected window and report recall/filter state."""
        for slot in scope.affected_slots:
            cid = str(slot["chamber_id"])
            ws = int(slot["slot_start_min"])
            we = int(slot["slot_end_min"])
            rec = self.active_segment.chambers.get(cid) if self._active_segment is not None else None
            bands = list(rec.canonical_bands) if rec is not None else list(scope.affected_band_codes)
            probe_query = {
                "query_id": f"Q-ALIGN-{phase}-{cid}",
                "required_bands": bands,
                "window_start": ws,
                "window_end": we,
                "top_k": 50,
                "min_field_vm": 0.0,
            }
            try:
                out = self.query_and_calibrate(probe_query)
            except Exception as exc:  # pragma: no cover - defensive reporting
                return {"phase": phase, "chamber_id": cid, "error": f"{type(exc).__name__}: {exc}"}
            search = out["search"]
            hit = next((h for h in search["hits"] if h["chamber_id"] == cid), None)
            filtered = next(
                (f for f in search["filtered_out_chambers"] if f["chamber_id"] == cid), None
            )
            check = self.revoker_service.check_window(cid, ws, we)
            return {
                "phase": phase,
                "chamber_id": cid,
                "window_start_min": ws,
                "window_end_min": we,
                "requested_bands": bands,
                "window_blocked": check.blocked,
                "blocking_tombstones": list(check.blocking_tombstones),
                "recalled": hit is not None,
                "rrf_score": hit["rrf_score"] if hit else None,
                "available_slots": list(hit["available_slots"]) if hit else [],
                "filtered_out": filtered,
                "search_generation": search["generation"],
                "search_config_hash": search["config_hash"],
                "alias_map_digest": out.get("alias", {}).get("alias_map_digest"),
            }
        return {"phase": phase, "recalled": False, "note": "no affected schedule slot to probe"}

    def _correction_result(
        self,
        *,
        plan: Any,
        removed_tombstone_ids: list[str],
        commit_res: Any,
        before_alignment: dict[str, Any] | None,
        after_alignment: dict[str, Any] | None,
        rollback_view: dict[str, Any] | None,
        replay_info: dict[str, Any] | None,
    ) -> dict[str, Any]:
        fp = plan.scope.withdrawal_fingerprint
        aligned = bool(after_alignment and after_alignment.get("recalled"))
        return {
            "mode": "withdrawal_correction",
            "withdrawal_fingerprint": fp,
            "decision": plan.decision,
            "strategy": plan.strategy,
            "forced": plan.forced,
            "reasons": list(plan.reasons),
            "plan": plan.to_dict(),
            "removed_tombstone_ids": removed_tombstone_ids,
            "commit": commit_res.to_dict(),
            "rollback": rollback_view,
            "replay": replay_info,
            "alignment": {
                "before": before_alignment,
                "after": after_alignment,
                "aligned": aligned,
            },
            "release_order": {
                "receipt_id": commit_res.receipt_id,
                "action": "CORRECT_WITHDRAWAL",
                "generation": commit_res.generation,
                "config_hash": commit_res.config_hash,
                "withdrawal_fingerprint": fp,
                "strategy": plan.strategy,
                "decision": plan.decision,
                "removed_tombstone_ids": list(removed_tombstone_ids),
                "alias_map_digest": alias_map_digest(self.resolver.snapshot_map()),
            },
            "vault_state": self.vault.current_view().to_dict(),
        }

    def _commit_correction_segment(
        self,
        chambers_payload: list[dict[str, Any]],
        corrected_tombstones: list[dict[str, Any]],
        *,
        expected_generation: int,
        note: str,
        reason_code: str,
        strategy: str,
        plan: Any,
        removed_ids: list[str],
        lineage_extra: dict[str, Any] | None = None,
    ) -> Any:
        tomb_digest = self.revoker_service.tombstone_digest()
        lineage = {
            "correction_strategy": strategy,
            "decision": plan.decision,
            "withdrawal_fingerprint": plan.scope.withdrawal_fingerprint,
            "withdrawal_generation": plan.scope.withdrawal_generation,
            "base_generation": plan.scope.base_generation,
            "removed_tombstone_ids": list(removed_ids),
            "decision_reasons": list(plan.reasons),
            "scope": plan.scope.to_dict(),
        }
        if lineage_extra:
            lineage.update(lineage_extra)
        commit_res = self.vault.commit_generation(
            expected_generation=expected_generation,
            chambers_payload=chambers_payload,
            tombstones_payload=corrected_tombstones,
            tombstone_digest=tomb_digest,
            note=note,
            action="CORRECT_WITHDRAWAL",
            reason_code=reason_code,
            alias_map=self.resolver.snapshot_map(),
            delta_events=[],
            lineage=lineage,
        ledger_detail={
            "withdrawal_fingerprint": plan.scope.withdrawal_fingerprint,
            "correction_strategy": strategy,
            "decision": plan.decision,
            "removed_tombstone_ids": list(removed_ids),
            "affected_chamber_ids": list(plan.scope.affected_chamber_ids),
            "affected_band_codes": list(plan.scope.affected_band_codes),
            "decision_reasons": list(plan.reasons),
            **(lineage_extra or {}),
        },
    )
        seg = self.bitmap_service.build_segment_from_dicts(
            records=chambers_payload,
            generation=commit_res.generation,
            config_hash=commit_res.config_hash,
        )
        self._active_segment = seg
        self._recalibrate_from_segment(seg)
        return commit_res

    def _apply_local_patch(
        self,
        plan: Any,
        note: str,
        before_alignment: dict[str, Any] | None,
        verify: bool,
        extra_alias_pairs: list[list[str]] | None,
    ) -> dict[str, Any]:
        scope = plan.scope
        batch_ids = list(scope.tombstone_ids)
        removed = self.revoker_service.remove_tombstone_ids(batch_ids)
        if not removed:
            # The fingerprint scope is already absent from the live tombstone set (e.g. a
            # prior correction): make the retry idempotent instead of dropping state.
            removed = batch_ids
        corrected_tombstones = self.revoker_service.export_tombstones_dicts()
        chambers_payload = [rec.to_dict() for rec in self.active_segment.chambers.values()]
        if extra_alias_pairs:
            self.resolver.register_pairs(extra_alias_pairs)
        expected = self.wal_store.get_pointer().active_generation
        commit_res = self._commit_correction_segment(
            chambers_payload,
            corrected_tombstones,
            expected_generation=expected,
            note=note,
            reason_code="ERRONEOUS_WITHDRAWAL_LOCAL_PATCH",
            strategy="LOCAL_PATCH",
            plan=plan,
            removed_ids=removed,
        )
        after_alignment = self._alignment_probe(scope, "after_local_patch") if verify else None
        return self._correction_result(
            plan=plan,
            removed_tombstone_ids=removed,
            commit_res=commit_res,
            before_alignment=before_alignment,
            after_alignment=after_alignment,
            rollback_view=None,
            replay_info={"mode": "current_version_surgical_patch", "replayed": False},
        )

    def _apply_full_replay(
        self,
        plan: Any,
        note: str,
        before_alignment: dict[str, Any] | None,
        verify: bool,
        extra_alias_pairs: list[list[str]] | None,
        expected_generation: int | None,
    ) -> dict[str, Any]:
        scope = plan.scope
        current_ptr = self.wal_store.get_pointer()
        current_gen = current_ptr.active_generation
        expected = current_gen if expected_generation is None else expected_generation
        pre_rollback_snapshot = self.wal_store.load_snapshot(current_gen) or {}

        base_gen = scope.base_generation
        if base_gen is None:
            base_gen = (scope.withdrawal_generation or current_gen) - 1
        base_snapshot = self.wal_store.load_snapshot(base_gen)
        if base_snapshot is None:
            raise KeyError(f"ROLLBACK_TARGET_NOT_FOUND:{base_gen}")

        # Step 1: literal full-version rollback to the trusted pre-withdrawal generation.
        # The pointer move + ROLLBACK receipt preserve every historical snapshot.
        rollback_view = self.rollback_generation(
            target_generation=base_gen,
            expected_generation=expected,
            reason_code="ERRONEOUS_WITHDRAWAL_FULL_REPLAY",
            note=f"{note} | full rollback to pre-withdrawal generation {base_gen}",
        )

        # Step 2: replay the legitimate lineage published after the base generation.
        generation_rows = self.wal_store.list_generations()
        chain_gens = [
            int(row["generation"])
            for row in generation_rows
            if int(base_gen) < int(row["generation"]) <= int(expected)
        ]
        replay_deltas: list[NormalizedChamberDelta] = []
        replayed_event_ids: list[str] = []
        merged_alias_map: dict[str, str] = dict(base_snapshot.get("alias_map") or {})
        for gen in chain_gens:
            snap = self.wal_store.load_snapshot(gen)
            if snap is None:
                continue
            merged_alias_map.update(snap.get("alias_map") or {})
            for raw_delta in snap.get("delta_events", []) or []:
                try:
                    delta = delta_from_dict(raw_delta)
                except (KeyError, TypeError, ValueError):
                    continue
                replay_deltas.append(delta)
                replayed_event_ids.append(delta.event_id)

        # Re-establish the merged effective alias vocabulary of the replayed lineage.
        self.resolver.register_pairs([[str(tok), str(root)] for tok, root in merged_alias_map.items()])
        if extra_alias_pairs:
            self.resolver.register_pairs(extra_alias_pairs)

        base_seg = self.bitmap_service.build_segment_from_dicts(
            records=base_snapshot.get("chambers", []),
            generation=base_gen,
            config_hash=str(base_snapshot.get("config_hash", "")),
        )
        if replay_deltas:
            replay_seg = self.bitmap_service.build_segment_from_deltas(
                deltas=replay_deltas,
                generation=expected,
                config_hash=f"replay-lineage-{expected}",
                base_chambers=dict(base_seg.chambers),
            )
            replayed_payload = [rec.to_dict() for rec in replay_seg.chambers.values()]
        else:
            replayed_payload = [rec.to_dict() for rec in base_seg.chambers.values()]

        checkpoint_payload = list(pre_rollback_snapshot.get("chambers", []) or [])
        if chamber_state_signature(replayed_payload) == chamber_state_signature(checkpoint_payload):
            corrected_chambers = replayed_payload
            replay_source = "delta_replay"
        else:
            # Older snapshots without persisted deltas (or direct vault commits): the latest
            # full checkpoint is the authoritative cumulative schedule state and still contains
            # every later normal schedule the naive rollback would have removed.
            corrected_chambers = checkpoint_payload
            replay_source = "current_checkpoint"

        # Tombstones: keep the cumulative later legitimate revocations, drop only the
        # fingerprinted erroneous withdrawal batch.
        batch_id_set = {str(tid) for tid in scope.tombstone_ids}
        corrected_tombstones = [
            dict(t)
            for t in pre_rollback_snapshot.get("tombstones", []) or []
            if str(t.get("tombstone_id")) not in batch_id_set
        ]
        self.revoker_service.load_snapshot(corrected_tombstones)

        commit_res = self._commit_correction_segment(
            corrected_chambers,
            corrected_tombstones,
            expected_generation=base_gen,
            note=note,
            reason_code="ERRONEOUS_WITHDRAWAL_FULL_REPLAY",
            strategy="FULL_REPLAY_ROLLBACK",
            plan=plan,
            removed_ids=list(scope.tombstone_ids),
            lineage_extra={
                "rolled_back_to_generation": base_gen,
                "rollback_receipt_id": rollback_view.get("receipt_id"),
                "replayed_generations": chain_gens,
                "replayed_event_ids": replayed_event_ids,
                "replay_source": replay_source,
                "pre_rollback_generation": current_gen,
            },
        )
        after_alignment = self._alignment_probe(scope, "after_full_replay") if verify else None
        replay_info = {
            "mode": "rollback_then_lineage_replay_publish",
            "rolled_back_to_generation": base_gen,
            "replayed_generations": chain_gens,
            "replayed_event_ids": replayed_event_ids,
            "replay_source": replay_source,
            "replayed_delta_count": len(replay_deltas),
        }
        return self._correction_result(
            plan=plan,
            removed_tombstone_ids=list(scope.tombstone_ids),
            commit_res=commit_res,
            before_alignment=before_alignment,
            after_alignment=after_alignment,
            rollback_view=rollback_view,
            replay_info=replay_info,
        )

    def correct_erroneous_withdrawal(
        self,
        withdrawal_fingerprint: str | None = None,
        tombstone_ids: list[str] | tuple[str, ...] | None = None,
        strategy: str | None = "auto",
        alias_pairs: list[list[str]] | None = None,
        note: str = "erroneous withdrawal correction",
        verify: bool = True,
        expected_generation: int | None = None,
    ) -> dict[str, Any]:
        """Align search after an erroneous撤排 by choosing local patch or rollback+replay.

        The choice is made by :class:`WithdrawalCorrectionPlanner` from the fingerprinted
        withdrawal's affected slots/chambers and band-alias scope. Every correction is a new
        monotonic generation; historical generations and schedules are never deleted or
        overwritten, and the correction release order carries the withdrawal fingerprint.
        """
        if alias_pairs:
            self.resolver.register_pairs(alias_pairs)

        current_gen = self.wal_store.get_pointer().active_generation
        plan = self.correction_planner.plan(
            withdrawal_fingerprint=withdrawal_fingerprint,
            tombstone_ids=tombstone_ids,
            strategy=strategy or "auto",
            current_generation=current_gen,
            effective_alias_map=self.resolver.snapshot_map(),
            current_tombstones=self.revoker_service.export_tombstones_dicts(),
            current_chambers=[rec.to_dict() for rec in self.active_segment.chambers.values()],
        )
        if not plan.scope.resolved:
            raise ValueError(
                "CORRECTION_SCOPE_UNRESOLVED: cannot locate withdrawal "
                f"fingerprint={withdrawal_fingerprint!r} tombstone_ids={list(tombstone_ids or [])}"
            )

        before_alignment = self._alignment_probe(plan.scope, "before_correction") if verify else None

        if plan.decision == DECISION_LOCAL_PATCH:
            return self._apply_local_patch(
                plan, note, before_alignment, verify, alias_pairs
            )
        return self._apply_full_replay(
            plan, note, before_alignment, verify, alias_pairs, expected_generation
        )

    def plan_withdrawal_correction(
        self,
        withdrawal_fingerprint: str | None = None,
        tombstone_ids: list[str] | tuple[str, ...] | None = None,
        strategy: str | None = "auto",
        alias_pairs: list[list[str]] | None = None,
    ) -> dict[str, Any]:
        """Return the scope analysis and LOCAL_PATCH/FULL_REPLAY_ROLLBACK decision without applying."""
        if alias_pairs:
            self.resolver.register_pairs(alias_pairs)
        current_gen = self.wal_store.get_pointer().active_generation
        plan = self.correction_planner.plan(
            withdrawal_fingerprint=withdrawal_fingerprint,
            tombstone_ids=tombstone_ids,
            strategy=strategy or "auto",
            current_generation=current_gen,
            effective_alias_map=self.resolver.snapshot_map(),
            current_tombstones=self.revoker_service.export_tombstones_dicts(),
            current_chambers=[rec.to_dict() for rec in self.active_segment.chambers.values()],
        )
        return plan.to_dict()

    def correct_withdrawal(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Short alias for :meth:`correct_erroneous_withdrawal`."""
        return self.correct_erroneous_withdrawal(*args, **kwargs)

    def apply_withdrawal_correction(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Alias for :meth:`correct_erroneous_withdrawal` (apply the planned correction)."""
        return self.correct_erroneous_withdrawal(*args, **kwargs)

    def rollback_with_replay(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Alias for :meth:`correct_erroneous_withdrawal` with the full-replay strategy."""
        kwargs.setdefault("strategy", "full_replay_rollback")
        return self.correct_erroneous_withdrawal(*args, **kwargs)

    def evaluate_sample_queries(self, queries_payload: list[dict[str, Any]], k: int = 5) -> dict[str, Any]:
        responses = []
        ground_truth: dict[str, dict[str, float]] = {}
        for q in queries_payload:
            qid = str(q.get("query_id", "Q-EVAL"))
            ground_truth[qid] = {
                str(cid): float(grade) for cid, grade in (q.get("relevant_chambers") or {}).items()
            }
            vec = tuple(float(x) for x in q.get("target_vector", [3.0, 105.0, 160.0, 1.25, 2500.0]))
            resolved_bands = tuple(
                self.resolver.resolve(str(b)) or str(b)
                for b in q.get("required_bands", [])
                if b is not None and str(b).strip()
            )
            query = ChamberSearchQuery(
                query_id=qid,
                required_bands=resolved_bands,
                min_freq_mhz=float(q.get("min_freq_mhz", 26.0)),
                max_freq_mhz=float(q.get("max_freq_mhz", 40000.0)),
                required_load_kg=float(q.get("required_load_kg", 0.0)),
                min_field_vm=float(q.get("min_field_vm", 0.0)),
                target_vector=(vec[0], vec[1], vec[2], vec[3], vec[4]),
                window_start=int(q["window_start"]) if q.get("window_start") is not None else None,
                window_end=int(q["window_end"]) if q.get("window_end") is not None else None,
                top_k=k,
            )
            responses.append(self.search_service.search(self.active_segment, query))
        summary = self.evaluator.evaluate_search_responses(responses, ground_truth=ground_truth, k=k)
        return summary.to_dict()

    def run_demo(self) -> dict[str, Any]:
        delta_doc = self._load_json(self.sample_dir / "emc_delta_events.json", default={"events": []})
        eval_doc = self._load_json(self.sample_dir / "eval_queries.json", default={"queries": []})
        publish_out = self.ingest_and_publish(
            events=delta_doc.get("events", []),
            alias_pairs=delta_doc.get("alias_pairs", []),
            note="demo incremental delta publish",
        )
        primary_query = (eval_doc.get("queries") or [{}])[0]
        search_out = self.query_and_calibrate(primary_query)
        eval_out = self.evaluate_sample_queries(eval_doc.get("queries", []), k=5)
        export_out = self.ledger_service.export_snapshot_json(self.export_dir / "demo_ledger.json").to_dict()
        return {
            "mode": "demo",
            "vault_state": self.vault.current_view().to_dict(),
            "publish": publish_out,
            "query_result": search_out,
            "offline_eval": eval_out,
            "ledger_export": export_out,
        }

    def run_degraded_demo(self) -> dict[str, Any]:
        delta_doc = self._load_json(self.sample_dir / "emc_delta_events.json", default={"events": []})
        fault_doc = self._load_json(self.sample_dir / "amp_fault_events.json", default={"faults": []})
        eval_doc = self._load_json(self.sample_dir / "eval_queries.json", default={"queries": []})

        publish_out = self.ingest_and_publish(
            events=delta_doc.get("events", []),
            alias_pairs=delta_doc.get("alias_pairs", []),
            note="dirty stream publish",
        )
        gen_before_fault = self.vault.current_view().active_generation
        revoke_out = self.apply_faults_and_publish(
            faults=fault_doc.get("faults", []),
            note="PA fault emergency revocation",
        )
        queries = eval_doc.get("queries", [])
        blocked_window_query = dict(queries[0]) if queries else {}
        blocked_window_query["window_start"] = 600
        blocked_window_query["window_end"] = 720
        after_fault_search = self.query_and_calibrate(blocked_window_query)
        ood_query = dict(queries[2]) if len(queries) > 2 else {"query_id": "Q-OOD", "min_freq_mhz": 77000.0, "max_freq_mhz": 81000.0}
        ood_result = self.query_and_calibrate(ood_query)

        rollback_out = self.rollback_generation(
            target_generation=gen_before_fault,
            reason_code="PA_FAULT_RECOVERED_ROLLBACK",
            note="rollback to pre-fault consistent snapshot",
        )
        export_out = self.ledger_service.export_snapshot_json(self.export_dir / "degraded_ledger.json").to_dict()
        return {
            "mode": "degraded",
            "quarantined_deltas": publish_out["ingest"]["quarantined_records"],
            "fault_revocation": revoke_out["revocation"],
            "withdrawal_fingerprint": revoke_out.get("withdrawal_fingerprint"),
            "fingerprint": revoke_out.get("fingerprint"),
            "withdrawal_tombstone_ids": revoke_out.get("withdrawal_tombstone_ids", []),
            "search_during_fault": after_fault_search,
            "ood_gating": ood_result,
            "rollback": rollback_out,
            "vault_state": self.vault.current_view().to_dict(),
            "ledger_export": export_out,
        }
