"""Unit tests for emc_publish_ledger module."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from anechoic_lab_index.emc_publish_ledger import EmcPublishLedgerService
from anechoic_lab_index.wal_store import SQLiteWalStore


class TestEmcPublishLedger(unittest.TestCase):
    def test_append_and_list_receipts_in_memory(self) -> None:
        ledger = EmcPublishLedgerService()
        r1 = ledger.append_receipt("PUBLISH", 1, "cfg-1", ["ALSE-10M-A1"], "DELTA_PUBLISHED")
        r2 = ledger.append_receipt("REVOKE_PA_FAULT", 2, "cfg-2", ["ALSE-10M-A1"], "AMP_PA_FAULT")
        listed = ledger.list_receipts()
        self.assertEqual(len(listed), 2)
        self.assertEqual(listed[0].seq_no, 1)
        self.assertEqual(listed[1].seq_no, 2)
        self.assertEqual(r1.action, "PUBLISH")
        self.assertEqual(r2.reason_code, "AMP_PA_FAULT")

    def test_wal_backed_ledger_persists_across_instances(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ledger.sqlite"
            wal_a = SQLiteWalStore(db)
            ledger_a = EmcPublishLedgerService(wal_store=wal_a)
            ledger_a.append_receipt("PUBLISH", 1, "cfg-a", ["C1", "C2"], "OK")

            wal_b = SQLiteWalStore(db)
            ledger_b = EmcPublishLedgerService(wal_store=wal_b)
            receipts = ledger_b.list_receipts()
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0].chamber_ids, ("C1", "C2"))

    def test_atomic_os_replace_export_creates_valid_json_without_leftover_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = EmcPublishLedgerService()
            ledger.append_receipt("PUBLISH", 1, "cfg-x", ["ALSE-10M-EV2"], "OK")
            ledger.append_receipt("ROLLBACK", 1, "cfg-y", ["ALSE-10M-EV2"], "PA_RECOVERED")

            target = Path(tmp) / "exports" / "ledger_out.json"
            report = ledger.export_snapshot_json(target)
            self.assertTrue(report.atomic_replaced)
            self.assertEqual(report.status, "EXPORTED_OK")
            self.assertEqual(report.receipt_count, 2)
            self.assertTrue(target.is_file())

            loaded = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(loaded["receipt_count"], 2)
            leftover_tmps = list(target.parent.glob("*.tmp"))
            self.assertEqual(leftover_tmps, [])

    def test_export_io_error_handled_gracefully_with_blocker_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker_file = Path(tmp) / "not_a_directory"
            blocker_file.write_text("blocker", encoding="utf-8")
            ledger = EmcPublishLedgerService()
            ledger.append_receipt("PUBLISH", 1, "cfg-err", ["C1"], "OK")

            report = ledger.export_snapshot_json(blocker_file / "nested_ledger.json")
            self.assertFalse(report.atomic_replaced)
            self.assertEqual(report.status, "EXPORT_IO_ERROR")
            self.assertTrue(bool(report.error))

    def test_summary_cache_hit_and_config_hash_invalidation(self) -> None:
        ledger = EmcPublishLedgerService()
        ledger.append_receipt("PUBLISH", 1, "cfg-1", ["C1"], "OK")
        s1 = ledger.summarize("cfg-1")
        s2 = ledger.summarize("cfg-1")
        self.assertFalse(s1.cache_hit)
        self.assertTrue(s2.cache_hit)
        self.assertEqual(s1.total_receipts, 1)

        cleared = ledger.invalidate_for_config("cfg-2")
        self.assertEqual(cleared, 1)
        s3 = ledger.summarize("cfg-2")
        self.assertFalse(s3.cache_hit)

    def test_unsupported_action_raises_value_error(self) -> None:
        ledger = EmcPublishLedgerService()
        with self.assertRaises(ValueError):
            ledger.append_receipt("DROP_TABLE", 1, "cfg-1", ["C1"], "BAD")


if __name__ == "__main__":
    unittest.main()
