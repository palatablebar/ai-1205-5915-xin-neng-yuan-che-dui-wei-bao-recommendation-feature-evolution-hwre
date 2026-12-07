"""Unit tests for M2 soh_schema_adapter."""

from __future__ import annotations

import unittest

from ev_maint_feats.bms_event_normalizer.contracts import NormalizedBmsEvent
from ev_maint_feats.ev_view_version_db.contracts import (
    ViewVersionBinding,
    compute_view_config_hash,
)
from ev_maint_feats.soh_schema_adapter import (
    ConfigHashMismatchError,
    SohSchemaAdapterService,
    UnsupportedSchemaVersionError,
)


def _make_norm_event(
    seq_id: str,
    schema_version: str,
    soh_raw: float,
    dcir_raw: float,
    fast_charge_raw: float,
) -> NormalizedBmsEvent:
    return NormalizedBmsEvent(
        seq_id=seq_id,
        canonical_vehicle_id="vin:LNBSCU3H2NT104821",
        fleet_id="FLT-01",
        source_vendor="CATL-G3",
        event_ts=1764633600,
        schema_version=schema_version,
        soh_raw=soh_raw,
        dcir_raw=dcir_raw,
        fast_charge_raw=fast_charge_raw,
        cell_temp_delta_c=4.5,
        cell_imbalance_mv=14.0,
        odometer_km=60000.0,
        daily_mileage_km=180.0,
        ambient_temp_c=22.0,
        alias_cluster_size=2,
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


class TestSohSchemaAdapter(unittest.TestCase):
    """Independent tests for cross-generation SOH/DCIR/fast-charge schema adaptation."""

    def test_v1_to_v2_rescaling_and_discretization(self) -> None:
        """Adapting v1 fraction SOH, ohm DCIR, and percent fast-charge into v2 scales cleanly."""
        adapter = SohSchemaAdapterService(_make_v2_binding())
        evt = _make_norm_event("E1", "v1", soh_raw=0.865, dcir_raw=0.038, fast_charge_raw=64.0)
        batch = adapter.adapt_events([evt])
        self.assertEqual(batch.view_version, "v2")
        self.assertEqual(batch.rescaled_count, 1)
        rec = batch.records[0]
        self.assertAlmostEqual(rec.soh_value, 86.5, places=4)
        self.assertAlmostEqual(rec.dcir_value, 38.0, places=4)
        self.assertAlmostEqual(rec.fast_charge_value, 0.64, places=4)
        self.assertEqual(rec.soh_bin_idx, 3)  # [82.0, 88.0)

    def test_v2_to_v1_rollback_projection(self) -> None:
        """Adapting v2 payload under rolled-back v1 view projects back to v1 fraction units."""
        adapter = SohSchemaAdapterService()  # default v1
        evt = _make_norm_event("E2", "v2", soh_raw=86.5, dcir_raw=38.0, fast_charge_raw=0.64)
        batch = adapter.adapt_events([evt])
        self.assertEqual(batch.view_version, "v1")
        rec = batch.records[0]
        self.assertAlmostEqual(rec.soh_value, 0.865, places=4)
        self.assertAlmostEqual(rec.dcir_value, 0.038, places=4)
        self.assertAlmostEqual(rec.fast_charge_value, 64.0, places=4)
        self.assertEqual(rec.soh_bin_idx, 2)  # [0.8, 0.9)

    def test_config_hash_sync_and_mismatch_rejection(self) -> None:
        """Stale expected_config_hash raises ConfigHashMismatchError after view change."""
        adapter = SohSchemaAdapterService()
        stale_hash = adapter.active_config_hash
        v2 = _make_v2_binding()
        adapter.on_view_config_changed(v2, reason="evolve:v2")
        self.assertEqual(adapter.active_config_hash, v2.config_hash)
        self.assertNotEqual(stale_hash, v2.config_hash)

        evt = _make_norm_event("E3", "v2", soh_raw=91.0, dcir_raw=31.0, fast_charge_raw=0.45)
        with self.assertRaises(ConfigHashMismatchError):
            adapter.adapt_events([evt], expected_config_hash=stale_hash)

        ok_batch = adapter.adapt_events([evt], expected_config_hash=v2.config_hash)
        self.assertEqual(ok_batch.records[0].config_hash, v2.config_hash)

    def test_physical_bounds_clamping(self) -> None:
        """Out-of-range telemetry values are clamped to physical EV battery bounds."""
        adapter = SohSchemaAdapterService(_make_v2_binding())
        evt = _make_norm_event("E4", "v2", soh_raw=108.0, dcir_raw=999.0, fast_charge_raw=120.0)
        batch = adapter.adapt_events([evt])
        rec = batch.records[0]
        self.assertEqual(rec.soh_pct_canonical, 100.0)
        self.assertEqual(rec.dcir_mohm_canonical, 350.0)
        self.assertEqual(rec.fast_charge_ratio_canonical, 1.0)

    def test_unsupported_schema_version_raises(self) -> None:
        """Unknown schema version raises UnsupportedSchemaVersionError explicitly."""
        adapter = SohSchemaAdapterService(_make_v2_binding())
        evt = _make_norm_event("E5", "v99", soh_raw=90.0, dcir_raw=30.0, fast_charge_raw=0.5)
        with self.assertRaises(UnsupportedSchemaVersionError):
            adapter.adapt_events([evt])

    def test_empty_events_yields_warning_without_error(self) -> None:
        """Adapting an empty event list returns empty batch with diagnostic warning."""
        adapter = SohSchemaAdapterService(_make_v2_binding())
        batch = adapter.adapt_events([])
        self.assertEqual(batch.records, ())
        self.assertIn("empty_adapted_batch", batch.warnings)


if __name__ == "__main__":
    unittest.main()
