"""Unit tests for chamber_slot_search module."""

from __future__ import annotations

import unittest

from anechoic_lab_index.amp_fault_revoker import AmpFaultRevokerService
from anechoic_lab_index.band_shield_bitmap import BandShieldBitmapService
from anechoic_lab_index.chamber_slot_search import (
    ChamberSearchQuery,
    ChamberSlotSearchService,
)


def _sample_segment(bitmap_svc: BandShieldBitmapService, config_hash: str = "cfg-search"):
    return bitmap_svc.build_segment_from_dicts(
        [
            {
                "chamber_id": "ALSE-10M-A1",
                "name": "10m A1",
                "bands": ["B01_HF_26_80M", "B07_C_3G_6G"],
                "max_load_kg": 4500.0,
                "quiet_zone_m": 4.2,
                "shield_db": 108.0,
                "max_field_vm": 200.0,
                "vswr": 1.25,
                "propensity": 0.90,
                "slots": [[600, 720], [720, 840]],
            },
            {
                "chamber_id": "ALSE-10M-EV2",
                "name": "10m EV2",
                "bands": ["B01_HF_26_80M", "B07_C_3G_6G"],
                "max_load_kg": 5200.0,
                "quiet_zone_m": 4.5,
                "shield_db": 112.0,
                "max_field_vm": 220.0,
                "vswr": 1.18,
                "propensity": 0.35,
                "slots": [[600, 720], [720, 840]],
            },
            {
                "chamber_id": "HV-BATT-B3",
                "name": "5m B3",
                "bands": ["B01_HF_26_80M", "B07_C_3G_6G"],
                "max_load_kg": 3200.0,
                "quiet_zone_m": 3.0,
                "shield_db": 104.0,
                "max_field_vm": 180.0,
                "vswr": 1.28,
                "propensity": 0.50,
                "slots": [[600, 720]],
            },
        ],
        generation=1,
        config_hash=config_hash,
    )


class TestChamberSlotSearch(unittest.TestCase):
    def test_rrf_scale_invariance(self) -> None:
        bitmap_svc = BandShieldBitmapService()
        seg = _sample_segment(bitmap_svc)
        search_svc = ChamberSlotSearchService(bitmap_service=bitmap_svc)
        query = ChamberSearchQuery(
            query_id="Q-RRF-SCALE",
            required_bands=("B01_HF_26_80M", "B07_C_3G_6G"),
            rrf_k=60,
            use_ips=False,
        )
        base_bitmap = [("ALSE-10M-A1", 0.92), ("ALSE-10M-EV2", 0.85), ("HV-BATT-B3", 0.60)]
        base_vector = [("ALSE-10M-EV2", 0.99), ("ALSE-10M-A1", 0.94), ("HV-BATT-B3", 0.80)]

        res_orig = search_svc.fuse_ranked_channels(base_bitmap, base_vector, seg, query)
        scaled_bitmap = [(cid, score * 100.0) for cid, score in base_bitmap]
        scaled_vector = [(cid, score * 0.01) for cid, score in base_vector]
        res_scaled = search_svc.fuse_ranked_channels(scaled_bitmap, scaled_vector, seg, query)

        self.assertEqual(
            [h.chamber_id for h in res_orig.hits],
            [h.chamber_id for h in res_scaled.hits],
        )
        self.assertEqual(
            [h.rrf_score for h in res_orig.hits],
            [h.rrf_score for h in res_scaled.hits],
        )

    def test_ips_debiasing_lifts_low_propensity_chamber(self) -> None:
        bitmap_svc = BandShieldBitmapService()
        seg = _sample_segment(bitmap_svc)
        search_svc = ChamberSlotSearchService(bitmap_service=bitmap_svc)

        q_no_ips = ChamberSearchQuery(query_id="Q-NO-IPS", use_ips=False, rrf_k=60)
        q_ips = ChamberSearchQuery(query_id="Q-IPS", use_ips=True, rrf_k=60)

        bitmap_scores = [("ALSE-10M-A1", 0.9), ("ALSE-10M-EV2", 0.89)]
        vector_scores = [("ALSE-10M-A1", 0.95), ("ALSE-10M-EV2", 0.94)]

        res_no_ips = search_svc.fuse_ranked_channels(bitmap_scores, vector_scores, seg, q_no_ips)
        res_ips = search_svc.fuse_ranked_channels(bitmap_scores, vector_scores, seg, q_ips)

        self.assertEqual(res_no_ips.hits[0].chamber_id, "ALSE-10M-A1")
        self.assertEqual(res_ips.hits[0].chamber_id, "ALSE-10M-EV2")

    def test_fault_revocation_filters_conflicting_window_only(self) -> None:
        bitmap_svc = BandShieldBitmapService()
        revoker = AmpFaultRevokerService()
        revoker.register_faults(
            [
                {
                    "tombstone_id": "TS-PA-A1",
                    "chamber_id": "ALSE-10M-A1",
                    "amp_unit": "PA-HF-01",
                    "start_min": 600,
                    "end_min": 720,
                    "reason_code": "AMP_PA_FAULT",
                }
            ]
        )
        search_svc = ChamberSlotSearchService(bitmap_service=bitmap_svc, revoker_service=revoker)
        seg = _sample_segment(bitmap_svc)

        blocked_query = ChamberSearchQuery(
            query_id="Q-BLOCKED",
            required_bands=("B01_HF_26_80M",),
            window_start=600,
            window_end=720,
        )
        res_blocked = search_svc.search(seg, blocked_query)
        self.assertNotIn("ALSE-10M-A1", [h.chamber_id for h in res_blocked.hits])
        self.assertEqual(res_blocked.filtered_out_chambers[0]["chamber_id"], "ALSE-10M-A1")

        adjacent_query = ChamberSearchQuery(
            query_id="Q-ADJ",
            required_bands=("B01_HF_26_80M",),
            window_start=720,
            window_end=840,
        )
        res_adj = search_svc.search(seg, adjacent_query)
        self.assertIn("ALSE-10M-A1", [h.chamber_id for h in res_adj.hits])

    def test_query_cache_hit_and_config_hash_invalidation(self) -> None:
        bitmap_svc = BandShieldBitmapService()
        search_svc = ChamberSlotSearchService(bitmap_service=bitmap_svc)
        seg = _sample_segment(bitmap_svc, config_hash="cfg-v1")
        query = ChamberSearchQuery(query_id="Q-CACHE", required_bands=("B01_HF_26_80M",))

        first = search_svc.search(seg, query)
        second = search_svc.search(seg, query)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        cleared = search_svc.invalidate_for_config("cfg-v2")
        self.assertEqual(cleared, 1)
        self.assertEqual(search_svc.cache_size, 0)

    def test_empty_results_status_when_requirements_unmet(self) -> None:
        bitmap_svc = BandShieldBitmapService()
        search_svc = ChamberSlotSearchService(bitmap_service=bitmap_svc)
        seg = _sample_segment(bitmap_svc)
        impossible = ChamberSearchQuery(
            query_id="Q-IMPOSSIBLE",
            required_bands=("B12_Q_33G_40G",),
            required_load_kg=10000.0,
            min_field_vm=500.0,
        )
        res = search_svc.search(seg, impossible)
        self.assertEqual(len(res.hits), 0)
        self.assertEqual(res.status, "EMPTY_RESULTS")

    def test_multi_channel_search_ranks_higher_load_and_field_chamber_well(self) -> None:
        bitmap_svc = BandShieldBitmapService()
        search_svc = ChamberSlotSearchService(bitmap_service=bitmap_svc)
        seg = _sample_segment(bitmap_svc)
        query = ChamberSearchQuery(
            query_id="Q-EV",
            required_bands=("B01_HF_26_80M", "B07_C_3G_6G"),
            required_load_kg=3000.0,
            target_vector=(4.5, 112.0, 220.0, 1.18, 5200.0),
        )
        res = search_svc.search(seg, query)
        self.assertEqual(res.hits[0].chamber_id, "ALSE-10M-EV2")


if __name__ == "__main__":
    unittest.main()
