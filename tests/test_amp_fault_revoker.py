"""Unit tests for amp_fault_revoker module."""

from __future__ import annotations

import unittest

from anechoic_lab_index.amp_fault_revoker import (
    AmpFaultRevokerService,
    windows_overlap,
)


class TestAmpFaultRevoker(unittest.TestCase):
    def test_half_open_adjacent_windows_do_not_conflict(self) -> None:
        self.assertFalse(windows_overlap(600, 720, 720, 840))
        self.assertFalse(windows_overlap(720, 840, 600, 720))
        self.assertTrue(windows_overlap(600, 721, 720, 840))

    def test_revoker_blocks_overlapping_slot_and_allows_adjacent_slot(self) -> None:
        svc = AmpFaultRevokerService()
        svc.register_faults(
            [
                {
                    "tombstone_id": "TS-1",
                    "chamber_id": "ALSE-10M-A1",
                    "amp_unit": "PA-KU-02",
                    "start_min": 600,
                    "end_min": 720,
                    "reason_code": "AMP_PA_FAULT",
                }
            ]
        )
        avail, rejects = svc.filter_chamber_slots(
            "ALSE-10M-A1",
            slots=[(480, 600), (600, 720), (720, 840)],
        )
        self.assertEqual(avail, [(480, 600), (720, 840)])
        self.assertEqual(len(rejects), 1)
        self.assertEqual(rejects[0].tombstone_id, "TS-1")
        self.assertEqual(rejects[0].reason_code, "AMP_PA_FAULT")

    def test_zero_length_or_inverted_fault_window_rejected(self) -> None:
        svc = AmpFaultRevokerService()
        res = svc.register_faults(
            [
                {
                    "tombstone_id": "TS-ZERO",
                    "chamber_id": "CATR-MMW-R1",
                    "start_min": 720,
                    "end_min": 720,
                    "reason_code": "AMP_PA_FAULT",
                },
                {
                    "tombstone_id": "TS-INV",
                    "chamber_id": "CATR-MMW-R1",
                    "start_min": 900,
                    "end_min": 840,
                    "reason_code": "CAL_EXPIRED",
                },
            ]
        )
        self.assertEqual(len(res.applied_tombstones), 0)
        self.assertEqual(len(res.rejected_faults), 2)
        self.assertEqual(res.rejected_faults[0]["reason_code"], "INVALID_WINDOW")
        self.assertEqual(res.rejected_faults[1]["reason_code"], "INVALID_WINDOW")

    def test_clear_tombstone_restores_window_availability(self) -> None:
        svc = AmpFaultRevokerService()
        svc.register_faults(
            [
                {
                    "tombstone_id": "TS-CAL",
                    "chamber_id": "SAC-3M-COMP1",
                    "amp_unit": "PA-COMP-02",
                    "start_min": 660,
                    "end_min": 780,
                    "reason_code": "CAL_EXPIRED",
                }
            ]
        )
        self.assertTrue(svc.check_window("SAC-3M-COMP1", 660, 780).blocked)
        self.assertTrue(svc.clear_tombstone("TS-CAL"))
        check_after = svc.check_window("SAC-3M-COMP1", 660, 780)
        self.assertFalse(check_after.blocked)
        self.assertEqual(check_after.reason_code, "CLEAR")

    def test_check_window_flags_invalid_query_bounds(self) -> None:
        svc = AmpFaultRevokerService()
        res = svc.check_window("ALSE-10M-A1", 720, 720)
        self.assertTrue(res.blocked)
        self.assertEqual(res.reason_code, "INVALID_WINDOW")

    def test_load_snapshot_restores_active_tombstones_and_digest(self) -> None:
        svc = AmpFaultRevokerService()
        svc.load_snapshot(
            [
                {
                    "tombstone_id": "TS-SNAP-1",
                    "chamber_id": "HV-BATT-B3",
                    "amp_unit": "PA-BATT-03",
                    "start_min": 540,
                    "end_min": 720,
                    "reason_code": "THERMAL_SHUTDOWN",
                    "active": True,
                }
            ]
        )
        self.assertEqual(len(svc.active_tombstones("HV-BATT-B3")), 1)
        digest_before = svc.tombstone_digest()
        svc.clear_tombstone("TS-SNAP-1")
        self.assertNotEqual(digest_before, svc.tombstone_digest())


if __name__ == "__main__":
    unittest.main()
