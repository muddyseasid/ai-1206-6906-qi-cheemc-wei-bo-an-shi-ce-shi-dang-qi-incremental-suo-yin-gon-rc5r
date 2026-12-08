"""SQLite WAL persistence layer with BEGIN IMMEDIATE optimistic generation locking."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class StaleGenerationError(RuntimeError):
    """Raised when a generation commit or rollback specifies an outdated expected generation."""

    def __init__(self, expected: int, actual: int, message: str = "") -> None:
        self.code = "STALE_GENERATION"
        self.expected = expected
        self.actual = actual
        detail = message or f"expected generation {expected}, active generation is {actual}"
        super().__init__(detail)


@dataclass(frozen=True)
class WalGenerationState:
    active_generation: int
    config_hash: str
    tx_seq: int
    updated_at: str
    status: str


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SQLiteWalStore:
    """Thread-safe SQLite WAL store supporting optimistic generation transactions."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS generation_pointer (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    active_generation INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    tx_seq INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    status TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS generation_snapshots (
                    generation INTEGER PRIMARY KEY,
                    config_hash TEXT NOT NULL,
                    tx_seq INTEGER NOT NULL,
                    chambers_json TEXT NOT NULL,
                    tombstones_json TEXT NOT NULL,
                    note TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    alias_map_json TEXT NOT NULL DEFAULT '{}',
                    delta_events_json TEXT NOT NULL DEFAULT '[]',
                    lineage_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            # Forward-compatible lineage columns (added once; fresh tables already omit them
            # and the ALTER below upgrades databases created by earlier snapshots).
            for column, ddl in (
                ("alias_map_json", "ALTER TABLE generation_snapshots ADD COLUMN alias_map_json TEXT NOT NULL DEFAULT '{}'"),
                ("delta_events_json", "ALTER TABLE generation_snapshots ADD COLUMN delta_events_json TEXT NOT NULL DEFAULT '[]'"),
                ("lineage_json", "ALTER TABLE generation_snapshots ADD COLUMN lineage_json TEXT NOT NULL DEFAULT '{}'"),
            ):
                try:
                    conn.execute(ddl)
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc).lower():
                        raise
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS delta_dedup_log (
                    event_id TEXT PRIMARY KEY,
                    payload_digest TEXT NOT NULL,
                    chamber_id TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS publish_ledger (
                    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
                    receipt_id TEXT NOT NULL UNIQUE,
                    action TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    chamber_ids_json TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            row = conn.execute(
                "SELECT active_generation FROM generation_pointer WHERE singleton_id = 1"
            ).fetchone()
            if row is None:
                now = utc_now_iso()
                conn.execute(
                    """
                    INSERT INTO generation_pointer (
                        singleton_id, active_generation, config_hash, tx_seq, updated_at, status
                    ) VALUES (1, 0, 'bootstrap', 0, ?, 'INITIALIZED')
                    """,
                    (now,),
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_pointer(self) -> WalGenerationState:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT active_generation, config_hash, tx_seq, updated_at, status
                FROM generation_pointer
                WHERE singleton_id = 1
                """
            ).fetchone()
            assert row is not None
            return WalGenerationState(
                active_generation=int(row["active_generation"]),
                config_hash=str(row["config_hash"]),
                tx_seq=int(row["tx_seq"]),
                updated_at=str(row["updated_at"]),
                status=str(row["status"]),
            )
        finally:
            conn.close()

    def peek_next_generation(self) -> int:
        """Return the next monotonic generation id without writing (max history + 1)."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT COALESCE(MAX(generation), 0) AS next_gen FROM generation_snapshots"
            ).fetchone()
            return int(row["next_gen"]) + 1 if row is not None else 1
        finally:
            conn.close()

    def generation_exists(self, generation: int) -> bool:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT 1 AS hit FROM generation_snapshots WHERE generation = ?",
                (generation,),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def get_dedup_digest(self, event_id: str) -> str | None:
        """Return the persisted payload digest for an increment event id, or None."""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT payload_digest FROM delta_dedup_log WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            return str(row["payload_digest"]) if row is not None else None
        finally:
            conn.close()

    def put_dedup_event(self, event_id: str, payload_digest: str, chamber_id: str) -> str:
        """Record an applied increment idempotently and return the digest stored on record.

        Uses INSERT OR IGNORE so a restart/retry racing the same event keeps the first
        recorded payload; callers compare the returned digest to detect same-id/different
        content isolation cases.
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT OR IGNORE INTO delta_dedup_log (event_id, payload_digest, chamber_id, recorded_at)
                VALUES (?, ?, ?, ?)
                """,
                (event_id, payload_digest, chamber_id, utc_now_iso()),
            )
            row = conn.execute(
                "SELECT payload_digest FROM delta_dedup_log WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            conn.execute("COMMIT")
            return str(row["payload_digest"]) if row is not None else payload_digest
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def list_dedup_events(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT event_id, payload_digest, chamber_id, recorded_at
                FROM delta_dedup_log
                ORDER BY recorded_at ASC, event_id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def commit_snapshot_if_expected(
        self,
        expected_generation: int,
        new_generation: int,
        config_hash: str,
        chambers_payload: list[dict[str, Any]],
        tombstones_payload: list[dict[str, Any]],
        note: str = "",
        alias_map: dict[str, str] | None = None,
        delta_events: list[dict[str, Any]] | None = None,
        lineage: dict[str, Any] | None = None,
    ) -> WalGenerationState:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT active_generation, tx_seq FROM generation_pointer WHERE singleton_id = 1"
            ).fetchone()
            assert row is not None
            actual_gen = int(row["active_generation"])
            if actual_gen != expected_generation:
                conn.execute("ROLLBACK")
                raise StaleGenerationError(expected=expected_generation, actual=actual_gen)
            if self.generation_exists(new_generation):
                conn.execute("ROLLBACK")
                raise RuntimeError(
                    f"GENERATION_ALREADY_EXISTS:{new_generation}; historical generations are immutable"
                )
            next_seq = int(row["tx_seq"]) + 1
            now = utc_now_iso()
            # Plain INSERT (never INSERT OR REPLACE): a re-publish after rollback must allocate
            # a fresh monotonic generation instead of overwriting a historical snapshot.
            conn.execute(
                """
                INSERT INTO generation_snapshots (
                    generation, config_hash, tx_seq, chambers_json, tombstones_json, note, created_at,
                    alias_map_json, delta_events_json, lineage_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_generation,
                    config_hash,
                    next_seq,
                    json.dumps(chambers_payload, ensure_ascii=False, sort_keys=True),
                    json.dumps(tombstones_payload, ensure_ascii=False, sort_keys=True),
                    note,
                    now,
                    json.dumps(alias_map or {}, ensure_ascii=False, sort_keys=True),
                    json.dumps(delta_events or [], ensure_ascii=False, sort_keys=True),
                    json.dumps(lineage or {}, ensure_ascii=False, sort_keys=True),
                ),
            )
            conn.execute(
                """
                UPDATE generation_pointer
                SET active_generation = ?, config_hash = ?, tx_seq = ?, updated_at = ?, status = 'ACTIVE'
                WHERE singleton_id = 1
                """,
                (new_generation, config_hash, next_seq, now),
            )
            conn.execute("COMMIT")
            return WalGenerationState(
                active_generation=new_generation,
                config_hash=config_hash,
                tx_seq=next_seq,
                updated_at=now,
                status="ACTIVE",
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def rollback_if_expected(
        self,
        expected_generation: int,
        target_generation: int,
        new_config_hash: str | None = None,
    ) -> tuple[WalGenerationState, dict[str, Any]]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            ptr = conn.execute(
                "SELECT active_generation, tx_seq FROM generation_pointer WHERE singleton_id = 1"
            ).fetchone()
            assert ptr is not None
            actual_gen = int(ptr["active_generation"])
            if actual_gen != expected_generation:
                conn.execute("ROLLBACK")
                raise StaleGenerationError(expected=expected_generation, actual=actual_gen)
            snap = conn.execute(
                """
                SELECT generation, config_hash, chambers_json, tombstones_json, note, created_at,
                       alias_map_json, delta_events_json, lineage_json
                FROM generation_snapshots
                WHERE generation = ?
                """,
                (target_generation,),
            ).fetchone()
            if snap is None:
                conn.execute("ROLLBACK")
                raise KeyError(f"ROLLBACK_TARGET_NOT_FOUND:{target_generation}")
            next_seq = int(ptr["tx_seq"]) + 1
            now = utc_now_iso()
            effective_hash = new_config_hash or str(snap["config_hash"])
            conn.execute(
                """
                UPDATE generation_pointer
                SET active_generation = ?, config_hash = ?, tx_seq = ?, updated_at = ?, status = 'ROLLED_BACK'
                WHERE singleton_id = 1
                """,
                (target_generation, effective_hash, next_seq, now),
            )
            conn.execute("COMMIT")
            state = WalGenerationState(
                active_generation=target_generation,
                config_hash=effective_hash,
                tx_seq=next_seq,
                updated_at=now,
                status="ROLLED_BACK",
            )
            payload = {
                "generation": int(snap["generation"]),
                "config_hash": effective_hash,
                "chambers": json.loads(str(snap["chambers_json"])),
                "tombstones": json.loads(str(snap["tombstones_json"])),
                "note": str(snap["note"]),
                "created_at": str(snap["created_at"]),
                "alias_map": json.loads(str(snap["alias_map_json"] or "{}")),
                "delta_events": json.loads(str(snap["delta_events_json"] or "[]")),
                "lineage": json.loads(str(snap["lineage_json"] or "{}")),
            }
            return state, payload
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def load_snapshot(self, generation: int) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            snap = conn.execute(
                """
                SELECT generation, config_hash, tx_seq, chambers_json, tombstones_json, note, created_at,
                       alias_map_json, delta_events_json, lineage_json
                FROM generation_snapshots
                WHERE generation = ?
                """,
                (generation,),
            ).fetchone()
            if snap is None:
                return None
            return {
                "generation": int(snap["generation"]),
                "config_hash": str(snap["config_hash"]),
                "tx_seq": int(snap["tx_seq"]),
                "chambers": json.loads(str(snap["chambers_json"])),
                "tombstones": json.loads(str(snap["tombstones_json"])),
                "note": str(snap["note"]),
                "created_at": str(snap["created_at"]),
                "alias_map": json.loads(str(snap["alias_map_json"] or "{}")),
                "delta_events": json.loads(str(snap["delta_events_json"] or "[]")),
                "lineage": json.loads(str(snap["lineage_json"] or "{}")),
            }
        finally:
            conn.close()

    def list_generations(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT generation, config_hash, tx_seq, note, created_at
                FROM generation_snapshots
                ORDER BY generation ASC
                """
            ).fetchall()
            return [
                {
                    "generation": int(r["generation"]),
                    "config_hash": str(r["config_hash"]),
                    "tx_seq": int(r["tx_seq"]),
                    "note": str(r["note"]),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]
        finally:
            conn.close()

    def record_ledger_entry(
        self,
        receipt_id: str,
        action: str,
        generation: int,
        config_hash: str,
        chamber_ids: list[str],
        reason_code: str,
        detail: dict[str, Any],
        created_at: str,
    ) -> int:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO publish_ledger (
                    receipt_id, action, generation, config_hash, chamber_ids_json, reason_code, detail_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    action,
                    generation,
                    config_hash,
                    json.dumps(chamber_ids, ensure_ascii=False),
                    reason_code,
                    json.dumps(detail, ensure_ascii=False, sort_keys=True),
                    created_at,
                ),
            )
            row = conn.execute("SELECT last_insert_rowid() AS seq").fetchone()
            conn.execute("COMMIT")
            return int(row["seq"]) if row is not None else 0
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def fetch_ledger_entries(self, limit: int = 100) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT seq_no, receipt_id, action, generation, config_hash, chamber_ids_json, reason_code, detail_json, created_at
                FROM publish_ledger
                ORDER BY seq_no ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [
                {
                    "seq_no": int(r["seq_no"]),
                    "receipt_id": str(r["receipt_id"]),
                    "action": str(r["action"]),
                    "generation": int(r["generation"]),
                    "config_hash": str(r["config_hash"]),
                    "chamber_ids": json.loads(str(r["chamber_ids_json"])),
                    "reason_code": str(r["reason_code"]),
                    "detail": json.loads(str(r["detail_json"])),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]
        finally:
            conn.close()
