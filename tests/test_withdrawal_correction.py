"""Regression tests for erroneous-withdrawal correction: scope decision, durable idempotency,
same-id/different-content isolation, monotonic generations, fingerprinted release orders, and
effective-version band-alias recall after local patch / rollback+replay.
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from anechoic_lab_index.cli import main as cli_main
from anechoic_lab_index.http_server import create_http_server
from anechoic_lab_index.scheduler import AnechoicLabOrchestrator
from anechoic_lab_index.withdrawal_correction import (
    alias_map_digest,
    compute_withdrawal_fingerprint,
)


def narrow_events() -> list[dict]:
    return [
        {
            "event_id": "E-LOCAL-1",
            "chamber_id": "NARROW-C7",
            "op": "UPSERT",
            "bands": ["LOCAL-C-BAND"],
            "max_load_kg": 800.0,
            "quiet_zone_m": 1.5,
            "shield_db": 100.0,
            "max_field_vm": 120.0,
            "vswr": 1.1,
            "slots": [[600, 720]],
        }
    ]


NARROW_ALIAS_PAIRS = [["LOCAL-C-BAND", "B07_C_3G_6G"]]


def narrow_bad_fault() -> dict:
    return {
        "tombstone_id": "TS-BAD-LOCAL",
        "chamber_id": "NARROW-C7",
        "amp_unit": "PA-C-9",
        "start_min": 600,
        "end_min": 720,
        "reason_code": "AMP_PA_FAULT",
        "note": "false alarm on narrow C-band chamber",
    }


class WithdrawalFingerprintTests(unittest.TestCase):
    def test_fingerprint_is_order_invariant_and_content_sensitive(self) -> None:
        batch_a = [
            {"tombstone_id": "TS-2", "chamber_id": "C2", "amp_unit": "PA-B", "start_min": 10, "end_min": 20, "reason_code": "CAL_EXPIRED"},
            {"tombstone_id": "TS-1", "chamber_id": "C1", "amp_unit": "PA-A", "start_min": 0, "end_min": 30, "reason_code": "AMP_PA_FAULT"},
        ]
        batch_b = list(reversed(batch_a))
        fp_a = compute_withdrawal_fingerprint(batch_a)
        fp_b = compute_withdrawal_fingerprint(batch_b)
        self.assertEqual(fp_a, fp_b)
        self.assertTrue(fp_a.startswith("WD-FP-"))
        changed = [dict(batch_a[0], end_min=21)] + [batch_a[1]]
        self.assertNotEqual(compute_withdrawal_fingerprint(changed), fp_a)

    def test_alias_map_digest_stable(self) -> None:
        m1 = {"B": "B07_C_3G_6G", "A": "B01_HF_26_80M"}
        m2 = {"A": "B01_HF_26_80M", "B": "B07_C_3G_6G"}
        self.assertEqual(alias_map_digest(m1), alias_map_digest(m2))
        self.assertNotEqual(alias_map_digest(m1), alias_map_digest({"A": "B07_C_3G_6G"}))


class DurableIncrementIdempotencyTests(unittest.TestCase):
    def test_retry_after_restart_applies_same_increment_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "dedup.sqlite"
            orch1 = AnechoicLabOrchestrator(db_path=db, export_dir=Path(tmp) / "exports")
            orch1.ingest_and_publish(
                events=[
                    {
                        "event_id": "E-RESTART-DUP",
                        "chamber_id": "DUP-CH",
                        "bands": ["B07_C_3G_6G"],
                        "max_load_kg": 3000.0,
                        "slots": [[600, 720]],
                    }
                ],
            )
            self.assertEqual(orch1.vault.current_view().active_generation, 2)
            self.assertEqual(len(orch1.wal_store.list_dedup_events()), 1)

            # Simulate process restart: fresh orchestrator over the same SQLite file.
            orch2 = AnechoicLabOrchestrator(db_path=db, export_dir=Path(tmp) / "exports")
            replay = orch2.ingest_and_publish(
                events=[
                    {
                        "event_id": "E-RESTART-DUP",
                        "chamber_id": "DUP-CH",
                        "bands": ["B07_C_3G_6G"],
                        "max_load_kg": 3000.0,
                        "slots": [[600, 720]],
                    }
                ]
            )
            self.assertIsNone(replay["commit"])
            self.assertTrue(replay["skipped_publish"])
            self.assertEqual(replay["ingest"]["deduplicated_count"], 1)
            self.assertEqual(len(replay["ingest"]["accepted_events"]), 0)
            # No new generation is minted by the retried increment.
            self.assertEqual(orch2.vault.current_view().active_generation, 2)
            self.assertEqual(
                [g["generation"] for g in orch2.wal_store.list_generations()], [1, 2]
            )
            rows = orch2.wal_store.list_dedup_events()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["event_id"], "E-RESTART-DUP")

            # A genuinely new increment after restart still publishes.
            fresh = orch2.ingest_and_publish(
                events=[
                    {
                        "event_id": "E-NEW-AFTER-RESTART",
                        "chamber_id": "NEW-CH",
                        "bands": ["B05_S_1G_2G"],
                        "max_load_kg": 1200.0,
                    }
                ]
            )
            self.assertIsNotNone(fresh["commit"])
            self.assertEqual(fresh["commit"]["generation"], 3)

    def test_same_event_id_different_content_after_restart_is_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "conflict.sqlite"
            orch1 = AnechoicLabOrchestrator(db_path=db, export_dir=Path(tmp) / "exports")
            orch1.ingest_and_publish(
                events=[
                    {
                        "event_id": "E-SAME-ID",
                        "chamber_id": "CONFLICT-CH",
                        "bands": ["B04_L_400_1000M"],
                        "max_load_kg": 3200.0,
                    }
                ]
            )

            orch2 = AnechoicLabOrchestrator(db_path=db, export_dir=Path(tmp) / "exports")
            clash = orch2.ingest_and_publish(
                events=[
                    {
                        "event_id": "E-SAME-ID",
                        "chamber_id": "CONFLICT-CH",
                        "bands": ["B04_L_400_1000M"],
                        "max_load_kg": 9999.0,
                    }
                ]
            )
            reasons = {q["event_id"]: q["reason_code"] for q in clash["ingest"]["quarantined_records"]}
            self.assertEqual(reasons["E-SAME-ID"], "CONFLICTING_PAYLOAD")
            self.assertIsNone(clash["commit"])

            # The first payload remains the effective historical schedule.
            snap = orch2.wal_store.load_snapshot(2)
            rec = next(c for c in snap["chambers"] if c["chamber_id"] == "CONFLICT-CH")
            self.assertEqual(rec["max_load_kg"], 3200.0)
            self.assertEqual(orch2.vault.current_view().active_generation, 2)


class LocalPatchCorrectionTests(unittest.TestCase):
    def _build_timeline(self, tmp: str) -> tuple[AnechoicLabOrchestrator, str]:
        db = Path(tmp) / "local_corr.sqlite"
        orch = AnechoicLabOrchestrator(db_path=db, export_dir=Path(tmp) / "exports")
        orch.ingest_and_publish(events=narrow_events(), alias_pairs=NARROW_ALIAS_PAIRS, note="add narrow C-band chamber")
        revoke = orch.apply_faults_and_publish(faults=[narrow_bad_fault()], note="erroneous narrow withdrawal")
        fp = revoke["withdrawal_fingerprint"]
        # A separate, legitimate withdrawal that must survive the correction.
        orch.apply_faults_and_publish(
            faults=[
                {
                    "tombstone_id": "TS-GOOD-OTHER",
                    "chamber_id": "SAC-3M-COMP1",
                    "amp_unit": "PA-COMP-02",
                    "start_min": 540,
                    "end_min": 660,
                    "reason_code": "CAL_EXPIRED",
                }
            ],
            note="legitimate calibration withdrawal",
        )
        # A later normal schedule added after the erroneous withdrawal.
        orch.ingest_and_publish(
            events=[
                {
                    "event_id": "E-LATER-1",
                    "chamber_id": "LATER-B5",
                    "bands": ["B05_S_1G_2G"],
                    "max_load_kg": 2000.0,
                    "slots": [[800, 900]],
                }
            ],
            note="later normal schedule",
        )
        return orch, fp

    def test_narrow_scope_plans_local_patch_and_aligns_search_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orch, fp = self._build_timeline(tmp)
            db = orch.wal_store.db_path

            before = orch.query_and_calibrate(
                {
                    "query_id": "Q-BEFORE",
                    "required_bands": ["LOCAL-C-BAND"],
                    "window_start": 600,
                    "window_end": 720,
                    "top_k": 50,
                }
            )
            self.assertFalse(any(h["chamber_id"] == "NARROW-C7" for h in before["search"]["hits"]))
            filtered = next(f for f in before["search"]["filtered_out_chambers"] if f["chamber_id"] == "NARROW-C7")
            self.assertEqual(filtered["blocking_tombstones"], ["TS-BAD-LOCAL"])

            # Restart before correcting: fingerprint/ledger/alias map must all survive.
            orch = AnechoicLabOrchestrator(db_path=db, export_dir=Path(tmp) / "exports")
            plan = orch.plan_withdrawal_correction(fp)
            self.assertEqual(plan["decision"], "LOCAL_PATCH")
            self.assertFalse(plan["forced"])
            self.assertIn("CORRECTION_SCOPE_WITHIN_LOCAL_LIMITS", plan["reasons"])
            scope = plan["scope"]
            self.assertEqual(scope["tombstone_ids"], ["TS-BAD-LOCAL"])
            self.assertEqual(scope["affected_chamber_ids"], ["NARROW-C7"])
            self.assertEqual(scope["affected_band_codes"], ["B07_C_3G_6G"])
            self.assertEqual(scope["alias_drift_classes"], [])

            corr = orch.correct_erroneous_withdrawal(fp, strategy="auto")
            self.assertEqual(corr["decision"], "LOCAL_PATCH")
            self.assertEqual(corr["release_order"]["withdrawal_fingerprint"], fp)
            self.assertEqual(corr["commit"]["generation"], 6)
            self.assertEqual(corr["vault_state"]["available_generations"], [1, 2, 3, 4, 5, 6])
            self.assertTrue(corr["alignment"]["aligned"])
            self.assertTrue(corr["alignment"]["after"]["recalled"])

            # Search is aligned via the effective version's band alias (restored from snapshot).
            after = orch.query_and_calibrate(
                {
                    "query_id": "Q-AFTER",
                    "required_bands": ["LOCAL-C-BAND"],
                    "window_start": 600,
                    "window_end": 720,
                    "top_k": 50,
                }
            )
            hit = next(h for h in after["search"]["hits"] if h["chamber_id"] == "NARROW-C7")
            self.assertEqual([list(s) for s in hit["available_slots"]], [[600, 720]])
            self.assertEqual(after["alias"]["resolved_required_bands"], ["B07_C_3G_6G"])
            self.assertEqual(after["search"]["generation"], 6)

            # Only the erroneous tombstone is removed; the legitimate later withdrawal stays.
            active_ids = [t.tombstone_id for t in orch.revoker_service.active_tombstones()]
            self.assertEqual(active_ids, ["TS-GOOD-OTHER"])

            # Historical generations are immutable and still carry the withdrawal evidence.
            g3 = orch.wal_store.load_snapshot(3)
            self.assertEqual(g3["note"], "erroneous narrow withdrawal")
            self.assertIn("TS-BAD-LOCAL", [t["tombstone_id"] for t in g3["tombstones"]])
            self.assertTrue(any(c["chamber_id"] == "NARROW-C7" for c in g3["chambers"]))
            self.assertFalse(any(c["chamber_id"] == "LATER-B5" for c in g3["chambers"]))
            g5 = orch.wal_store.load_snapshot(5)
            self.assertTrue(any(c["chamber_id"] == "LATER-B5" for c in g5["chambers"]))
            self.assertEqual(
                {t["tombstone_id"] for t in g5["tombstones"]},
                {"TS-BAD-LOCAL", "TS-GOOD-OTHER"},
            )

            # The发版单 (ledger receipt) annotates the withdrawal fingerprint.
            receipts = orch.ledger_service.list_receipts()
            revoke_rcpt = next(r for r in receipts if r.action == "REVOKE_PA_FAULT" and r.generation == 3)
            self.assertEqual(revoke_rcpt.detail["withdrawal_fingerprint"], fp)
            self.assertEqual(revoke_rcpt.detail["withdrawal_tombstones"][0]["tombstone_id"], "TS-BAD-LOCAL")
            correction_rcpt = receipts[-1]
            self.assertEqual(correction_rcpt.action, "CORRECT_WITHDRAWAL")
            self.assertEqual(correction_rcpt.generation, 6)
            self.assertEqual(correction_rcpt.detail["withdrawal_fingerprint"], fp)
            self.assertEqual(correction_rcpt.detail["correction_strategy"], "LOCAL_PATCH")
            self.assertEqual(correction_rcpt.detail["removed_tombstone_ids"], ["TS-BAD-LOCAL"])


class FullReplayRollbackCorrectionTests(unittest.TestCase):
    def test_wide_alias_scope_chooses_full_replay_and_preserves_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "full_corr.sqlite"
            orch = AnechoicLabOrchestrator(db_path=db, export_dir=Path(tmp) / "exports")
            revoke = orch.apply_faults_and_publish(
                faults=[
                    {
                        "tombstone_id": "TS-WIDE-BAD",
                        "chamber_id": "ALSE-10M-A1",
                        "amp_unit": "PA-KU-02",
                        "start_min": 600,
                        "end_min": 720,
                        "reason_code": "AMP_PA_FAULT",
                        "note": "wide erroneous withdrawal on 9-band chamber",
                    }
                ],
                note="wide erroneous withdrawal",
            )
            fp = revoke["withdrawal_fingerprint"]
            self.assertEqual(revoke["base_generation"], 1)

            # Later normal schedule that a naive rollback to G1 would sweep away.
            orch.ingest_and_publish(
                events=[
                    {
                        "event_id": "E-AFTER-WIDE",
                        "chamber_id": "AFTER-WIDE-CH",
                        "bands": ["B08_X_6G_12G"],
                        "max_load_kg": 1500.0,
                        "slots": [[900, 1020]],
                    }
                ],
                note="later normal schedule after wide withdrawal",
            )

            plan = orch.plan_withdrawal_correction(fp)
            self.assertEqual(plan["decision"], "FULL_REPLAY_ROLLBACK")
            self.assertIn("CORRECTION_ALIAS_SCOPE_WIDE", plan["reasons"])
            self.assertGreater(len(plan["scope"]["affected_band_codes"]), 3)

            corr = orch.correct_erroneous_withdrawal(fp)
            self.assertEqual(corr["decision"], "FULL_REPLAY_ROLLBACK")
            self.assertEqual(corr["rollback"]["restored_generation"], 1)
            self.assertEqual(corr["replay"]["replayed_generations"], [2, 3])
            self.assertEqual(corr["replay"]["replayed_event_ids"], ["E-AFTER-WIDE"])
            self.assertEqual(corr["replay"]["replay_source"], "delta_replay")
            self.assertEqual(corr["commit"]["generation"], 4)
            self.assertEqual(corr["vault_state"]["available_generations"], [1, 2, 3, 4])
            self.assertTrue(corr["alignment"]["aligned"])

            # Both the restored wide chamber and the later-added schedule are recallable.
            alse = orch.query_and_calibrate(
                {
                    "query_id": "Q-ALSE-AFTER",
                    "required_bands": ["B09_KU_12G_18G"],
                    "window_start": 600,
                    "window_end": 720,
                    "top_k": 50,
                }
            )
            hit_alse = next(h for h in alse["search"]["hits"] if h["chamber_id"] == "ALSE-10M-A1")
            self.assertEqual([list(s) for s in hit_alse["available_slots"]], [[600, 720]])
            later = orch.query_and_calibrate(
                {
                    "query_id": "Q-LATER-AFTER",
                    "required_bands": ["B08_X_6G_12G"],
                    "window_start": 900,
                    "window_end": 1020,
                    "top_k": 50,
                }
            )
            hit_later = next(h for h in later["search"]["hits"] if h["chamber_id"] == "AFTER-WIDE-CH")
            self.assertEqual([list(s) for s in hit_later["available_slots"]], [[900, 1020]])

            # Active tombstone set is clean; the erroneous withdrawal survives in history.
            self.assertEqual(orch.revoker_service.active_tombstones(), [])
            g2 = orch.wal_store.load_snapshot(2)
            self.assertEqual(g2["note"], "wide erroneous withdrawal")
            self.assertIn("TS-WIDE-BAD", [t["tombstone_id"] for t in g2["tombstones"]])
            g3 = orch.wal_store.load_snapshot(3)
            self.assertTrue(any(c["chamber_id"] == "AFTER-WIDE-CH" for c in g3["chambers"]))
            g4 = orch.wal_store.load_snapshot(4)
            self.assertTrue(any(c["chamber_id"] == "AFTER-WIDE-CH" for c in g4["chambers"]))
            self.assertTrue(any(c["chamber_id"] == "ALSE-10M-A1" for c in g4["chambers"]))

            actions = [(r.action, r.generation) for r in orch.ledger_service.list_receipts()]
            self.assertIn(("ROLLBACK", 1), actions)
            self.assertIn(("CORRECT_WITHDRAWAL", 4), actions)
            correction_rcpt = orch.ledger_service.list_receipts()[-1]
            self.assertEqual(correction_rcpt.detail["withdrawal_fingerprint"], fp)
            self.assertEqual(correction_rcpt.detail["correction_strategy"], "FULL_REPLAY_ROLLBACK")
            self.assertEqual(correction_rcpt.detail["rolled_back_to_generation"], 1)


class RollbackRepublishImmutabilityTests(unittest.TestCase):
    def test_republish_after_rollback_allocates_fresh_generation_and_keeps_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "republish.sqlite"
            orch = AnechoicLabOrchestrator(db_path=db, export_dir=Path(tmp) / "exports")
            orch.ingest_and_publish(
                events=[
                    {
                        "event_id": "E-HIST-1",
                        "chamber_id": "ROLLBACK-HIST-CH",
                        "bands": ["B07_C_3G_6G"],
                        "max_load_kg": 4100.0,
                        "slots": [[600, 720]],
                    }
                ],
                note="historical delta publish",
            )
            self.assertEqual(orch.vault.current_view().active_generation, 2)

            rb = orch.rollback_generation(target_generation=1, expected_generation=2)
            self.assertEqual(rb["restored_generation"], 1)

            # Re-publish with a new increment after the rollback must NOT reuse/overwrite G2.
            repub = orch.ingest_and_publish(
                events=[
                    {
                        "event_id": "E-REPUB-1",
                        "chamber_id": "REPUBLISH-CH",
                        "bands": ["B05_S_1G_2G"],
                        "max_load_kg": 1700.0,
                    }
                ],
                note="republished after rollback",
            )
            self.assertIsNotNone(repub["commit"])
            self.assertEqual(repub["commit"]["generation"], 3)
            self.assertEqual(
                [g["generation"] for g in orch.wal_store.list_generations()], [1, 2, 3]
            )

            # The historical G2 snapshot (and its schedule) is byte-for-byte retained.
            g2 = orch.wal_store.load_snapshot(2)
            self.assertEqual(g2["note"], "historical delta publish")
            hist = next(c for c in g2["chambers"] if c["chamber_id"] == "ROLLBACK-HIST-CH")
            self.assertEqual(hist["max_load_kg"], 4100.0)
            self.assertEqual([list(s) for s in hist["slots"]], [[600, 720]])

            g3 = orch.wal_store.load_snapshot(3)
            self.assertTrue(any(c["chamber_id"] == "REPUBLISH-CH" for c in g3["chambers"]))
            # G3 is built on the rolled-back G1 seed, so the rolled-away G2-only chamber
            # is not silently resurrected; G2 itself remains available for audit/rollback.
            self.assertFalse(any(c["chamber_id"] == "ROLLBACK-HIST-CH" for c in g3["chambers"]))


class StrategyOverrideAndUnresolvedTests(unittest.TestCase):
    def test_explicit_strategy_override_and_unresolved_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "override.sqlite"
            orch = AnechoicLabOrchestrator(db_path=db, export_dir=Path(tmp) / "exports")
            orch.ingest_and_publish(events=narrow_events(), alias_pairs=NARROW_ALIAS_PAIRS)
            revoke = orch.apply_faults_and_publish(faults=[narrow_bad_fault()])
            fp = revoke["withdrawal_fingerprint"]

            forced_full = orch.plan_withdrawal_correction(fp, strategy="full")
            self.assertEqual(forced_full["decision"], "FULL_REPLAY_ROLLBACK")
            self.assertTrue(forced_full["forced"])
            self.assertIn("CORRECTION_STRATEGY_EXPLICIT_OVERRIDE", forced_full["reasons"])

            forced_local = orch.plan_withdrawal_correction(
                revoke["withdrawal_fingerprint"] + "x", strategy="local_patch"
            )
            # Unknown fingerprint stays unresolved even with an explicit local preference;
            # the safe auto decision is full replay and execution raises a clear error.
            self.assertFalse(forced_local["scope"]["resolved"])
            with self.assertRaises(ValueError) as ctx:
                orch.correct_erroneous_withdrawal(
                    withdrawal_fingerprint="WD-FP-does-not-exist", strategy="auto"
                )
            self.assertIn("CORRECTION_SCOPE_UNRESOLVED", str(ctx.exception))


class CorrectionCliAndHttpTests(unittest.TestCase):
    def test_cli_correct_withdrawal_emits_fingerprinted_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cli_corr.sqlite"
            orch = AnechoicLabOrchestrator(db_path=db, export_dir=Path(tmp) / "exports")
            orch.ingest_and_publish(events=narrow_events(), alias_pairs=NARROW_ALIAS_PAIRS)
            revoke = orch.apply_faults_and_publish(faults=[narrow_bad_fault()])
            fp = revoke["withdrawal_fingerprint"]

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(
                    [
                        "--db-path",
                        str(db),
                        "correct-withdrawal",
                        "--fingerprint",
                        fp,
                        "--strategy",
                        "auto",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["decision"], "LOCAL_PATCH")
            self.assertEqual(payload["release_order"]["withdrawal_fingerprint"], fp)
            self.assertTrue(payload["alignment"]["aligned"])

    def test_http_correction_plan_and_apply_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "http_corr.sqlite"
            orch = AnechoicLabOrchestrator(db_path=db, export_dir=Path(tmp) / "exports")
            orch.ingest_and_publish(events=narrow_events(), alias_pairs=NARROW_ALIAS_PAIRS)
            revoke = orch.apply_faults_and_publish(faults=[narrow_bad_fault()])
            fp = revoke["withdrawal_fingerprint"]

            srv = create_http_server(host="127.0.0.1", port=0, orchestrator=orch)
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                plan_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/correction/plan",
                    data=json.dumps({"withdrawal_fingerprint": fp}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(plan_req, timeout=5) as resp:
                    plan = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(plan["decision"], "LOCAL_PATCH")

                apply_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/correction/withdrawal",
                    data=json.dumps({"withdrawal_fingerprint": fp}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(apply_req, timeout=5) as resp:
                    corr = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(corr["decision"], "LOCAL_PATCH")
                self.assertEqual(corr["release_order"]["withdrawal_fingerprint"], fp)
                self.assertTrue(corr["alignment"]["aligned"])

                search_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/search/query",
                    data=json.dumps(
                        {
                            "query_id": "Q-HTTP-ALIGN",
                            "required_bands": ["LOCAL-C-BAND"],
                            "window_start": 600,
                            "window_end": 720,
                            "top_k": 50,
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(search_req, timeout=5) as resp:
                    search_out = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(
                    any(h["chamber_id"] == "NARROW-C7" for h in search_out["search"]["hits"])
                )
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
