"""Pure standard-library ThreadingHTTPServer exposing JSON API routes for anechoic_lab_index."""

from __future__ import annotations

import argparse
import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .scheduler import AnechoicLabOrchestrator
from .wal_store import StaleGenerationError

API_ROUTES: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness and active generation state"},
    {"method": "GET", "path": "/routes", "summary": "List available JSON API endpoints"},
    {"method": "GET", "path": "/api/vault/state", "summary": "Inspect active generation and history"},
    {"method": "GET", "path": "/api/ledger/receipts", "summary": "List publish/revoke/rollback receipts"},
    {"method": "POST", "path": "/api/delta/ingest", "summary": "Ingest delta events and publish generation"},
    {"method": "POST", "path": "/api/bitmap/build", "summary": "Rebuild segment bitmap and query bitmask"},
    {"method": "POST", "path": "/api/revoker/apply", "summary": "Apply PA fault tombstones and publish"},
    {"method": "POST", "path": "/api/search/query", "summary": "Multi-channel RRF chamber search + calibration"},
    {"method": "POST", "path": "/api/calibrator/score", "summary": "Run Welford batch-invariant fit scoring"},
    {"method": "POST", "path": "/api/vault/commit", "summary": "Commit snapshot with expected_generation lock"},
    {"method": "POST", "path": "/api/vault/rollback", "summary": "Rollback generation pointer to target snapshot"},
    {"method": "POST", "path": "/api/correction/withdrawal", "summary": "Plan and apply erroneous-withdrawal local patch or rollback+replay"},
    {"method": "POST", "path": "/api/correction/plan", "summary": "Analyze withdrawal scope and return local-patch vs rollback decision"},
    {"method": "POST", "path": "/api/ledger/export", "summary": "Atomically export ledger JSON via os.replace"},
    {"method": "POST", "path": "/api/eval/run", "summary": "Run Recall@K / NDCG@K offline evaluation"},
)


class AnechoicHttpHandler(BaseHTTPRequestHandler):
    """JSON HTTP request handler backed by AnechoicLabOrchestrator."""

    server_version = "AnechoicLabIndex/0.1"

    @property
    def orchestrator(self) -> AnechoicLabOrchestrator:
        return self.server.orchestrator  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Request JSON body must be an object")
        return parsed

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/healthz":
            view = self.orchestrator.vault.current_view()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "anechoic_lab_index",
                    "active_generation": view.active_generation,
                    "config_hash": view.config_hash,
                },
            )
            return
        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": list(API_ROUTES)})
            return
        if path == "/api/vault/state":
            self._send_json(HTTPStatus.OK, self.orchestrator.vault.current_view().to_dict())
            return
        if path == "/api/ledger/receipts":
            receipts = [r.to_dict() for r in self.orchestrator.ledger_service.list_receipts()]
            summary = self.orchestrator.ledger_service.summarize().to_dict()
            self._send_json(HTTPStatus.OK, {"summary": summary, "receipts": receipts})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_JSON", "detail": str(exc)})
            return

        try:
            if path == "/api/delta/ingest":
                result = self.orchestrator.ingest_and_publish(
                    events=list(body.get("events", [])),
                    alias_pairs=body.get("alias_pairs"),
                    note=str(body.get("note", "api delta ingest")),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/bitmap/build":
                seg = self.orchestrator.active_segment
                self._send_json(HTTPStatus.OK, seg.to_dict())
                return

            if path == "/api/revoker/apply":
                result = self.orchestrator.apply_faults_and_publish(
                    faults=list(body.get("faults", [])),
                    note=str(body.get("note", "api PA fault revocation")),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/search/query":
                result = self.orchestrator.query_and_calibrate(body)
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/calibrator/score":
                from .test_fit_calibrator.contracts import FitCandidateInput

                candidates = [
                    FitCandidateInput(
                        chamber_id=str(item.get("chamber_id", f"CAND-{i}")),
                        feature_vector=tuple(float(v) for v in item["feature_vector"]),
                        min_freq_mhz=float(item.get("min_freq_mhz", 26.0)),
                        max_freq_mhz=float(item.get("max_freq_mhz", 40000.0)),
                        required_field_vm=float(item.get("required_field_vm", 150.0)),
                        rrf_score=float(item.get("rrf_score", 0.0)),
                        is_valid=bool(item.get("is_valid", True)),
                    )
                    for i, item in enumerate(body.get("candidates", []))
                ]
                scored = [r.to_dict() for r in self.orchestrator.calibrator.score_batch(candidates)]
                self._send_json(HTTPStatus.OK, {"results": scored})
                return

            if path == "/api/vault/commit":
                expected_gen = int(body["expected_generation"])
                chambers = list(
                    body.get(
                        "chambers",
                        [rec.to_dict() for rec in self.orchestrator.active_segment.chambers.values()],
                    )
                )
                commit = self.orchestrator.vault.commit_generation(
                    expected_generation=expected_gen,
                    chambers_payload=chambers,
                    tombstones_payload=self.orchestrator.revoker_service.export_tombstones_dicts(),
                    tombstone_digest=self.orchestrator.revoker_service.tombstone_digest(),
                    note=str(body.get("note", "api commit")),
                )
                self._send_json(HTTPStatus.OK, commit.to_dict())
                return

            if path == "/api/vault/rollback":
                target_gen = int(body["target_generation"])
                expected_gen = (
                    int(body["expected_generation"])
                    if body.get("expected_generation") is not None
                    else None
                )
                rollback = self.orchestrator.rollback_generation(
                    target_generation=target_gen,
                    expected_generation=expected_gen,
                    reason_code=str(body.get("reason_code", "API_ROLLBACK")),
                    note=str(body.get("note", "")),
                )
                self._send_json(HTTPStatus.OK, rollback)
                return

            if path == "/api/correction/withdrawal":
                result = self.orchestrator.correct_erroneous_withdrawal(
                    withdrawal_fingerprint=body.get("withdrawal_fingerprint") or body.get("fingerprint"),
                    tombstone_ids=body.get("tombstone_ids"),
                    strategy=str(body.get("strategy", "auto")),
                    alias_pairs=body.get("alias_pairs"),
                    note=str(body.get("note", "api erroneous withdrawal correction")),
                    verify=bool(body.get("verify", True)),
                    expected_generation=(
                        int(body["expected_generation"])
                        if body.get("expected_generation") is not None
                        else None
                    ),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/correction/plan":
                plan = self.orchestrator.plan_withdrawal_correction(
                    withdrawal_fingerprint=body.get("withdrawal_fingerprint") or body.get("fingerprint"),
                    tombstone_ids=body.get("tombstone_ids"),
                    strategy=str(body.get("strategy", "auto")),
                    alias_pairs=body.get("alias_pairs"),
                )
                self._send_json(HTTPStatus.OK, plan)
                return

            if path == "/api/ledger/export":
                target_path = body.get("target_path") or str(
                    self.orchestrator.export_dir / "ledger_snapshot.json"
                )
                report = self.orchestrator.ledger_service.export_snapshot_json(target_path)
                self._send_json(HTTPStatus.OK, report.to_dict())
                return

            if path == "/api/eval/run":
                summary = self.orchestrator.evaluate_sample_queries(
                    queries_payload=list(body.get("queries", [])),
                    k=int(body.get("k", 5)),
                )
                self._send_json(HTTPStatus.OK, summary)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})
        except StaleGenerationError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": exc.code,
                    "expected": exc.expected,
                    "actual": exc.actual,
                    "detail": str(exc),
                },
            )
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "KEY_ERROR", "detail": str(exc)})
        except ValueError as exc:
            self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": "VALIDATION_ERROR", "detail": str(exc)})


def create_http_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    orchestrator: AnechoicLabOrchestrator | None = None,
) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), AnechoicHttpHandler)
    server.orchestrator = orchestrator or AnechoicLabOrchestrator()  # type: ignore[attr-defined]
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Anechoic Lab Index HTTP JSON Server")
    parser.add_argument("--host", default=os.environ.get("ANECHOIC_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("ANECHOIC_PORT", "8000")))
    parser.add_argument("--db-path", default=None)
    args = parser.parse_args(argv)

    orch = AnechoicLabOrchestrator(db_path=args.db_path)
    srv = create_http_server(host=args.host, port=args.port, orchestrator=orch)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
