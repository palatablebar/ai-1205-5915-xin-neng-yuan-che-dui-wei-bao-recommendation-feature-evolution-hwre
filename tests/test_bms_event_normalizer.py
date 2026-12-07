"""Unit tests for M1 bms_event_normalizer."""

from __future__ import annotations

import random
import unittest

from ev_maint_feats.bms_event_normalizer import (
    AliasLink,
    BmsNormalizerService,
    RawBmsEvent,
)


class TestBmsEventNormalizer(unittest.TestCase):
    """Independent tests for multi-vendor BMS telemetry normalization."""

    def setUp(self) -> None:
        self.svc = BmsNormalizerService(allowed_vendors=["CATL-G3", "BYD-BMS", "GOTION-LFP"])

    def test_alias_equivalence_order_invariance(self) -> None:
        """Shuffling alias links and telemetry events yields identical canonical output."""
        links = [
            AliasLink(vin="lnbscu3h2nt104821", plate="粤B-D81920", pack_sn="CATL-PK-01"),
            AliasLink(plate="粤B·D81920", pack_sn="CATL-PK-01-REV", obd_device_id="OBD-88"),
            AliasLink(vin="LGXCE4CB4P0291734", plate="沪A-F55109", pack_sn="BYD-BLADE-09"),
        ]
        events = [
            RawBmsEvent(
                seq_id="E1",
                fleet_id="FLT-01",
                vin="LNBSCU3H2NT104821",
                source_vendor="CATL-G3",
                event_ts=1764633600,
                soh_raw=0.88,
                dcir_raw=0.035,
                fast_charge_raw=60.0,
                odometer_km=50000.0,
                daily_mileage_km=210.0,
            ),
            RawBmsEvent(
                seq_id="E2",
                fleet_id="FLT-01",
                plate="粤B D81920",
                pack_sn="CATL-PK-01-REV",
                source_vendor="CATL-G3",
                event_ts=1764720000,
                soh_raw=0.875,
                dcir_raw=0.036,
                fast_charge_raw=62.0,
                odometer_km=50210.0,
                daily_mileage_km=210.0,
            ),
            RawBmsEvent(
                seq_id="E3",
                fleet_id="FLT-01",
                obd_device_id="OBD-88",
                source_vendor="CATL-G3",
                event_ts=1764760000,
                soh_raw=0.873,
                dcir_raw=0.037,
                fast_charge_raw=63.0,
                odometer_km=50350.0,
                daily_mileage_km=140.0,
            ),
        ]

        baseline = self.svc.normalize_batch(events, alias_links=links)
        self.assertEqual(baseline.status, "ok")
        self.assertEqual(len(baseline.valid_events), 3)
        canonical_ids = {e.canonical_vehicle_id for e in baseline.valid_events}
        self.assertEqual(canonical_ids, {"vin:LNBSCU3H2NT104821"})

        rng = random.Random(20261205)
        for _ in range(5):
            shuffled_events = list(events)
            shuffled_links = list(links)
            rng.shuffle(shuffled_events)
            rng.shuffle(shuffled_links)
            trial = self.svc.normalize_batch(shuffled_events, alias_links=shuffled_links)
            self.assertEqual(trial.valid_events, baseline.valid_events)
            self.assertEqual(trial.canonical_alias_map, baseline.canonical_alias_map)

    def test_empty_and_none_input_protection(self) -> None:
        """Empty list or None input returns empty status without raising exceptions."""
        res_empty = self.svc.normalize_batch([])
        self.assertEqual(res_empty.status, "empty")
        self.assertEqual(res_empty.valid_events, ())
        self.assertEqual(res_empty.cluster_count, 0)
        self.assertIn("empty_telemetry_batch", res_empty.diagnostic_reasons)

        res_none = self.svc.normalize_batch(None, alias_links=None)
        self.assertEqual(res_none.status, "empty")
        self.assertEqual(res_none.quarantined_events, ())

    def test_quarantine_nan_and_negative_metrics(self) -> None:
        """NaN SOH, non-positive DCIR, and negative odometer are quarantined safely."""
        bad_events = [
            RawBmsEvent(
                seq_id="B1",
                fleet_id="FLT-01",
                vin="LNBSCU3H2NT104821",
                source_vendor="CATL-G3",
                event_ts=1764633600,
                soh_raw="NaN",
                dcir_raw=32.0,
                fast_charge_raw=0.4,
            ),
            RawBmsEvent(
                seq_id="B2",
                fleet_id="FLT-01",
                vin="LNBSCU3H2NT104821",
                source_vendor="CATL-G3",
                event_ts=1764633600,
                soh_raw=90.0,
                dcir_raw=-2.0,
                fast_charge_raw=0.4,
            ),
            RawBmsEvent(
                seq_id="B3",
                fleet_id="FLT-01",
                vin="LNBSCU3H2NT104821",
                source_vendor="CATL-G3",
                event_ts=1764633600,
                soh_raw=90.0,
                dcir_raw=28.0,
                fast_charge_raw=0.4,
                odometer_km=-10.0,
            ),
        ]
        res = self.svc.normalize_batch(bad_events)
        self.assertEqual(res.status, "degraded")
        self.assertEqual(len(res.valid_events), 0)
        self.assertEqual(len(res.quarantined_events), 3)

    def test_quarantine_missing_identifiers_and_unsupported_vendor(self) -> None:
        """Events lacking identifiers or from unsupported vendors are quarantined."""
        events = [
            RawBmsEvent(
                seq_id="NO-ID",
                fleet_id="FLT-02",
                vin="   ",
                plate="",
                pack_sn="",
                source_vendor="CATL-G3",
                event_ts=1764633600,
                soh_raw=92.0,
                dcir_raw=25.0,
                fast_charge_raw=0.3,
            ),
            RawBmsEvent(
                seq_id="BAD-V",
                fleet_id="FLT-02",
                vin="LGXCE4CB4P0291734",
                source_vendor="ROGUE-BMS",
                event_ts=1764633600,
                soh_raw=92.0,
                dcir_raw=25.0,
                fast_charge_raw=0.3,
            ),
        ]
        res = self.svc.normalize_batch(events)
        self.assertEqual(res.status, "degraded")
        reasons = {q.seq_id: q.reason for q in res.quarantined_events}
        self.assertEqual(reasons["NO-ID"], "missing_all_identifiers")
        self.assertEqual(reasons["BAD-V"], "unsupported_vendor:ROGUE-BMS")

    def test_resolve_identifier_across_unicode_plate_variants(self) -> None:
        """Fullwidth / spaced license plates merge with VIN equivalence class."""
        links = [AliasLink(vin="LNBSCU3H2NT104821", plate="粤Ｂ-D81920")]
        resolved = self.svc.resolve_identifier(" 粤b·d81920 ", kind="plate", alias_links=links)
        self.assertEqual(resolved, "vin:LNBSCU3H2NT104821")

    def test_partial_batch_keeps_valid_and_isolates_invalid(self) -> None:
        """Mixed batch marks status='partial' and preserves deterministic valid sequence."""
        events = [
            RawBmsEvent(
                seq_id="OK-1",
                fleet_id="FLT-01",
                pack_sn="CATL-PK-99",
                source_vendor="BYD-BMS",
                event_ts=1764633600,
                soh_raw=94.0,
                dcir_raw=27.0,
                fast_charge_raw=0.25,
            ),
            RawBmsEvent(
                seq_id="BAD-TS",
                fleet_id="FLT-01",
                pack_sn="CATL-PK-99",
                source_vendor="BYD-BMS",
                event_ts=0,
                soh_raw=94.0,
                dcir_raw=27.0,
                fast_charge_raw=0.25,
            ),
        ]
        res = self.svc.normalize_batch(events)
        self.assertEqual(res.status, "partial")
        self.assertEqual(len(res.valid_events), 1)
        self.assertEqual(res.valid_events[0].canonical_vehicle_id, "pack:CATL-PK-99")


if __name__ == "__main__":
    unittest.main()
