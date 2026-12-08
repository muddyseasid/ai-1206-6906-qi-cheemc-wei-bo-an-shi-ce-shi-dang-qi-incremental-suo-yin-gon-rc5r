"""Unit tests for test_fit_calibrator module."""

from __future__ import annotations

import math
import unittest

from anechoic_lab_index.test_fit_calibrator import (
    FitCandidateInput,
    TestFitCalibratorService,
    WelfordAccumulator,
)


class TestTestFitCalibrator(unittest.TestCase):
    def test_welford_zero_variance_and_large_offset(self) -> None:
        # Constant feature rows + large constant offset 1e7 + small perturbation
        vectors = [
            (10.0, 1e7 + 0.01, 200.0, 1.2, 4000.0),
            (10.0, 1e7 + 0.02, 200.0, 1.2, 4000.0),
            (10.0, 1e7 + 0.03, 200.0, 1.2, 4000.0),
            (10.0, 1e7 + 0.04, 200.0, 1.2, 4000.0),
        ]
        acc = WelfordAccumulator(dims=5, eps=1e-8)
        acc.update_many(vectors)
        stats = acc.snapshot()

        # Zero-variance dimension 0 has variance=0 and finite std=sqrt(eps)
        self.assertEqual(stats.variances[0], 0.0)
        self.assertAlmostEqual(stats.stds[0], math.sqrt(1e-8), places=12)
        # Large-offset dimension 1 avoids catastrophic cancellation (true pop var = 0.000125)
        self.assertAlmostEqual(stats.variances[1], 0.000125, places=9)
        self.assertTrue(all(math.isfinite(s) for s in stats.stds))

        cal = TestFitCalibratorService(eps=1e-8)
        cal.fit_baseline(vectors)
        res = cal.score_single(
            FitCandidateInput(chamber_id="C-CONST", feature_vector=vectors[1], rrf_score=0.03)
        )
        self.assertFalse(res.ood_rejected)
        self.assertTrue(math.isfinite(res.fit_score))
        self.assertEqual(res.z_scores[0], 0.0)

    def test_batch_invariance_with_padding(self) -> None:
        baseline = [
            (4.2, 108.0, 200.0, 1.25, 4500.0),
            (4.5, 112.0, 220.0, 1.18, 5200.0),
            (2.0, 96.0, 150.0, 1.32, 1200.0),
            (1.6, 116.0, 120.0, 1.12, 650.0),
            (3.0, 104.0, 180.0, 1.28, 3200.0),
        ]
        cal = TestFitCalibratorService()
        cal.fit_baseline(baseline)

        target = FitCandidateInput(
            chamber_id="ALSE-10M-EV2",
            feature_vector=(4.5, 112.0, 220.0, 1.18, 5200.0),
            rrf_score=0.045,
        )
        single_res = cal.score_single(target)

        padded_batch = [
            target,
            FitCandidateInput(
                chamber_id="PAD-0",
                feature_vector=(0.0, 0.0, 0.0, 0.0, 0.0),
                is_valid=False,
            ),
            FitCandidateInput(
                chamber_id="EXTREME-CH",
                feature_vector=(9.9, 150.0, 390.0, 1.01, 9000.0),
                is_valid=True,
            ),
            FitCandidateInput(
                chamber_id="PAD-1",
                feature_vector=(0.0, 0.0, 0.0, 0.0, 0.0),
                is_valid=False,
            ),
        ]
        batch_res = cal.score_batch(padded_batch)
        self.assertLessEqual(abs(single_res.fit_score - batch_res[0].fit_score), 1e-9)
        self.assertLessEqual(abs(single_res.calibrated_prob - batch_res[0].calibrated_prob), 1e-9)
        self.assertFalse(batch_res[1].is_valid)
        self.assertEqual(batch_res[1].reason_code, "PADDING_MASKED")

    def test_ood_rejects_out_of_band_frequency(self) -> None:
        cal = TestFitCalibratorService(freq_min_mhz=26.0, freq_max_mhz=40000.0)
        cal.fit_baseline([(4.0, 108.0, 180.0, 1.2, 4000.0)])

        too_high = FitCandidateInput(
            chamber_id="CATR-MMW-R1",
            feature_vector=(4.0, 108.0, 180.0, 1.2, 4000.0),
            min_freq_mhz=77000.0,
            max_freq_mhz=81000.0,
        )
        res_high = cal.score_single(too_high)
        self.assertTrue(res_high.ood_rejected)
        self.assertEqual(res_high.reason_code, "OOD_FREQUENCY_BAND")

        too_low = FitCandidateInput(
            chamber_id="ALSE-10M-A1",
            feature_vector=(4.0, 108.0, 180.0, 1.2, 4000.0),
            min_freq_mhz=5.0,
            max_freq_mhz=20.0,
        )
        res_low = cal.score_single(too_low)
        self.assertTrue(res_low.ood_rejected)
        self.assertEqual(res_low.reason_code, "OOD_FREQUENCY_BAND")

    def test_ood_rejects_extreme_feature_distance(self) -> None:
        cal = TestFitCalibratorService(ood_threshold=3.5)
        cal.fit_baseline(
            [
                (4.0, 108.0, 180.0, 1.20, 4000.0),
                (4.2, 110.0, 190.0, 1.22, 4200.0),
                (3.8, 106.0, 170.0, 1.18, 3800.0),
            ]
        )
        anomaly = FitCandidateInput(
            chamber_id="ANOMALY-CH",
            feature_vector=(20.0, 20.0, 380.0, 5.0, 25000.0),
        )
        res = cal.score_single(anomaly)
        self.assertTrue(res.ood_rejected)
        self.assertEqual(res.reason_code, "OOD_FEATURE_DISTANCE")
        self.assertGreater(res.ood_distance, 3.5)

    def test_calibrated_probability_is_bounded_and_monotonic_with_rrf(self) -> None:
        cal = TestFitCalibratorService()
        cal.fit_baseline(
            [
                (3.0, 105.0, 160.0, 1.25, 2500.0),
                (4.0, 110.0, 200.0, 1.20, 4000.0),
            ]
        )
        low_rrf = cal.score_single(
            FitCandidateInput("C1", (3.5, 107.5, 180.0, 1.22, 3250.0), rrf_score=0.01)
        )
        high_rrf = cal.score_single(
            FitCandidateInput("C1", (3.5, 107.5, 180.0, 1.22, 3250.0), rrf_score=0.05)
        )
        self.assertGreater(high_rrf.calibrated_prob, low_rrf.calibrated_prob)
        self.assertGreater(low_rrf.calibrated_prob, 0.0)
        self.assertLess(high_rrf.calibrated_prob, 1.0)

    def test_non_finite_feature_rejected_as_ood(self) -> None:
        cal = TestFitCalibratorService()
        cal.fit_baseline([(3.0, 105.0, 160.0, 1.25, 2500.0)])
        nan_cand = FitCandidateInput(
            chamber_id="C-NAN",
            feature_vector=(3.0, float("nan"), 160.0, 1.25, 2500.0),
        )
        res = cal.score_single(nan_cand)
        self.assertTrue(res.ood_rejected)
        self.assertEqual(res.reason_code, "OOD_NON_FINITE_FEATURE")


if __name__ == "__main__":
    unittest.main()
