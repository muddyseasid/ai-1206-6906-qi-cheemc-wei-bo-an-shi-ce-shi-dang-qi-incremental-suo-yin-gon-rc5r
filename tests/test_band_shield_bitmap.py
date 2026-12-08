"""Unit tests for band_shield_bitmap module."""

from __future__ import annotations

import unittest

from anechoic_lab_index.band_shield_bitmap import BandShieldBitmapService
from anechoic_lab_index.band_shield_bitmap.service import (
    decode_band_mask,
    encode_band_mask,
    mask_for_freq_range,
)
from anechoic_lab_index.emc_delta_stream import EmcDeltaStreamService


class TestBandShieldBitmap(unittest.TestCase):
    def test_encode_and_decode_26mhz_to_40ghz_bitmask(self) -> None:
        bands = ("B01_HF_26_80M", "B07_C_3G_6G", "B12_Q_33G_40G")
        mask = encode_band_mask(bands)
        self.assertEqual(mask, (1 << 0) | (1 << 6) | (1 << 11))
        self.assertEqual(decode_band_mask(mask), bands)

    def test_frequency_range_to_bitmask_boundaries(self) -> None:
        mask = mask_for_freq_range(26.0, 400.0)
        decoded = decode_band_mask(mask)
        self.assertEqual(decoded, ("B01_HF_26_80M", "B02_VHF_80_200M", "B03_UHF_200_400M"))
        mmw_mask = mask_for_freq_range(26500.0, 40000.0)
        self.assertEqual(decode_band_mask(mmw_mask), ("B11_KA_26G5_33G", "B12_Q_33G_40G"))

    def test_build_segment_from_deltas_and_load_postings(self) -> None:
        delta_svc = EmcDeltaStreamService()
        ingest = delta_svc.ingest_batch(
            [
                {
                    "event_id": "E1",
                    "chamber_id": "ALSE-10M-EV2",
                    "bands": ["B01_HF_26_80M", "B07_C_3G_6G"],
                    "max_load_kg": 4500.0,
                    "shield_db": 112.0,
                    "max_field_vm": 220.0,
                    "slots": [[480, 600]],
                },
                {
                    "event_id": "E2",
                    "chamber_id": "CATR-MMW-R1",
                    "bands": ["B12_Q_33G_40G"],
                    "max_load_kg": 450.0,
                    "shield_db": 116.0,
                    "max_field_vm": 120.0,
                    "slots": [[600, 720]],
                },
            ]
        )
        bitmap_svc = BandShieldBitmapService()
        seg = bitmap_svc.build_segment_from_deltas(ingest.accepted_events, generation=2, config_hash="cfg-2")
        self.assertIn("ALSE-10M-EV2", seg.band_postings["B07_C_3G_6G"])
        self.assertIn("ALSE-10M-EV2", seg.load_postings["LOAD_GE_4000"])
        self.assertIn("CATR-MMW-R1", seg.load_postings["LOAD_LE_500"])

    def test_segment_merge_propagates_delete_tombstone(self) -> None:
        delta_svc = EmcDeltaStreamService()
        b1 = delta_svc.ingest_batch(
            [
                {
                    "event_id": "E-BASE-1",
                    "chamber_id": "SAC-3M-COMP1",
                    "bands": ["B01_HF_26_80M"],
                    "max_load_kg": 1200.0,
                },
                {
                    "event_id": "E-BASE-2",
                    "chamber_id": "HV-BATT-B3",
                    "bands": ["B01_HF_26_80M"],
                    "max_load_kg": 3200.0,
                },
            ]
        )
        b2 = delta_svc.ingest_batch(
            [
                {
                    "event_id": "E-DEL-1",
                    "chamber_id": "SAC-3M-COMP1",
                    "op": "DELETE",
                }
            ]
        )
        bitmap_svc = BandShieldBitmapService()
        seg1 = bitmap_svc.build_segment_from_deltas(b1.accepted_events, generation=1, config_hash="cfg-m")
        seg2 = bitmap_svc.build_segment_from_deltas(b2.accepted_events, generation=2, config_hash="cfg-m")
        report = bitmap_svc.merge_segments([seg1, seg2], target_generation=2, config_hash="cfg-m")
        self.assertEqual(report.active_chamber_count, 1)
        self.assertEqual(report.deleted_chamber_count, 1)
        self.assertIn("SAC-3M-COMP1", report.merged_segment.tombstoned_chambers)

    def test_query_matching_chambers_filters_band_and_load(self) -> None:
        bitmap_svc = BandShieldBitmapService()
        seg = bitmap_svc.build_segment_from_dicts(
            [
                {
                    "chamber_id": "C-LOW",
                    "bands": ["B01_HF_26_80M", "B07_C_3G_6G"],
                    "max_load_kg": 1000.0,
                    "shield_db": 95.0,
                    "max_field_vm": 140.0,
                },
                {
                    "chamber_id": "C-HEAVY",
                    "bands": ["B01_HF_26_80M", "B07_C_3G_6G"],
                    "max_load_kg": 4500.0,
                    "shield_db": 112.0,
                    "max_field_vm": 220.0,
                },
            ],
            generation=1,
            config_hash="cfg-q",
        )
        req_mask = encode_band_mask(["B01_HF_26_80M", "B07_C_3G_6G"])
        hits = bitmap_svc.query_matching_chambers(seg, required_mask=req_mask, min_load_kg=2500.0, min_field_vm=150.0)
        self.assertEqual([h[0] for h in hits], ["C-HEAVY"])

    def test_config_hash_invalidation_clears_cached_segments(self) -> None:
        bitmap_svc = BandShieldBitmapService()
        seg = bitmap_svc.build_segment_from_dicts(
            [{"chamber_id": "C-1", "bands": ["B01_HF_26_80M"]}],
            generation=1,
            config_hash="hash-v1",
        )
        self.assertIsNotNone(bitmap_svc.get_cached_segment(seg.segment_id, "hash-v1"))
        before_count = bitmap_svc.invalidation_count
        cleared = bitmap_svc.invalidate_for_config("hash-v2")
        self.assertEqual(cleared, 1)
        self.assertIsNone(bitmap_svc.get_cached_segment(seg.segment_id, "hash-v1"))
        self.assertEqual(bitmap_svc.invalidation_count, before_count + 1)


if __name__ == "__main__":
    unittest.main()
