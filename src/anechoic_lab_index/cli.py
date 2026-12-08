"""Structured CLI entrypoint for EMC chamber incremental indexing, revocation, search, and rollback."""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Any

from .http_server import create_http_server
from .scheduler import AnechoicLabOrchestrator


def _build_orchestrator(db_path: str | None) -> AnechoicLabOrchestrator:
    if db_path:
        db = Path(db_path)
        return AnechoicLabOrchestrator(db_path=db, export_dir=db.parent / "exports")
    tmp_dir = Path(tempfile.mkdtemp(prefix="anechoic_cli_"))
    return AnechoicLabOrchestrator(
        db_path=tmp_dir / "anechoic_cli.sqlite",
        export_dir=tmp_dir / "exports",
    )


def _print_output(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for key, val in payload.items():
        if isinstance(val, (dict, list)):
            print(f"{key}: {json.dumps(val, ensure_ascii=False)}")
        else:
            print(f"{key}: {val}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="anechoic-lab-index",
        description="Automotive EMC anechoic chamber schedule index & PA fault rollback CLI",
    )
    parser.add_argument("--db-path", default=None, help="Path to SQLite WAL database file")
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run standard incremental index + search + eval demo")
    p_demo.add_argument("--json", action="store_true", help="Output structured JSON")

    p_deg = sub.add_parser("degraded", help="Run dirty delta + PA fault revocation + rollback demo")
    p_deg.add_argument("--json", action="store_true", help="Output structured JSON")

    p_ingest = sub.add_parser("ingest", help="Ingest a JSON file of chamber delta events")
    p_ingest.add_argument("--file", required=True, help="Path to delta JSON file")
    p_ingest.add_argument("--note", default="cli delta ingest")
    p_ingest.add_argument("--json", action="store_true")

    p_revoke = sub.add_parser("revoke", help="Apply PA fault tombstones from JSON file")
    p_revoke.add_argument("--file", required=True, help="Path to PA fault JSON file")
    p_revoke.add_argument("--json", action="store_true")

    p_search = sub.add_parser("search", help="Query available EMC chambers with RRF + Welford score")
    p_search.add_argument("--band", action="append", default=[], help="Required canonical/alias band")
    p_search.add_argument("--min-freq", type=float, default=26.0)
    p_search.add_argument("--max-freq", type=float, default=40000.0)
    p_search.add_argument("--load-kg", type=float, default=0.0)
    p_search.add_argument("--field-vm", type=float, default=120.0)
    p_search.add_argument("--window-start", type=int, default=None)
    p_search.add_argument("--window-end", type=int, default=None)
    p_search.add_argument("--top-k", type=int, default=5)
    p_search.add_argument("--json", action="store_true")

    p_rb = sub.add_parser("rollback", help="Rollback active generation pointer to target snapshot")
    p_rb.add_argument("--target-gen", type=int, required=True)
    p_rb.add_argument("--expected-gen", type=int, default=None)
    p_rb.add_argument("--reason", default="CLI_ROLLBACK")
    p_rb.add_argument("--json", action="store_true")

    p_corr = sub.add_parser(
        "correct-withdrawal",
        aliases=["correct", "withdrawal-correct", "correction"],
        help="Correct an erroneous撤排: auto choose local patch or rollback+lineage replay by scope",
    )
    p_corr.add_argument("--fingerprint", default=None, help="Withdrawal fingerprint WD-FP-... from the revoke release order")
    p_corr.add_argument("--tombstone-id", action="append", default=[], help="Explicit tombstone id to correct (repeatable)")
    p_corr.add_argument("--file", default=None, help="Optional JSON correction request file (fingerprint/strategy/alias_pairs)")
    p_corr.add_argument("--strategy", choices=["auto", "local", "local_patch", "full", "rollback", "full_replay_rollback"], default="auto")
    p_corr.add_argument("--note", default="cli erroneous withdrawal correction")
    p_corr.add_argument("--no-verify", action="store_true", help="Skip before/after recall alignment probe")
    p_corr.add_argument("--json", action="store_true")

    p_eval = sub.add_parser("eval", help="Evaluate Recall@K and NDCG@K on query file")
    p_eval.add_argument("--file", required=True, help="Path to eval queries JSON file")
    p_eval.add_argument("--k", type=int, default=5)
    p_eval.add_argument("--json", action="store_true")

    p_srv = sub.add_parser("serve", help="Run HTTP JSON server")
    p_srv.add_argument("--host", default="0.0.0.0")
    p_srv.add_argument("--port", type=int, default=8000)

    args = parser.parse_args(argv)
    orch = _build_orchestrator(args.db_path)

    if args.command == "demo":
        _print_output(orch.run_demo(), as_json=args.json)
        return 0

    if args.command == "degraded":
        _print_output(orch.run_degraded_demo(), as_json=args.json)
        return 0

    if args.command == "ingest":
        doc = json.loads(Path(args.file).read_text(encoding="utf-8"))
        res = orch.ingest_and_publish(
            events=doc.get("events", []),
            alias_pairs=doc.get("alias_pairs", []),
            note=args.note,
        )
        _print_output(res, as_json=args.json)
        return 0

    if args.command == "revoke":
        doc = json.loads(Path(args.file).read_text(encoding="utf-8"))
        res = orch.apply_faults_and_publish(faults=doc.get("faults", []))
        _print_output(res, as_json=args.json)
        return 0

    if args.command == "search":
        res = orch.query_and_calibrate(
            {
                "query_id": "Q-CLI",
                "required_bands": args.band,
                "min_freq_mhz": args.min_freq,
                "max_freq_mhz": args.max_freq,
                "required_load_kg": args.load_kg,
                "min_field_vm": args.field_vm,
                "window_start": args.window_start,
                "window_end": args.window_end,
                "top_k": args.top_k,
            }
        )
        _print_output(res, as_json=args.json)
        return 0

    if args.command == "rollback":
        res = orch.rollback_generation(
            target_generation=args.target_gen,
            expected_generation=args.expected_gen,
            reason_code=args.reason,
        )
        _print_output(res, as_json=args.json)
        return 0

    if args.command in {"correct-withdrawal", "correct", "withdrawal-correct", "correction"}:
        file_payload: dict[str, Any] = {}
        if args.file:
            file_payload = json.loads(Path(args.file).read_text(encoding="utf-8"))
        fingerprint = args.fingerprint or file_payload.get("withdrawal_fingerprint") or file_payload.get("fingerprint")
        tombstone_ids = list(args.tombstone_id) or list(file_payload.get("tombstone_ids", []))
        strategy = args.strategy if args.strategy != "auto" else str(file_payload.get("strategy", "auto"))
        res = orch.correct_erroneous_withdrawal(
            withdrawal_fingerprint=fingerprint,
            tombstone_ids=tombstone_ids or None,
            strategy=strategy,
            alias_pairs=file_payload.get("alias_pairs"),
            note=args.note or str(file_payload.get("note", "cli erroneous withdrawal correction")),
            verify=not args.no_verify,
        )
        _print_output(res, as_json=args.json)
        return 0

    if args.command == "eval":
        doc = json.loads(Path(args.file).read_text(encoding="utf-8"))
        res = orch.evaluate_sample_queries(queries_payload=doc.get("queries", []), k=args.k)
        _print_output(res, as_json=args.json)
        return 0

    if args.command == "serve":
        srv = create_http_server(host=args.host, port=args.port, orchestrator=orch)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
