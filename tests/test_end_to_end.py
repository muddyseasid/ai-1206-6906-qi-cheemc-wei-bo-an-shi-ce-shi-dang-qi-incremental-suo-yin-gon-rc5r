"""End-to-end integration tests across CLI, HTTP API, WAL rollback, and sample_data."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from anechoic_lab_index.cli import main as cli_main
from anechoic_lab_index.http_server import create_http_server
from anechoic_lab_index.scheduler import AnechoicLabOrchestrator


class TestEndToEnd(unittest.TestCase):
    def test_orchestrator_demo_runs_sample_data_and_exports_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orch = AnechoicLabOrchestrator(
                db_path=Path(tmp) / "demo.sqlite",
                export_dir=Path(tmp) / "exports",
            )
            out = orch.run_demo()
            self.assertEqual(out["mode"], "demo")
            self.assertEqual(out["vault_state"]["active_generation"], 2)
            self.assertTrue(out["ledger_export"]["atomic_replaced"])
            self.assertGreater(len(out["query_result"]["search"]["hits"]), 0)
            self.assertEqual(out["offline_eval"]["empty_relevant_count"], 1)

    def test_orchestrator_degraded_flow_revokes_and_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orch = AnechoicLabOrchestrator(
                db_path=Path(tmp) / "degraded.sqlite",
                export_dir=Path(tmp) / "exports",
            )
            out = orch.run_degraded_demo()
            self.assertEqual(out["mode"], "degraded")
            self.assertGreaterEqual(len(out["quarantined_deltas"]), 2)
            filtered_ids = [
                item["chamber_id"] for item in out["search_during_fault"]["search"]["filtered_out_chambers"]
            ]
            self.assertIn("ALSE-10M-A1", filtered_ids)
            self.assertTrue(out["ood_gating"]["calibrated_scores"] == [] or out["ood_gating"]["search"]["status"] in {"OK", "EMPTY_RESULTS"})
            self.assertEqual(out["rollback"]["restored_generation"], 2)
            self.assertEqual(out["vault_state"]["active_generation"], 2)

    def test_ood_frequency_request_rejected_through_orchestrator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orch = AnechoicLabOrchestrator(
                db_path=Path(tmp) / "ood.sqlite",
                export_dir=Path(tmp) / "exports",
            )
            res = orch.query_and_calibrate(
                {
                    "query_id": "Q-OOD-77G",
                    "required_bands": ["B12_Q_33G_40G"],
                    "min_freq_mhz": 77000.0,
                    "max_freq_mhz": 81000.0,
                }
            )
            self.assertGreater(len(res["calibrated_scores"]), 0)
            self.assertTrue(all(c["ood_rejected"] for c in res["calibrated_scores"]))
            self.assertEqual(res["calibrated_scores"][0]["reason_code"], "OOD_FREQUENCY_BAND")

    def test_http_server_health_routes_and_full_api_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orch = AnechoicLabOrchestrator(
                db_path=Path(tmp) / "http.sqlite",
                export_dir=Path(tmp) / "exports",
            )
            srv = create_http_server(host="127.0.0.1", port=0, orchestrator=orch)
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")
                self.assertEqual(health["active_generation"], 1)

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                    routes = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(routes["routes"]), 10)

                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/search/query",
                    data=json.dumps({"query_id": "Q-HTTP", "required_bands": ["V2X-C"]}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    search_out = json.loads(resp.read().decode("utf-8"))
                self.assertGreater(len(search_out["search"]["hits"]), 0)

                stale_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/vault/commit",
                    data=json.dumps({"expected_generation": 0}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as http_err:
                    urllib.request.urlopen(stale_req, timeout=3)
                self.assertEqual(http_err.exception.code, 409)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_cli_demo_and_degraded_exit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_a = str(Path(tmp) / "cli_demo.sqlite")
            db_b = str(Path(tmp) / "cli_deg.sqlite")
            buf_demo = io.StringIO()
            buf_deg = io.StringIO()
            with contextlib.redirect_stdout(buf_demo):
                rc_demo = cli_main(["--db-path", db_a, "demo", "--json"])
            with contextlib.redirect_stdout(buf_deg):
                rc_deg = cli_main(["--db-path", db_b, "degraded", "--json"])
            self.assertEqual(rc_demo, 0)
            self.assertEqual(rc_deg, 0)
            self.assertEqual(json.loads(buf_demo.getvalue())["mode"], "demo")
            self.assertEqual(json.loads(buf_deg.getvalue())["mode"], "degraded")

    def test_wal_persists_rollback_across_orchestrator_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "persist.sqlite"
            orch1 = AnechoicLabOrchestrator(db_path=db, export_dir=Path(tmp) / "exports")
            orch1.ingest_and_publish(
                events=[
                    {
                        "event_id": "E-PERSIST-1",
                        "chamber_id": "ALSE-10M-A1",
                        "bands": ["B01_HF_26_80M", "B07_C_3G_6G"],
                        "max_load_kg": 4800.0,
                    }
                ]
            )
            self.assertEqual(orch1.vault.current_view().active_generation, 2)

            orch2 = AnechoicLabOrchestrator(db_path=db, export_dir=Path(tmp) / "exports")
            self.assertEqual(orch2.vault.current_view().active_generation, 2)
            rb = orch2.rollback_generation(target_generation=1, expected_generation=2)
            self.assertEqual(rb["restored_generation"], 1)


if __name__ == "__main__":
    unittest.main()
