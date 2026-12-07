"""Unit tests for M5 service_vector_assembler."""

from __future__ import annotations

import unittest

from ev_maint_feats.ev_view_version_db.contracts import (
    ViewVersionBinding,
    compute_view_config_hash,
)
from ev_maint_feats.fleet_zscore_reducer.contracts import (
    FleetMetricStats,
    FleetStatsSnapshot,
    VehicleZScoreProfile,
)
from ev_maint_feats.new_fleet_coldstart.contracts import ColdStartEstimate
from ev_maint_feats.service_vector_assembler import (
    FEATURE_NAMES,
    VectorAssemblerService,
    VehicleFeatureInput,
)
from ev_maint_feats.soh_schema_adapter.contracts import AdaptedSohRecord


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


def _sample_item(vid: str, soh: float, dcir: float, wo_sev: float, ts: int = 1764800000) -> VehicleFeatureInput:
    binding = _v2_binding()
    rec = AdaptedSohRecord(
        seq_id=f"SEQ-{vid}",
        canonical_vehicle_id=vid,
        fleet_id="FLT-01",
        source_vendor="CATL-G3",
        event_ts=ts,
        source_schema_version="v2",
        target_view_version="v2",
        config_hash=binding.config_hash,
        soh_value=soh,
        soh_pct_canonical=soh,
        soh_bin_idx=3 if soh < 88.0 else 4,
        dcir_value=dcir,
        dcir_mohm_canonical=dcir,
        fast_charge_value=0.55,
        fast_charge_ratio_canonical=0.55,
        cell_temp_delta_c=5.0,
        cell_imbalance_mv=16.0,
        odometer_km=80000.0,
        daily_mileage_km=210.0,
        ambient_temp_c=24.0,
        rescaled_from_legacy=False,
    )
    zp = VehicleZScoreProfile(
        canonical_vehicle_id=vid,
        fleet_id="FLT-01",
        latest_event_ts=ts,
        sample_count=3,
        soh_pct=soh,
        dcir_mohm=dcir,
        fast_charge_ratio=0.55,
        cell_temp_delta_c=5.0,
        daily_mileage_km=210.0,
        soh_zscore=(soh - 89.0) / 4.0,
        dcir_zscore=(dcir - 34.0) / 6.0,
        fast_charge_zscore=0.2,
        temp_delta_zscore=0.1,
        mileage_zscore=0.3,
        prior_workorder_count=1 if wo_sev > 0 else 0,
        prior_workorder_severity_sum=wo_sev,
    )
    stat = FleetMetricStats(10, 89.0, 16.0, 4.0, 80.0, 96.0, False)
    snap = FleetStatsSnapshot(
        fleet_id="FLT-01",
        cutoff_ts=1764892800,
        window_start_ts=1757116800,
        included_event_count=10,
        leaked_future_events=0,
        stale_expired_events=0,
        included_workorders=1,
        leaked_future_workorders=0,
        prior_workorder_rate=0.1,
        metrics={"soh_pct": stat},
        vehicle_profiles=(zp,),
    )
    cs = ColdStartEstimate(
        fleet_id="FLT-01",
        view_version="v2",
        config_hash=binding.config_hash,
        coldstart_fallback_used=True,
        selected_tier="chemistry_climate_duty",
        selected_prior_id="PRI-01",
        empirical_count=10,
        shrinkage_alpha=0.5,
        blended_soh_pct=90.0,
        blended_dcir_mohm=33.0,
        blended_fast_charge_ratio=0.45,
        blended_temp_delta_c=4.5,
        blended_daily_mileage_km=190.0,
        blended_workorder_rate=0.12,
        cache_hit=False,
    )
    return VehicleFeatureInput(rec, zp, cs, snap, binding)


class TestServiceVectorAssembler(unittest.TestCase):
    """Independent tests for 12-dim feature vector assembly and batch=1/N equivalence."""

    def setUp(self) -> None:
        self.svc = VectorAssemblerService(equivalence_tolerance=1e-6)

    def test_batch1_vs_batchN_numerical_equivalence(self) -> None:
        """Assembling batch=1 vs batch=N yields numerical difference < 1e-6."""
        items = [
            _sample_item("vin:V003", soh=81.2, dcir=48.5, wo_sev=0.9),
            _sample_item("vin:V001", soh=95.4, dcir=24.1, wo_sev=0.0),
            _sample_item("vin:V002", soh=88.0, dcir=33.2, wo_sev=0.4),
            _sample_item("vin:V004", soh=76.5, dcir=54.0, wo_sev=1.0),
        ]
        singles = {it.zscore_profile.canonical_vehicle_id: self.svc.assemble_single(it) for it in items}
        batched = self.svc.assemble_batch(items, verify_parity=True)
        self.assertEqual(len(batched), 4)
        for b_vec in batched:
            s_vec = singles[b_vec.canonical_vehicle_id]
            for a, b in zip(s_vec.values, b_vec.values):
                self.assertLess(abs(a - b), 1e-6)
            self.assertLess(abs(s_vec.urgency_score - b_vec.urgency_score), 1e-6)
            self.assertEqual(s_vec.vector_digest, b_vec.vector_digest)

    def test_feature_dimension_and_names_contract(self) -> None:
        """Assembled vector matches fixed 12-dimension schema."""
        vec = self.svc.assemble_single(_sample_item("vin:V001", soh=92.0, dcir=28.0, wo_sev=0.0))
        self.assertEqual(len(vec.values), 12)
        self.assertEqual(vec.feature_names, FEATURE_NAMES)

    def test_urgency_monotonicity_healthy_vs_degraded(self) -> None:
        """Degraded battery (low SOH, high DCIR, prior workorder) scores higher urgency."""
        healthy = self.svc.assemble_single(_sample_item("vin:GOOD", soh=96.0, dcir=22.0, wo_sev=0.0))
        degraded = self.svc.assemble_single(_sample_item("vin:BAD", soh=72.0, dcir=62.0, wo_sev=0.95))
        self.assertGreater(degraded.urgency_score, healthy.urgency_score)
        self.assertIn(degraded.priority_tier, {"elevated", "critical"})

    def test_batch_sorting_is_order_invariant(self) -> None:
        """Reversing input items produces identical sorted batch output."""
        items = [
            _sample_item("vin:B", soh=88.0, dcir=35.0, wo_sev=0.2),
            _sample_item("vin:A", soh=92.0, dcir=28.0, wo_sev=0.0),
        ]
        b1 = self.svc.assemble_batch(items)
        b2 = self.svc.assemble_batch(list(reversed(items)))
        self.assertEqual(b1, b2)

    def test_assemble_fleet_pack_picks_latest_event_per_vehicle(self) -> None:
        """Fleet pack selects latest event <= cutoff_ts for each vehicle."""
        item = _sample_item("vin:V1", soh=91.0, dcir=29.0, wo_sev=0.0, ts=1764800000)
        older = AdaptedSohRecord(
            **{**item.adapted_record.__dict__, "seq_id": "OLD", "event_ts": 1764700000, "soh_pct_canonical": 93.0}
        )
        future = AdaptedSohRecord(
            **{**item.adapted_record.__dict__, "seq_id": "FUT", "event_ts": 1764999999, "soh_pct_canonical": 50.0}
        )
        pack = self.svc.assemble_fleet_pack(
            adapted_records=[older, item.adapted_record, future],
            fleet_snapshot=item.fleet_snapshot,
            coldstart_estimate=item.coldstart_estimate,
            view_binding=item.view_binding,
        )
        self.assertEqual(pack.batch_size, 1)
        self.assertAlmostEqual(pack.vectors[0].values[0], 0.91, places=4)
        self.assertLess(pack.max_single_batch_diff, 1e-6)

    def test_empty_fleet_pack_returns_zero_vectors(self) -> None:
        """Empty vehicle profiles assemble cleanly with batch_size=0."""
        item = _sample_item("vin:V1", soh=91.0, dcir=29.0, wo_sev=0.0)
        empty_snap = FleetStatsSnapshot(
            fleet_id="FLT-01",
            cutoff_ts=1764892800,
            window_start_ts=1757116800,
            included_event_count=0,
            leaked_future_events=0,
            stale_expired_events=0,
            included_workorders=0,
            leaked_future_workorders=0,
            prior_workorder_rate=0.0,
            metrics={},
            vehicle_profiles=(),
        )
        pack = self.svc.assemble_fleet_pack([], empty_snap, item.coldstart_estimate, item.view_binding)
        self.assertEqual(pack.batch_size, 0)
        self.assertEqual(pack.vectors, ())


if __name__ == "__main__":
    unittest.main()
