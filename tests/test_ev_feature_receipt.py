"""Unit tests for M7 ev_feature_receipt."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ev_maint_feats.core import EvWalDatabase
from ev_maint_feats.ev_feature_receipt import FeatureReceiptService
from ev_maint_feats.ev_view_version_db.contracts import (
    ViewVersionBinding,
    compute_view_config_hash,
)
from ev_maint_feats.fleet_zscore_reducer.contracts import FleetStatsSnapshot
from ev_maint_feats.new_fleet_coldstart.contracts import ColdStartEstimate
from ev_maint_feats.service_vector_assembler.contracts import (
    FEATURE_NAMES,
    AssembledFeaturePack,
    AssembledFeatureVector,
)


def _v2_binding() -> ViewVersionBinding:
    edges = (0.0, 65.0, 75.0, 82.0, 88.0, 94.0, 100.1)
    return ViewVersionBinding(
        view_name="ev_maint_soh_view",
        version_tag="v2",
        revision=2,
        config_hash=compute_view_config_hash(
            "ev_maint_soh_view", "v2", "percentage_v2", edges, "mohm", "ratio_0_1"
        ),
        scale_mode="percentage_v2",
        soh_bin_edges=edges,
        dcir_unit="mohm",
        fast_charge_unit="ratio_0_1",
        updated_at="2026-12-05T00:00:00Z",
    )


class TestEvFeatureReceipt(unittest.TestCase):
    """Independent tests for feature lineage receipt ledger and atomic JSON export."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db = EvWalDatabase(self.tmp_dir / "receipts.db")
        self.svc = FeatureReceiptService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _sample_pack(self, empty: bool = False) -> tuple[AssembledFeaturePack, FleetStatsSnapshot, ColdStartEstimate]:
        binding = _v2_binding()
        self.svc.on_view_config_changed(binding, reason="test_sync")
        snap = FleetStatsSnapshot(
            fleet_id="FLT-CD-01",
            cutoff_ts=1764892800,
            window_start_ts=1757116800,
            included_event_count=0 if empty else 3,
            leaked_future_events=1,
            stale_expired_events=0,
            included_workorders=0,
            leaked_future_workorders=2,
            prior_workorder_rate=0.08,
            metrics={},
            vehicle_profiles=(),
        )
        cs = ColdStartEstimate(
            fleet_id="FLT-CD-01",
            view_version="v2",
            config_hash=binding.config_hash,
            coldstart_fallback_used=True,
            selected_tier="chemistry_climate_duty",
            selected_prior_id="PRI-LFP-01",
            empirical_count=0 if empty else 3,
            shrinkage_alpha=0.0 if empty else 0.23,
            blended_soh_pct=94.0,
            blended_dcir_mohm=27.0,
            blended_fast_charge_ratio=0.31,
            blended_temp_delta_c=3.4,
            blended_daily_mileage_km=145.0,
            blended_workorder_rate=0.08,
            cache_hit=False,
        )
        vectors = () if empty else (
            AssembledFeatureVector(
                fleet_id="FLT-CD-01",
                canonical_vehicle_id="vin:LVVDB21B8SC082419",
                view_version="v2",
                config_hash=binding.config_hash,
                cutoff_ts=1764892800,
                feature_names=FEATURE_NAMES,
                values=(0.95,) * 12,
                urgency_score=0.31,
                priority_tier="routine",
                coldstart_fallback_used=True,
                coldstart_tier="chemistry_climate_duty",
                vector_digest="abc123digest",
            ),
        )
        pack = AssembledFeaturePack(
            fleet_id="FLT-CD-01",
            view_version="v2",
            config_hash=binding.config_hash,
            cutoff_ts=1764892800,
            vectors=vectors,
            batch_size=len(vectors),
            max_single_batch_diff=0.0,
        )
        return pack, snap, cs

    def test_record_and_query_recent_receipts(self) -> None:
        """Persisting a feature pack creates queryable lineage receipts in SQLite WAL."""
        pack, snap, cs = self._sample_pack()
        saved = self.svc.record_feature_pack(pack, snap, cs)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].leaked_future_count, 3)
        recent = self.svc.recent_receipts(limit=10)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0].receipt_id, saved[0].receipt_id)
        self.assertTrue(recent[0].coldstart_fallback_used)

    def test_empty_pack_records_degraded_fallback_receipt(self) -> None:
        """Empty feature pack writes an auditable fleet degraded fallback receipt."""
        pack, snap, cs = self._sample_pack(empty=True)
        saved = self.svc.record_feature_pack(pack, snap, cs)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].vehicle_id, "FLEET-EMPTY-FALLBACK")
        self.assertEqual(saved[0].payload["mode"], "empty_fleet_degraded_receipt")

    def test_atomic_json_snapshot_export_leaves_no_tmp_files(self) -> None:
        """Atomic JSON export writes valid snapshot without leftover temporary files."""
        pack, snap, cs = self._sample_pack()
        self.svc.record_feature_pack(pack, snap, cs)
        out_file = self.tmp_dir / "snapshots" / "receipts_snapshot.json"
        res = self.svc.export_recent_atomic(out_file)
        self.assertTrue(out_file.is_file())
        parsed = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["receipt_count"], 1)
        self.assertEqual(parsed["active_view_version"], "v2")
        self.assertEqual(res.receipt_count, 1)
        leftover_tmps = [p for p in out_file.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftover_tmps, [])

    def test_idempotent_upsert_deduplicates_identical_lineage(self) -> None:
        """Recording identical feature lineage twice updates cleanly without duplicate rows."""
        pack, snap, cs = self._sample_pack()
        self.svc.record_feature_pack(pack, snap, cs)
        self.svc.record_feature_pack(pack, snap, cs)
        self.assertEqual(len(self.svc.recent_receipts(limit=20)), 1)

    def test_observer_tracks_view_config_hash_history(self) -> None:
        """Receipt service tracks view config_hash broadcasts via ViewConfigObserver."""
        binding = _v2_binding()
        self.svc.on_view_config_changed(binding, reason="evolve:v2")
        self.assertEqual(self.svc.active_config_hash, binding.config_hash)
        self.assertEqual(self.svc.seen_config_hashes[-1][0], "v2")

    def test_fleet_filter_scopes_recent_query(self) -> None:
        """recent_receipts(fleet_id=...) returns only receipts for the requested fleet."""
        pack, snap, cs = self._sample_pack()
        self.svc.record_feature_pack(pack, snap, cs)
        self.assertEqual(len(self.svc.recent_receipts(fleet_id="FLT-CD-01")), 1)
        self.assertEqual(len(self.svc.recent_receipts(fleet_id="FLT-OTHER")), 0)


if __name__ == "__main__":
    unittest.main()
