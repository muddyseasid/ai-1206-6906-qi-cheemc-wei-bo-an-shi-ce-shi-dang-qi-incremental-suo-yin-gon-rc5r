"""Builds, merges, queries, and invalidates 26MHz-40GHz band shield bitmaps and load postings."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

from anechoic_lab_index.emc_delta_stream.contracts import NormalizedChamberDelta

from .contracts import (
    BAND_DEFINITIONS,
    LOAD_TIERS_KG,
    BitmapSegment,
    ChamberBitmapRecord,
    SegmentMergeReport,
)

BAND_BIT_BY_CODE: dict[str, int] = {code: bit for bit, code, _, _ in BAND_DEFINITIONS}
BAND_BOUNDS_BY_CODE: dict[str, tuple[float, float]] = {
    code: (lo, hi) for _, code, lo, hi in BAND_DEFINITIONS
}


def encode_band_mask(band_codes: Iterable[str]) -> int:
    mask = 0
    for code in band_codes:
        bit = BAND_BIT_BY_CODE.get(code)
        if bit is not None:
            mask |= 1 << bit
    return mask


def mask_for_freq_range(min_freq_mhz: float, max_freq_mhz: float) -> int:
    if min_freq_mhz > max_freq_mhz:
        return 0
    mask = 0
    for bit, _, lo, hi in BAND_DEFINITIONS:
        if max_freq_mhz >= lo and min_freq_mhz <= hi:
            if not (max_freq_mhz == lo and min_freq_mhz < lo) and not (min_freq_mhz == hi and max_freq_mhz > hi):
                mask |= 1 << bit
    return mask


def decode_band_mask(mask: int) -> tuple[str, ...]:
    return tuple(code for bit, code, _, _ in BAND_DEFINITIONS if mask & (1 << bit))


def _load_terms_for_kg(max_load_kg: float) -> tuple[str, ...]:
    terms: list[str] = []
    if max_load_kg <= 500.0:
        terms.append("LOAD_LE_500")
    for label, threshold in LOAD_TIERS_KG[1:]:
        if max_load_kg >= threshold:
            terms.append(label)
    return tuple(terms)


class BandShieldBitmapService:
    """Manages incremental bitmap segments and config-hash invalidated query views."""

    def __init__(self, default_load_kg: float = 1000.0) -> None:
        self.default_load_kg = default_load_kg
        self._active_config_hash: str = "bootstrap"
        self._segment_cache: dict[str, BitmapSegment] = {}
        self._invalidation_count: int = 0
        self._last_invalidated_from: str | None = None

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    @property
    def cache_size(self) -> int:
        return len(self._segment_cache)

    def invalidate_for_config(self, new_config_hash: str) -> int:
        """Clear cached bitmap segments whenever upstream config_hash changes."""
        if new_config_hash == self._active_config_hash:
            return 0
        cleared = len(self._segment_cache)
        self._segment_cache.clear()
        self._last_invalidated_from = self._active_config_hash
        self._active_config_hash = new_config_hash
        self._invalidation_count += 1
        return cleared

    def _build_postings(
        self, chambers: dict[str, ChamberBitmapRecord]
    ) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]], tuple[str, ...]]:
        band_buckets: dict[str, list[str]] = {}
        load_buckets: dict[str, list[str]] = {}
        tombstoned: list[str] = []
        for chamber_id in sorted(chambers):
            rec = chambers[chamber_id]
            if rec.deleted:
                tombstoned.append(chamber_id)
                continue
            for band in rec.canonical_bands:
                band_buckets.setdefault(band, []).append(chamber_id)
            for term in _load_terms_for_kg(rec.max_load_kg):
                load_buckets.setdefault(term, []).append(chamber_id)
        return (
            {k: tuple(v) for k, v in sorted(band_buckets.items())},
            {k: tuple(v) for k, v in sorted(load_buckets.items())},
            tuple(sorted(tombstoned)),
        )

    def build_segment_from_deltas(
        self,
        deltas: Iterable[NormalizedChamberDelta],
        generation: int,
        config_hash: str,
        base_chambers: dict[str, ChamberBitmapRecord] | None = None,
        segment_id: str | None = None,
    ) -> BitmapSegment:
        if config_hash != self._active_config_hash:
            self.invalidate_for_config(config_hash)

        chambers: dict[str, ChamberBitmapRecord] = dict(base_chambers or {})
        for delta in deltas:
            prior = chambers.get(delta.chamber_id)
            if delta.op == "DELETE":
                if prior is not None:
                    chambers[delta.chamber_id] = ChamberBitmapRecord(
                        chamber_id=prior.chamber_id,
                        band_mask=0,
                        canonical_bands=(),
                        max_load_kg=prior.max_load_kg,
                        quiet_zone_m=prior.quiet_zone_m,
                        shield_db=prior.shield_db,
                        max_field_vm=prior.max_field_vm,
                        vswr=prior.vswr,
                        propensity=prior.propensity,
                        slots=(),
                        amp_units=prior.amp_units,
                        name=prior.name,
                        deleted=True,
                    )
                else:
                    chambers[delta.chamber_id] = ChamberBitmapRecord(
                        chamber_id=delta.chamber_id,
                        band_mask=0,
                        canonical_bands=(),
                        max_load_kg=0.0,
                        quiet_zone_m=0.0,
                        shield_db=0.0,
                        max_field_vm=0.0,
                        vswr=1.0,
                        propensity=0.5,
                        slots=(),
                        deleted=True,
                    )
                continue

            bands = (
                delta.canonical_bands
                if delta.canonical_bands
                else (prior.canonical_bands if prior else ())
            )
            band_mask = encode_band_mask(bands)
            slots = (
                tuple((s.start_min, s.end_min) for s in delta.slots)
                if delta.slots
                else (prior.slots if prior else ())
            )
            chambers[delta.chamber_id] = ChamberBitmapRecord(
                chamber_id=delta.chamber_id,
                band_mask=band_mask,
                canonical_bands=tuple(decode_band_mask(band_mask)),
                max_load_kg=delta.max_load_kg
                if delta.max_load_kg is not None
                else (prior.max_load_kg if prior else self.default_load_kg),
                quiet_zone_m=delta.quiet_zone_m
                if delta.quiet_zone_m is not None
                else (prior.quiet_zone_m if prior else 2.5),
                shield_db=delta.shield_db
                if delta.shield_db is not None
                else (prior.shield_db if prior else 100.0),
                max_field_vm=delta.max_field_vm
                if delta.max_field_vm is not None
                else (prior.max_field_vm if prior else 150.0),
                vswr=delta.vswr if delta.vswr is not None else (prior.vswr if prior else 1.25),
                propensity=delta.propensity
                if delta.propensity is not None
                else (prior.propensity if prior else 0.5),
                slots=slots,
                amp_units=delta.amp_units if delta.amp_units else (prior.amp_units if prior else ()),
                name=delta.name if delta.name is not None else (prior.name if prior else delta.chamber_id),
                deleted=False,
            )

        band_postings, load_postings, tombstoned = self._build_postings(chambers)
        seg_id = segment_id or self._derive_segment_id(generation, config_hash, chambers)
        segment = BitmapSegment(
            segment_id=seg_id,
            generation=generation,
            config_hash=config_hash,
            chambers=chambers,
            band_postings=band_postings,
            load_postings=load_postings,
            tombstoned_chambers=tombstoned,
        )
        self._segment_cache[f"{seg_id}:{config_hash}"] = segment
        return segment

    def _derive_segment_id(
        self, generation: int, config_hash: str, chambers: dict[str, ChamberBitmapRecord]
    ) -> str:
        payload = json.dumps(
            {
                "gen": generation,
                "cfg": config_hash,
                "ids": sorted(chambers),
            },
            sort_keys=True,
        ).encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()[:10]
        return f"SEG-G{generation}-{digest}"

    def build_segment_from_dicts(
        self,
        records: Iterable[dict[str, Any]],
        generation: int,
        config_hash: str,
    ) -> BitmapSegment:
        if config_hash != self._active_config_hash:
            self.invalidate_for_config(config_hash)
        chambers: dict[str, ChamberBitmapRecord] = {}
        for rec in records:
            cid = str(rec["chamber_id"]).upper()
            bands = tuple(rec.get("canonical_bands") or rec.get("bands") or ())
            band_mask = int(rec["band_mask"]) if "band_mask" in rec else encode_band_mask(bands)
            slots = tuple((int(s[0]), int(s[1])) for s in rec.get("slots", []))
            chambers[cid] = ChamberBitmapRecord(
                chamber_id=cid,
                band_mask=band_mask,
                canonical_bands=tuple(decode_band_mask(band_mask)),
                max_load_kg=float(rec.get("max_load_kg", self.default_load_kg)),
                quiet_zone_m=float(rec.get("quiet_zone_m", 2.5)),
                shield_db=float(rec.get("shield_db", 100.0)),
                max_field_vm=float(rec.get("max_field_vm", 150.0)),
                vswr=float(rec.get("vswr", 1.25)),
                propensity=float(rec.get("propensity", 0.5)),
                slots=slots,
                amp_units=tuple(rec.get("amp_units", ())),
                name=str(rec.get("name", cid)),
                deleted=bool(rec.get("deleted", False)),
            )
        band_postings, load_postings, tombstoned = self._build_postings(chambers)
        seg_id = self._derive_segment_id(generation, config_hash, chambers)
        segment = BitmapSegment(
            segment_id=seg_id,
            generation=generation,
            config_hash=config_hash,
            chambers=chambers,
            band_postings=band_postings,
            load_postings=load_postings,
            tombstoned_chambers=tombstoned,
        )
        self._segment_cache[f"{seg_id}:{config_hash}"] = segment
        return segment

    def merge_segments(
        self,
        segments: Iterable[BitmapSegment],
        target_generation: int,
        config_hash: str,
    ) -> SegmentMergeReport:
        if config_hash != self._active_config_hash:
            self.invalidate_for_config(config_hash)

        ordered = sorted(segments, key=lambda s: (s.generation, s.segment_id))
        merged_chambers: dict[str, ChamberBitmapRecord] = {}
        source_ids: list[str] = []
        for seg in ordered:
            source_ids.append(seg.segment_id)
            for cid, rec in seg.chambers.items():
                merged_chambers[cid] = rec

        band_postings, load_postings, tombstoned = self._build_postings(merged_chambers)
        seg_id = self._derive_segment_id(target_generation, config_hash, merged_chambers)
        merged = BitmapSegment(
            segment_id=seg_id,
            generation=target_generation,
            config_hash=config_hash,
            chambers=merged_chambers,
            band_postings=band_postings,
            load_postings=load_postings,
            tombstoned_chambers=tombstoned,
        )
        self._segment_cache[f"{seg_id}:{config_hash}"] = merged
        active_count = sum(1 for r in merged_chambers.values() if not r.deleted)
        deleted_count = sum(1 for r in merged_chambers.values() if r.deleted)
        return SegmentMergeReport(
            merged_segment=merged,
            source_segment_ids=tuple(source_ids),
            active_chamber_count=active_count,
            deleted_chamber_count=deleted_count,
            cache_invalidations=self._invalidation_count,
        )

    def get_cached_segment(self, segment_id: str, config_hash: str) -> BitmapSegment | None:
        if config_hash != self._active_config_hash:
            return None
        return self._segment_cache.get(f"{segment_id}:{config_hash}")

    def query_matching_chambers(
        self,
        segment: BitmapSegment,
        required_mask: int,
        min_load_kg: float = 0.0,
        min_field_vm: float = 0.0,
    ) -> list[tuple[str, float]]:
        matches: list[tuple[str, float]] = []
        req_bits = required_mask.bit_count() if required_mask > 0 else 1
        for cid in sorted(segment.chambers):
            rec = segment.chambers[cid]
            if rec.deleted:
                continue
            if required_mask > 0 and (rec.band_mask & required_mask) != required_mask:
                continue
            if rec.max_load_kg < min_load_kg or rec.max_field_vm < min_field_vm:
                continue
            extra_bits = (rec.band_mask & ~required_mask).bit_count()
            coverage_bonus = req_bits / max(req_bits + 0.25 * extra_bits, 1.0)
            shield_bonus = min(rec.shield_db / 120.0, 1.0)
            score = round(0.7 * coverage_bonus + 0.3 * shield_bonus, 6)
            matches.append((cid, score))
        matches.sort(key=lambda pair: (-pair[1], pair[0]))
        return matches
