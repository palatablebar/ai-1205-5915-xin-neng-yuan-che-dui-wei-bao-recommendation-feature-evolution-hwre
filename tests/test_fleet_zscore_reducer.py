"""Unit tests for M3 fleet_zscore_reducer."""

from __future__ import annotations

import unittest

from ev_maint_feats.fleet_zscore_reducer import (
    FleetZScoreReducerService,
    MaintWorkOrder,
    WelfordAccumulator,
)
from ev_maint_feats.fleet_zscore_reducer.zscore_welford import welford_update
from ev_maint_feats.soh_schema_adapter.contracts import AdaptedSohRecord


def _make_adapted(
    seq_id: str,
    vehicle_id: str,
    event_ts: int,
    soh_pct: float = 90.0,
    dcir_mohm: float = 32.0,
    fast_charge: float = 0.4,
    temp_delta: float = 4.5,
    mileage: float = 180.0,
    fleet_id: str = "FLT-01",
) -> AdaptedSohRecord:
    return AdaptedSohRecord(
        seq_id=seq_id,
        canonical_vehicle_id=vehicle_id,
        fleet_id=fleet_id,
        source_vendor="CATL-G3",
        event_ts=event_ts,
        source_schema_version="v2",
        target_view_version="v2",
        config_hash="hash-v2",
        soh_value=soh_pct,
        soh_pct_canonical=soh_pct,
        soh_bin_idx=4,
        dcir_value=dcir_mohm,
        dcir_mohm_canonical=dcir_mohm,
        fast_charge_value=fast_charge,
        fast_charge_ratio_canonical=fast_charge,
        cell_temp_delta_c=temp_delta,
        cell_imbalance_mv=12.0,
        odometer_km=50000.0,
        daily_mileage_km=mileage,
        ambient_temp_c=20.0,
        rescaled_from_legacy=False,
    )


class TestFleetZScoreReducer(unittest.TestCase):
    """Independent tests for online Welford reduction and strict observation windows."""

    def setUp(self) -> None:
        self.svc = FleetZScoreReducerService(default_lookback_seconds=100_000)

    def test_welford_avoids_catastrophic_cancellation(self) -> None:
        """Welford retains exact variance on large-baseline 1e9 + delta streams."""
        values = [1e9 + 1.0, 1e9 + 2.0, 1e9 + 3.0, 1e9 + 4.0]
        stats = self.svc.compute_metric_stats(values)
        self.assertEqual(stats.count, 4)
        self.assertAlmostEqual(stats.mean, 1e9 + 2.5, places=6)
        self.assertAlmostEqual(stats.variance, 5.0 / 3.0, places=6)
        self.assertFalse(stats.zero_variance_guarded)

    def test_zero_variance_and_single_sample_division_guard(self) -> None:
        """Constant features or n=1 clamp z-scores to 0.0 without ZeroDivisionError."""
        cutoff = 1764892800
        records = [
            _make_adapted("S1", "vin:V1", cutoff - 200, soh_pct=92.0, dcir_mohm=31.5),
            _make_adapted("S2", "vin:V2", cutoff - 100, soh_pct=92.0, dcir_mohm=31.5),
        ]
        snap = self.svc.reduce_fleet("FLT-01", records, cutoff_ts=cutoff)
        self.assertTrue(snap.metrics["soh_pct"].zero_variance_guarded)
        self.assertEqual(snap.metrics["soh_pct"].stddev, 0.0)
        for profile in snap.vehicle_profiles:
            self.assertEqual(profile.soh_zscore, 0.0)
            self.assertEqual(profile.dcir_zscore, 0.0)
            self.assertIn("soh_pct", profile.zero_variance_fields)

    def test_strict_cutoff_excludes_future_workorders_and_telemetry(self) -> None:
        """Future work orders and telemetry past cutoff_ts are isolated from features."""
        cutoff = 1764892800
        records = [
            _make_adapted("PAST-1", "vin:V1", cutoff - 500, soh_pct=90.0),
            _make_adapted("PAST-2", "vin:V2", cutoff - 300, soh_pct=84.0),
            _make_adapted("FUTURE-1", "vin:V1", cutoff + 1, soh_pct=55.0),
        ]
        workorders = [
            MaintWorkOrder("WO-PAST", "FLT-01", "vin:V2", cutoff - 100, "CELL_WARN", 0.6),
            MaintWorkOrder("WO-FUTURE", "FLT-01", "vin:V1", cutoff + 60, "COOLANT_FAIL", 0.95),
        ]
        snap = self.svc.reduce_fleet("FLT-01", records, cutoff_ts=cutoff, workorders=workorders)
        self.assertEqual(snap.included_event_count, 2)
        self.assertEqual(snap.leaked_future_events, 1)
        self.assertEqual(snap.included_workorders, 1)
        self.assertEqual(snap.leaked_future_workorders, 1)

        by_vid = {p.canonical_vehicle_id: p for p in snap.vehicle_profiles}
        self.assertEqual(by_vid["vin:V1"].soh_pct, 90.0)
        self.assertEqual(by_vid["vin:V1"].prior_workorder_count, 0)
        self.assertEqual(by_vid["vin:V2"].prior_workorder_count, 1)

    def test_chan_parallel_welford_merge_matches_single_pass(self) -> None:
        """Parallel Welford merge matches full single-pass mean and variance."""
        left_acc, right_acc, full_acc = WelfordAccumulator(), WelfordAccumulator(), WelfordAccumulator()
        stream = [82.1, 88.4, 91.2, 95.0, 79.3, 86.7, 93.5]
        for v in stream[:3]:
            welford_update(left_acc, v)
        for v in stream[3:]:
            welford_update(right_acc, v)
        for v in stream:
            welford_update(full_acc, v)
        merged = self.svc.merge_accumulators(left_acc, right_acc)
        s_merged = merged.to_stats()
        s_full = full_acc.to_stats()
        self.assertEqual(s_merged.count, s_full.count)
        self.assertAlmostEqual(s_merged.mean, s_full.mean, places=10)
        self.assertAlmostEqual(s_merged.variance, s_full.variance, places=10)

    def test_lookback_window_expires_stale_events(self) -> None:
        """Telemetry older than cutoff_ts - lookback_seconds is excluded as stale."""
        cutoff = 1764892800
        records = [
            _make_adapted("OLD", "vin:V1", cutoff - 200_000, soh_pct=70.0),
            _make_adapted("RECENT", "vin:V1", cutoff - 1_000, soh_pct=91.0),
        ]
        snap = self.svc.reduce_fleet("FLT-01", records, cutoff_ts=cutoff, lookback_seconds=10_000)
        self.assertEqual(snap.included_event_count, 1)
        self.assertEqual(snap.stale_expired_events, 1)
        self.assertEqual(snap.vehicle_profiles[0].soh_pct, 91.0)

    def test_zscore_clipping_and_empty_fleet_safety(self) -> None:
        """Empty fleet yields zero counts safely; extreme outliers clip within [-6, 6]."""
        cutoff = 1764892800
        empty_snap = self.svc.reduce_fleet("FLT-NONE", [], cutoff_ts=cutoff)
        self.assertEqual(empty_snap.included_event_count, 0)
        self.assertEqual(empty_snap.vehicle_profiles, ())

        # 45 baseline vehicles near 90.0 + 1 extreme outlier at 30.0 -> z-score > 6 magnitude -> clipped to -6.0
        records = [_make_adapted(f"S{i}", f"vin:V{i}", cutoff - 10, soh_pct=90.0) for i in range(45)]
        records.append(_make_adapted("S-OUT", "vin:OUT", cutoff - 5, soh_pct=30.0))
        snap = self.svc.reduce_fleet("FLT-01", records, cutoff_ts=cutoff)
        out_prof = next(p for p in snap.vehicle_profiles if p.canonical_vehicle_id == "vin:OUT")
        self.assertEqual(out_prof.soh_zscore, -6.0)


if __name__ == "__main__":
    unittest.main()
