"""Unit tests for M4 new_fleet_coldstart."""

from __future__ import annotations

import unittest

from ev_maint_feats.ev_view_version_db.contracts import (
    ViewVersionBinding,
    compute_view_config_hash,
)
from ev_maint_feats.fleet_zscore_reducer.contracts import (
    FleetMetricStats,
    FleetStatsSnapshot,
)
from ev_maint_feats.new_fleet_coldstart import (
    FleetCohortProfile,
    NewFleetColdStartService,
    PriorIntervalConflictError,
    PriorPolicyRule,
)


def _make_snapshot(fleet_id: str, count: int, mean_soh: float = 95.0) -> FleetStatsSnapshot:
    def _stat(mean: float) -> FleetMetricStats:
        return FleetMetricStats(
            count=count,
            mean=mean,
            variance=1.0 if count > 1 else 0.0,
            stddev=1.0 if count > 1 else 0.0,
            min_val=mean,
            max_val=mean,
            zero_variance_guarded=count < 2,
        )

    return FleetStatsSnapshot(
        fleet_id=fleet_id,
        cutoff_ts=1764892800,
        window_start_ts=1757116800,
        included_event_count=count,
        leaked_future_events=0,
        stale_expired_events=0,
        included_workorders=0,
        leaked_future_workorders=0,
        prior_workorder_rate=0.05,
        metrics={
            "soh_pct": _stat(mean_soh),
            "dcir_mohm": _stat(25.0),
            "fast_charge_ratio": _stat(0.3),
            "cell_temp_delta_c": _stat(3.5),
            "daily_mileage_km": _stat(140.0),
        },
        vehicle_profiles=(),
    )


def _make_v2_binding() -> ViewVersionBinding:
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


class TestNewFleetColdStart(unittest.TestCase):
    """Independent tests for hierarchical cold-start fallback and interval conflict guards."""

    def setUp(self) -> None:
        self.priors = [
            PriorPolicyRule(
                prior_id="P-LFP-DUTY-V1",
                tier="chemistry_climate_duty",
                cohort_key="LFP|temperate_basin|urban_delivery",
                schema_version="v1",
                effective_from=1700000000,
                effective_to=1800000000,
                prior_strength=10.0,
                mean_soh=0.93,
                mean_dcir=0.028,
                mean_fast_charge=30.0,
                mean_temp_delta_c=3.6,
                mean_daily_mileage_km=145.0,
                workorder_rate=0.08,
            ),
            PriorPolicyRule(
                prior_id="P-LFP-DUTY-V2",
                tier="chemistry_climate_duty",
                cohort_key="LFP|temperate_basin|urban_delivery",
                schema_version="v2",
                effective_from=1700000000,
                effective_to=1800000000,
                prior_strength=10.0,
                mean_soh=94.0,
                mean_dcir=27.0,
                mean_fast_charge=0.31,
                mean_temp_delta_c=3.4,
                mean_daily_mileage_km=150.0,
                workorder_rate=0.09,
            ),
            PriorPolicyRule(
                prior_id="P-LFP-CLIMATE-V2",
                tier="chemistry_climate",
                cohort_key="LFP|temperate_basin",
                schema_version="v2",
                effective_from=1700000000,
                effective_to=1800000000,
                prior_strength=8.0,
                mean_soh=92.5,
                mean_dcir=29.0,
                mean_fast_charge=0.34,
                mean_temp_delta_c=3.8,
                mean_daily_mileage_km=155.0,
                workorder_rate=0.10,
            ),
        ]

    def test_overlapping_effective_intervals_rejected(self) -> None:
        """Overlapping [effective_from, effective_to) intervals raise PriorIntervalConflictError."""
        overlapping = [
            PriorPolicyRule(
                prior_id="PRI-A",
                tier="chemistry_climate",
                cohort_key="LFP|temperate_basin",
                schema_version="v2",
                effective_from=1700000000,
                effective_to=1750000000,
                prior_strength=10.0,
                mean_soh=93.0,
                mean_dcir=28.0,
                mean_fast_charge=0.32,
                mean_temp_delta_c=3.5,
                mean_daily_mileage_km=140.0,
                workorder_rate=0.09,
            ),
            PriorPolicyRule(
                prior_id="PRI-B",
                tier="chemistry_climate",
                cohort_key="LFP|temperate_basin",
                schema_version="v2",
                effective_from=1740000000,
                effective_to=1780000000,
                prior_strength=10.0,
                mean_soh=94.0,
                mean_dcir=27.0,
                mean_fast_charge=0.30,
                mean_temp_delta_c=3.3,
                mean_daily_mileage_km=145.0,
                workorder_rate=0.08,
            ),
        ]
        with self.assertRaises(PriorIntervalConflictError):
            NewFleetColdStartService(priors=overlapping)

        conflicts = NewFleetColdStartService.inspect_conflicts(overlapping)
        self.assertEqual(len(conflicts), 1)
        self.assertIn("PRI-A<>PRI-B", conflicts[0])

    def test_adjacent_half_open_intervals_allowed(self) -> None:
        """Adjacent [t0, t1) and [t1, t2) intervals do not conflict."""
        adjacent = [
            PriorPolicyRule("P1", "global_ev_prior", "GLOBAL", "v2", 1000, 2000, 8.0, 91.0, 34.0, 0.38, 4.5, 160.0, 0.12),
            PriorPolicyRule("P2", "global_ev_prior", "GLOBAL", "v2", 2000, 3000, 8.0, 92.0, 33.0, 0.36, 4.4, 165.0, 0.11),
        ]
        svc = NewFleetColdStartService(priors=adjacent)
        self.assertEqual(svc.register_priors(adjacent), 2)

    def test_view_version_change_invalidates_prior_cache(self) -> None:
        """View config_hash evolution clears cached v1 priors and resolves v2 priors."""
        svc = NewFleetColdStartService(priors=self.priors, min_samples_for_empirical=15)
        snap = _make_snapshot("FLT-NEW", count=2, mean_soh=96.0)
        profile = FleetCohortProfile("FLT-NEW", "LFP", "temperate_basin", "urban_delivery")

        est_v1 = svc.estimate_fleet_baseline(snap, profile)
        self.assertFalse(est_v1.cache_hit)
        self.assertEqual(est_v1.selected_prior_id, "P-LFP-DUTY-V1")

        est_v1_cached = svc.estimate_fleet_baseline(snap, profile)
        self.assertTrue(est_v1_cached.cache_hit)

        v2_binding = _make_v2_binding()
        svc.on_view_config_changed(v2_binding, reason="evolve:v2")
        self.assertEqual(svc.invalidated_cache_entries, 1)
        self.assertEqual(svc.active_config_hash, v2_binding.config_hash)

        est_v2 = svc.estimate_fleet_baseline(snap, profile)
        self.assertFalse(est_v2.cache_hit)
        self.assertEqual(est_v2.selected_prior_id, "P-LFP-DUTY-V2")
        self.assertEqual(est_v2.view_version, "v2")

    def test_hierarchical_fallback_to_chemistry_climate_and_global(self) -> None:
        """Unknown duty cycle falls back to chemistry_climate; unknown chemistry falls back to global."""
        svc = NewFleetColdStartService(
            priors=self.priors,
            min_samples_for_empirical=15,
            initial_binding=_make_v2_binding(),
        )
        snap = _make_snapshot("FLT-FALLBACK", count=0)

        p_mid = FleetCohortProfile("FLT-FALLBACK", "LFP", "temperate_basin", "mining_heavy")
        est_mid = svc.estimate_fleet_baseline(snap, p_mid)
        self.assertTrue(est_mid.coldstart_fallback_used)
        self.assertEqual(est_mid.selected_tier, "chemistry_climate")
        self.assertEqual(est_mid.shrinkage_alpha, 0.0)

        p_global = FleetCohortProfile("FLT-FALLBACK-2", "SOLID_STATE", "arctic", "airport_shuttle")
        est_global = svc.estimate_fleet_baseline(_make_snapshot("FLT-FALLBACK-2", count=0), p_global)
        self.assertEqual(est_global.selected_tier, "global_ev_prior")

    def test_mature_fleet_bypasses_coldstart_shrinkage(self) -> None:
        """Fleet meeting min_samples_for_empirical uses direct empirical baseline."""
        svc = NewFleetColdStartService(
            priors=self.priors,
            min_samples_for_empirical=10,
            initial_binding=_make_v2_binding(),
        )
        snap = _make_snapshot("FLT-MATURE", count=18, mean_soh=87.4)
        est = svc.estimate_fleet_baseline(snap)
        self.assertFalse(est.coldstart_fallback_used)
        self.assertEqual(est.selected_tier, "fleet_empirical")
        self.assertEqual(est.shrinkage_alpha, 1.0)
        self.assertAlmostEqual(est.blended_soh_pct, 87.4, places=4)

    def test_shrinkage_blend_math_accuracy(self) -> None:
        """Cold-start shrinkage computes exact n/(n+k) weighted average."""
        svc = NewFleetColdStartService(
            priors=self.priors,
            min_samples_for_empirical=15,
            initial_binding=_make_v2_binding(),
        )
        # n=5, prior_strength=10 => alpha = 5/15 = 1/3; emp=97.0, prior=94.0 => 95.0
        snap = _make_snapshot("FLT-BLEND", count=5, mean_soh=97.0)
        profile = FleetCohortProfile("FLT-BLEND", "LFP", "temperate_basin", "urban_delivery")
        est = svc.estimate_fleet_baseline(snap, profile)
        self.assertAlmostEqual(est.shrinkage_alpha, 1.0 / 3.0, places=5)
        self.assertAlmostEqual(est.blended_soh_pct, 95.0, places=4)


if __name__ == "__main__":
    unittest.main()
