"""Contracts for 26MHz-40GHz EMC band shield bitmaps and turntable load inverted segments."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

BAND_DEFINITIONS: tuple[tuple[int, str, float, float], ...] = (
    (0, "B01_HF_26_80M", 26.0, 80.0),
    (1, "B02_VHF_80_200M", 80.0, 200.0),
    (2, "B03_UHF_200_400M", 200.0, 400.0),
    (3, "B04_L_400_1000M", 400.0, 1000.0),
    (4, "B05_S_1G_2G", 1000.0, 2000.0),
    (5, "B06_S_2G_3G", 2000.0, 3000.0),
    (6, "B07_C_3G_6G", 3000.0, 6000.0),
    (7, "B08_X_6G_12G", 6000.0, 12000.0),
    (8, "B09_KU_12G_18G", 12000.0, 18000.0),
    (9, "B10_K_18G_26G5", 18000.0, 26500.0),
    (10, "B11_KA_26G5_33G", 26500.0, 33000.0),
    (11, "B12_Q_33G_40G", 33000.0, 40000.0),
)

LOAD_TIERS_KG: tuple[tuple[str, float], ...] = (
    ("LOAD_LE_500", 500.0),
    ("LOAD_GE_500", 500.0),
    ("LOAD_GE_1000", 1000.0),
    ("LOAD_GE_2000", 2000.0),
    ("LOAD_GE_3000", 3000.0),
    ("LOAD_GE_4000", 4000.0),
)


@dataclass(frozen=True)
class ChamberBitmapRecord:
    chamber_id: str
    band_mask: int
    canonical_bands: tuple[str, ...]
    max_load_kg: float
    quiet_zone_m: float
    shield_db: float
    max_field_vm: float
    vswr: float
    propensity: float
    slots: tuple[tuple[int, int], ...]
    amp_units: tuple[str, ...] = ()
    name: str = ""
    deleted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "chamber_id": self.chamber_id,
            "band_mask": self.band_mask,
            "canonical_bands": list(self.canonical_bands),
            "max_load_kg": self.max_load_kg,
            "quiet_zone_m": self.quiet_zone_m,
            "shield_db": self.shield_db,
            "max_field_vm": self.max_field_vm,
            "vswr": self.vswr,
            "propensity": self.propensity,
            "slots": [list(s) for s in self.slots],
            "amp_units": list(self.amp_units),
            "name": self.name,
            "deleted": self.deleted,
        }


@dataclass(frozen=True)
class InvertedPostingBucket:
    term: str
    chamber_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"term": self.term, "chamber_ids": list(self.chamber_ids)}


@dataclass(frozen=True)
class BitmapSegment:
    segment_id: str
    generation: int
    config_hash: str
    chambers: dict[str, ChamberBitmapRecord]
    band_postings: dict[str, tuple[str, ...]]
    load_postings: dict[str, tuple[str, ...]]
    tombstoned_chambers: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "generation": self.generation,
            "config_hash": self.config_hash,
            "chambers": {k: v.to_dict() for k, v in sorted(self.chambers.items())},
            "band_postings": {k: list(v) for k, v in sorted(self.band_postings.items())},
            "load_postings": {k: list(v) for k, v in sorted(self.load_postings.items())},
            "tombstoned_chambers": list(self.tombstoned_chambers),
        }


@dataclass(frozen=True)
class SegmentMergeReport:
    merged_segment: BitmapSegment
    source_segment_ids: tuple[str, ...]
    active_chamber_count: int
    deleted_chamber_count: int
    cache_invalidations: int = 0
    details: dict[str, Any] = field(default_factory=dict)
