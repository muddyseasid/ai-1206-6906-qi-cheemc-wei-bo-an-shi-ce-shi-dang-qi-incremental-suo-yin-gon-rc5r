"""Unit tests for emc_delta_stream module."""

from __future__ import annotations

import random
import unittest

from anechoic_lab_index.emc_delta_stream import (
    BandAliasResolver,
    EmcDeltaStreamService,
)


class TestEmcDeltaStream(unittest.TestCase):
    def test_alias_canonicalization_order_invariant(self) -> None:
        pairs = [
            ("ALIAS-HF-A", "CISPR25-HF"),
            ("26-80MHZ", "ALIAS-HF-B"),
            ("ALIAS-HF-B", "ALIAS-HF-A"),
            ("V2X-SUB", "3-6GHZ"),
            ("3-6GHZ", "B07_C_3G_6G"),
        ]
        events = [
            {
                "event_id": "E-1",
                "chamber_id": "ALSE-10M-A1",
                "bands": ["ALIAS-HF-B", "V2X-SUB"],
                "max_load_kg": 4000,
                "slots": [[600, 720]],
            }
        ]

        svc_a = EmcDeltaStreamService()
        res_a = svc_a.ingest_batch(events, alias_pairs=pairs)

        shuffled = list(pairs)
        random.Random(42).shuffle(shuffled)
        svc_b = EmcDeltaStreamService()
        res_b = svc_b.ingest_batch(events, alias_pairs=shuffled)

        self.assertEqual(
            res_a.accepted_events[0].canonical_bands,
            ("B01_HF_26_80M", "B07_C_3G_6G"),
        )
        self.assertEqual(
            res_a.accepted_events[0].canonical_bands,
            res_b.accepted_events[0].canonical_bands,
        )
        self.assertEqual(res_a.batch_digest, res_b.batch_digest)

    def test_null_sentinels_never_coerced_to_zero(self) -> None:
        svc = EmcDeltaStreamService()
        res = svc.ingest_batch(
            [
                {
                    "event_id": "E-SENTINEL",
                    "chamber_id": "HV-BATT-B3",
                    "bands": ["B04_L_400_1000M"],
                    "max_load_kg": "N/A",
                    "quiet_zone_m": "-",
                    "shield_db": "未知",
                    "max_field_vm": "NULL",
                    "vswr": "",
                    "slots": [[540, 720]],
                }
            ]
        )
        self.assertEqual(len(res.accepted_events), 1)
        ev = res.accepted_events[0]
        self.assertIsNone(ev.max_load_kg)
        self.assertIsNone(ev.quiet_zone_m)
        self.assertIsNone(ev.shield_db)
        self.assertIsNone(ev.max_field_vm)
        self.assertIsNone(ev.vswr)

    def test_idempotent_deduplication_ignores_identical_replay(self) -> None:
        svc = EmcDeltaStreamService()
        ev = {
            "event_id": "E-DUP-1",
            "chamber_id": "ALSE-10M-A1",
            "bands": ["CISPR25-HF", "V2X-C"],
            "max_load_kg": 4500.0,
            "slots": [[600, 720], [720, 840]],
        }
        ev_reordered = {
            "event_id": "E-DUP-1",
            "chamber_id": "alse-10m-a1",
            "bands": ["3-6GHZ", "26-80MHZ"],
            "max_load_kg": 4500.0,
            "slots": [[720, 840], [600, 720]],
        }
        res = svc.ingest_batch([ev, ev_reordered])
        self.assertEqual(len(res.accepted_events), 1)
        self.assertEqual(res.deduplicated_count, 1)
        self.assertEqual(len(res.quarantined_records), 0)

    def test_conflicting_payload_quarantined_with_reason_code(self) -> None:
        svc = EmcDeltaStreamService()
        res = svc.ingest_batch(
            [
                {
                    "event_id": "E-CONFLICT",
                    "chamber_id": "HV-BATT-B3",
                    "bands": ["B04_L_400_1000M"],
                    "max_load_kg": 3200.0,
                },
                {
                    "event_id": "E-CONFLICT",
                    "chamber_id": "HV-BATT-B3",
                    "bands": ["B04_L_400_1000M"],
                    "max_load_kg": 9999.0,
                },
            ]
        )
        self.assertEqual(len(res.accepted_events), 1)
        self.assertEqual(len(res.quarantined_records), 1)
        self.assertEqual(res.quarantined_records[0].reason_code, "CONFLICTING_PAYLOAD")

    def test_missing_chamber_id_and_invalid_slot_quarantined(self) -> None:
        svc = EmcDeltaStreamService()
        res = svc.ingest_batch(
            [
                {"event_id": "E-BAD-CID", "chamber_id": "未知", "bands": ["B01_HF_26_80M"]},
                {
                    "event_id": "E-BAD-WIN",
                    "chamber_id": "SAC-3M-COMP1",
                    "bands": ["B01_HF_26_80M"],
                    "slots": [[800, 800]],
                },
            ]
        )
        self.assertEqual(len(res.accepted_events), 0)
        reasons = {q.event_id: q.reason_code for q in res.quarantined_records}
        self.assertEqual(reasons["E-BAD-CID"], "MISSING_CHAMBER_ID")
        self.assertEqual(reasons["E-BAD-WIN"], "INVALID_WINDOW")

    def test_resolver_prefers_standard_code_as_representative(self) -> None:
        resolver = BandAliasResolver()
        rep = resolver.union("ZZZ_CUSTOM_MMW", "MMWAVE-Q")
        self.assertEqual(rep, "B12_Q_33G_40G")
        self.assertEqual(resolver.resolve("zzz_custom_mmw"), "B12_Q_33G_40G")


if __name__ == "__main__":
    unittest.main()
