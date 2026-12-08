"""Implements two-channel recall (bitmap rules + chamber condition vectors), RRF fusion, and fault filtering."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

from anechoic_lab_index.amp_fault_revoker.service import AmpFaultRevokerService
from anechoic_lab_index.band_shield_bitmap.contracts import BitmapSegment, ChamberBitmapRecord
from anechoic_lab_index.band_shield_bitmap.service import (
    BandShieldBitmapService,
    encode_band_mask,
    mask_for_freq_range,
)

from .contracts import (
    ChamberSearchHit,
    ChamberSearchQuery,
    SearchResponse,
    VectorRecallCandidate,
)

# Fixed engineering normalization scales for chamber operating condition vector:
# (quiet_zone_m, shield_db, max_field_vm, vswr_inv, max_load_kg)
_CONDITION_SCALES: tuple[float, float, float, float, float] = (5.0, 120.0, 250.0, 1.0, 5000.0)


def _chamber_vector(rec: ChamberBitmapRecord) -> tuple[float, float, float, float, float]:
    inv_vswr = 1.0 / max(rec.vswr, 1.0)
    return (rec.quiet_zone_m, rec.shield_db, rec.max_field_vm, inv_vswr, rec.max_load_kg)


def _normalize_vector(vec: tuple[float, float, float, float, float]) -> tuple[float, ...]:
    scaled = [v / s for v, s in zip(vec, _CONDITION_SCALES)]
    norm = math.sqrt(sum(x * x for x in scaled))
    if norm <= 1e-12:
        return tuple(0.0 for _ in scaled)
    return tuple(x / norm for x in scaled)


def cosine_similarity(
    vec_a: tuple[float, float, float, float, float],
    vec_b: tuple[float, float, float, float, float],
) -> float:
    na = _normalize_vector(vec_a)
    nb = _normalize_vector(vec_b)
    return round(sum(x * y for x, y in zip(na, nb)), 8)


class ChamberSlotSearchService:
    """Multi-channel chamber slot retrieval with RRF fusion, IPS debiasing, and config-hash caching."""

    def __init__(
        self,
        bitmap_service: BandShieldBitmapService | None = None,
        revoker_service: AmpFaultRevokerService | None = None,
        ips_min_propensity: float = 0.05,
        ips_max_multiplier: float = 4.0,
    ) -> None:
        self.bitmap_service = bitmap_service or BandShieldBitmapService()
        self.revoker_service = revoker_service or AmpFaultRevokerService()
        self.ips_min_propensity = ips_min_propensity
        self.ips_max_multiplier = ips_max_multiplier
        self._active_config_hash: str = "bootstrap"
        self._query_cache: dict[str, SearchResponse] = {}
        self._invalidation_count: int = 0

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    @property
    def cache_size(self) -> int:
        return len(self._query_cache)

    def invalidate_for_config(self, new_config_hash: str) -> int:
        if new_config_hash == self._active_config_hash:
            return 0
        cleared = len(self._query_cache)
        self._query_cache.clear()
        self._active_config_hash = new_config_hash
        self._invalidation_count += 1
        return cleared

    def _query_cache_key(self, query: ChamberSearchQuery, segment: BitmapSegment) -> str:
        payload = json.dumps(
            {
                "query": query.to_dict(),
                "seg": segment.segment_id,
                "cfg": segment.config_hash,
                "tomb": self.revoker_service.tombstone_digest(),
            },
            sort_keys=True,
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def _vector_recall(
        self,
        segment: BitmapSegment,
        query: ChamberSearchQuery,
        required_mask: int = 0,
    ) -> list[VectorRecallCandidate]:
        query_vec = (
            query.target_vector[0],
            query.target_vector[1],
            query.target_vector[2],
            1.0 / max(query.target_vector[3], 1.0),
            query.target_vector[4],
        )
        candidates: list[VectorRecallCandidate] = []
        for cid in sorted(segment.chambers):
            rec = segment.chambers[cid]
            if rec.deleted:
                continue
            if required_mask > 0 and (rec.band_mask & required_mask) != required_mask:
                continue
            if rec.max_load_kg < query.required_load_kg or rec.max_field_vm < query.min_field_vm:
                continue
            cvec = _chamber_vector(rec)
            sim = cosine_similarity(query_vec, cvec)
            candidates.append(
                VectorRecallCandidate(
                    chamber_id=cid,
                    cosine_similarity=sim,
                    feature_vector=cvec,
                )
            )
        candidates.sort(key=lambda item: (-item.cosine_similarity, item.chamber_id))
        return candidates

    def _ips_factor(self, propensity: float, use_ips: bool) -> float:
        if not use_ips:
            return 1.0
        bounded = max(propensity, self.ips_min_propensity)
        raw = 1.0 / bounded
        # Dampened square-root IPS multiplier avoids excessive amplification while boosting tail chambers
        return round(min(math.sqrt(raw), self.ips_max_multiplier), 6)

    def fuse_ranked_channels(
        self,
        bitmap_ranked: list[tuple[str, float]],
        vector_ranked: list[tuple[str, float]],
        segment: BitmapSegment,
        query: ChamberSearchQuery,
    ) -> SearchResponse:
        """Fuse pre-scored bitmap and vector channels via scale-invariant RRF and filter faulted slots."""
        bitmap_ordered = sorted(bitmap_ranked, key=lambda item: (-item[1], item[0]))
        vector_ordered = sorted(vector_ranked, key=lambda item: (-item[1], item[0]))

        bitmap_ranks: dict[str, tuple[int, float]] = {
            cid: (rank, float(score))
            for rank, (cid, score) in enumerate(bitmap_ordered, start=1)
        }
        vector_ranks: dict[str, tuple[int, float]] = {
            cid: (rank, float(score))
            for rank, (cid, score) in enumerate(vector_ordered, start=1)
        }

        all_ids = sorted(set(bitmap_ranks) | set(vector_ranks))
        rrf_k = max(int(query.rrf_k), 1)
        hits: list[ChamberSearchHit] = []
        filtered_out: list[dict[str, Any]] = []

        for cid in all_ids:
            rec = segment.chambers.get(cid)
            if rec is None or rec.deleted:
                continue

            if query.window_start is not None and query.window_end is not None:
                win_check = self.revoker_service.check_window(cid, query.window_start, query.window_end)
                if win_check.blocked:
                    filtered_out.append(
                        {
                            "chamber_id": cid,
                            "reason_code": win_check.reason_code,
                            "blocking_tombstones": list(win_check.blocking_tombstones),
                        }
                    )
                    continue
                slot_candidates = [
                    s for s in rec.slots if s[0] <= query.window_start and s[1] >= query.window_end
                ]
                if not slot_candidates:
                    slot_candidates = list(rec.slots)
                available_slots, slot_rejects = self.revoker_service.filter_chamber_slots(
                    cid, slot_candidates
                )
            else:
                available_slots, slot_rejects = self.revoker_service.filter_chamber_slots(cid, rec.slots)

            if rec.slots and not available_slots:
                filtered_out.append(
                    {
                        "chamber_id": cid,
                        "reason_code": slot_rejects[0].reason_code if slot_rejects else "NO_AVAILABLE_SLOTS",
                        "blocking_tombstones": [r.tombstone_id for r in slot_rejects],
                    }
                )
                continue

            b_entry = bitmap_ranks.get(cid)
            v_entry = vector_ranks.get(cid)
            ips = self._ips_factor(rec.propensity, query.use_ips)
            rrf_val = 0.0
            if b_entry is not None:
                rrf_val += (query.bitmap_weight * ips) / (rrf_k + b_entry[0])
            if v_entry is not None:
                rrf_val += (query.vector_weight * ips) / (rrf_k + v_entry[0])

            hits.append(
                ChamberSearchHit(
                    chamber_id=cid,
                    name=rec.name,
                    rrf_score=round(rrf_val, 8),
                    bitmap_rank=b_entry[0] if b_entry else None,
                    vector_rank=v_entry[0] if v_entry else None,
                    bitmap_raw_score=b_entry[1] if b_entry else 0.0,
                    vector_raw_score=v_entry[1] if v_entry else 0.0,
                    ips_weight=ips,
                    available_slots=tuple(available_slots),
                    feature_vector=(
                        rec.quiet_zone_m,
                        rec.shield_db,
                        rec.max_field_vm,
                        rec.vswr,
                        rec.max_load_kg,
                    ),
                    canonical_bands=rec.canonical_bands,
                )
            )

        hits.sort(key=lambda h: (-h.rrf_score, h.chamber_id))
        top_hits = tuple(hits[: max(query.top_k, 0)])
        return SearchResponse(
            query_id=query.query_id,
            generation=segment.generation,
            config_hash=segment.config_hash,
            rrf_k=rrf_k,
            hits=top_hits,
            filtered_out_chambers=tuple(filtered_out),
            cache_hit=False,
            status="OK" if top_hits else "EMPTY_RESULTS",
        )

    def search(
        self,
        segment: BitmapSegment,
        query: ChamberSearchQuery,
    ) -> SearchResponse:
        if segment.config_hash != self._active_config_hash:
            self.invalidate_for_config(segment.config_hash)

        cache_key = self._query_cache_key(query, segment)
        cached = self._query_cache.get(cache_key)
        if cached is not None:
            return SearchResponse(
                query_id=cached.query_id,
                generation=cached.generation,
                config_hash=cached.config_hash,
                rrf_k=cached.rrf_k,
                hits=cached.hits,
                filtered_out_chambers=cached.filtered_out_chambers,
                cache_hit=True,
                status=cached.status,
            )

        req_mask = encode_band_mask(query.required_bands)
        if req_mask == 0:
            req_mask = mask_for_freq_range(query.min_freq_mhz, query.max_freq_mhz)

        bitmap_ranked = self.bitmap_service.query_matching_chambers(
            segment=segment,
            required_mask=req_mask,
            min_load_kg=query.required_load_kg,
            min_field_vm=query.min_field_vm,
        )
        vector_candidates = self._vector_recall(
            segment=segment,
            query=query,
            required_mask=req_mask,
        )
        vector_ranked = [(c.chamber_id, c.cosine_similarity) for c in vector_candidates]

        response = self.fuse_ranked_channels(
            bitmap_ranked=bitmap_ranked,
            vector_ranked=vector_ranked,
            segment=segment,
            query=query,
        )
        self._query_cache[cache_key] = response
        return response
