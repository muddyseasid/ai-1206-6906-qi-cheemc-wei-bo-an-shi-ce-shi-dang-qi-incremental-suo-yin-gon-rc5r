"""Unit tests for chamber_gen_vault module."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from anechoic_lab_index.band_shield_bitmap import BandShieldBitmapService
from anechoic_lab_index.chamber_gen_vault import ChamberGenVaultService
from anechoic_lab_index.chamber_slot_search import ChamberSearchQuery, ChamberSlotSearchService
from anechoic_lab_index.emc_publish_ledger import EmcPublishLedgerService
from anechoic_lab_index.wal_store import SQLiteWalStore, StaleGenerationError


class TestChamberGenVault(unittest.TestCase):
    def _build_vault(self, tmp_dir: str):
        wal = SQLiteWalStore(Path(tmp_dir) / "vault.sqlite")
        bitmap = BandShieldBitmapService()
        search = ChamberSlotSearchService(bitmap_service=bitmap)
        ledger = EmcPublishLedgerService(wal_store=wal)
        vault = ChamberGenVaultService(
            wal_store=wal,
            bitmap_service=bitmap,
            search_service=search,
            ledger_service=ledger,
        )
        return wal, bitmap, search, ledger, vault

    def test_commit_generation_advances_pointer_and_tx_seq(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, ledger, vault = self._build_vault(tmp)
            c1 = vault.commit_generation(
                expected_generation=0,
                chambers_payload=[{"chamber_id": "ALSE-10M-A1", "bands": ["B01_HF_26_80M"]}],
                note="gen 1",
            )
            self.assertEqual(c1.generation, 1)
            self.assertEqual(c1.tx_seq, 1)
            self.assertEqual(vault.current_view().active_generation, 1)
            self.assertEqual(len(ledger.list_receipts()), 1)

    def test_stale_generation_commit_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, _, vault = self._build_vault(tmp)
            vault.commit_generation(
                expected_generation=0,
                chambers_payload=[{"chamber_id": "ALSE-10M-A1"}],
                note="gen 1",
            )
            vault.commit_generation(
                expected_generation=1,
                chambers_payload=[{"chamber_id": "ALSE-10M-A1"}, {"chamber_id": "ALSE-10M-EV2"}],
                note="gen 2",
            )
            with self.assertRaises(StaleGenerationError) as ctx:
                vault.commit_generation(
                    expected_generation=1,
                    chambers_payload=[{"chamber_id": "STALE-OVERWRITE"}],
                    note="stale write",
                )
            self.assertEqual(ctx.exception.code, "STALE_GENERATION")
            self.assertEqual(ctx.exception.expected, 1)
            self.assertEqual(ctx.exception.actual, 2)
            self.assertEqual(vault.current_view().active_generation, 2)

    def test_rollback_restores_snapshot_and_records_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, ledger, vault = self._build_vault(tmp)
            vault.commit_generation(
                expected_generation=0,
                chambers_payload=[{"chamber_id": "ALSE-10M-A1"}],
                note="gen 1 stable",
            )
            vault.commit_generation(
                expected_generation=1,
                chambers_payload=[{"chamber_id": "ALSE-10M-A1"}, {"chamber_id": "FAULTY-CH"}],
                tombstones_payload=[{"tombstone_id": "TS-1", "chamber_id": "FAULTY-CH"}],
                note="gen 2 faulted",
            )
            rb = vault.rollback_to_generation(expected_generation=2, target_generation=1)
            self.assertEqual(rb.restored_generation, 1)
            self.assertEqual(rb.previous_generation, 2)
            self.assertEqual(len(rb.chambers), 1)
            self.assertEqual(vault.current_view().active_generation, 1)
            self.assertEqual(ledger.list_receipts()[-1].action, "ROLLBACK")

    def test_config_hash_broadcast_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, bitmap, search, ledger, vault = self._build_vault(tmp)
            c1 = vault.commit_generation(
                expected_generation=0,
                chambers_payload=[
                    {
                        "chamber_id": "ALSE-10M-A1",
                        "bands": ["B01_HF_26_80M"],
                        "slots": [[600, 720]],
                    }
                ],
                note="gen 1",
            )
            seg = bitmap.build_segment_from_dicts(
                records=[{"chamber_id": "ALSE-10M-A1", "bands": ["B01_HF_26_80M"], "slots": [[600, 720]]}],
                generation=1,
                config_hash=c1.config_hash,
            )
            search.search(seg, ChamberSearchQuery(query_id="Q1", required_bands=("B01_HF_26_80M",)))
            ledger.summarize(c1.config_hash)

            self.assertGreaterEqual(bitmap.cache_size, 1)
            self.assertGreaterEqual(search.cache_size, 1)
            self.assertGreaterEqual(ledger.cache_size, 1)

            broadcast = vault.update_policy_and_broadcast({"rrf_k": 45})
            self.assertNotEqual(broadcast.old_config_hash, broadcast.new_config_hash)
            self.assertEqual(bitmap.cache_size, 0)
            self.assertEqual(search.cache_size, 0)
            self.assertEqual(ledger.cache_size, 0)
            self.assertGreaterEqual(broadcast.bitmap_cleared, 1)
            self.assertGreaterEqual(broadcast.search_cleared, 1)
            self.assertGreaterEqual(broadcast.ledger_cleared, 1)

    def test_rollback_missing_target_raises_key_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, _, vault = self._build_vault(tmp)
            vault.commit_generation(expected_generation=0, chambers_payload=[{"chamber_id": "C1"}])
            with self.assertRaises(KeyError):
                vault.rollback_to_generation(expected_generation=1, target_generation=99)

    def test_stage_dag_validation_detects_cycles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, _, vault = self._build_vault(tmp)
            ok, cycle = vault.validate_stage_dag(
                {
                    "delta": [],
                    "bitmap": ["delta"],
                    "search": ["bitmap"],
                    "ledger": ["search"],
                }
            )
            self.assertTrue(ok)
            self.assertEqual(cycle, [])

            ok_bad, bad_cycle = vault.validate_stage_dag(
                {
                    "bitmap": ["search"],
                    "search": ["ledger"],
                    "ledger": ["bitmap"],
                }
            )
            self.assertFalse(ok_bad)
            self.assertGreaterEqual(len(bad_cycle), 3)


if __name__ == "__main__":
    unittest.main()
