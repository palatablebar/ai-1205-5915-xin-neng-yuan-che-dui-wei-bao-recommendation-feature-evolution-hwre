"""Service facade for M3 online Welford z-score reduction with future-leakage protection."""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from ev_maint_feats.fleet_zscore_reducer.contracts import (
    FleetMetricStats,
    FleetStatsSnapshot,
    MaintWorkOrder,
    VehicleZScoreProfile,
    WelfordAccumulator,
)
from ev_maint_feats.fleet_zscore_reducer.zscore_welford import (
    merge_welford_states,
    partition_events_by_window,
    partition_workorders_by_window,
    safe_zscore,
    welford_update,
)
from ev_maint_feats.soh_schema_adapter.contracts import AdaptedSohRecord

DEFAULT_LOOKBACK_SEC = 7_776_000


class FleetZScoreReducerService:
    """Computes fleet Welford statistics and per-vehicle z-scores inside strict cutoff windows."""

    def __init__(self, default_lookback_seconds: int = DEFAULT_LOOKBACK_SEC) -> None:
        self.default_lookback_seconds = max(60, int(default_lookback_seconds))

    @staticmethod
    def _coerce_workorders(workorders: Iterable[MaintWorkOrder | Mapping[str, Any]] | None) -> list[MaintWorkOrder]:
        result: list[MaintWorkOrder] = []
        for item in workorders or ():
            if isinstance(item, MaintWorkOrder):
                result.append(item)
            else:
                result.append(MaintWorkOrder.from_mapping(item))
        return result

    @staticmethod
    def compute_metric_stats(values: Iterable[float]) -> FleetMetricStats:
        """Compute Welford summary statistics for an arbitrary numeric stream."""
        acc = WelfordAccumulator()
        for val in values:
            welford_update(acc, float(val))
        return acc.to_stats()

    @staticmethod
    def merge_accumulators(left: WelfordAccumulator, right: WelfordAccumulator) -> WelfordAccumulator:
        """Expose Chan's parallel Welford merge for distributed fleet partitions."""
        return merge_welford_states(left, right)

    def reduce_fleet(
        self,
        fleet_id: str,
        records: Iterable[AdaptedSohRecord],
        cutoff_ts: int,
        workorders: Iterable[MaintWorkOrder | Mapping[str, Any]] | None = None,
        lookback_seconds: int | None = None,
        alias_map: Mapping[str, str] | None = None,
    ) -> FleetStatsSnapshot:
        """Reduce fleet telemetry & prior work orders strictly up to cutoff_ts."""
        resolved_lookback = self.default_lookback_seconds if lookback_seconds is None else lookback_seconds
        window_start = max(0, cutoff_ts - max(1, resolved_lookback))

        fleet_records = [r for r in records if r.fleet_id == fleet_id]
        kept_records, leaked_events, expired_events = partition_events_by_window(
            fleet_records, cutoff_ts=cutoff_ts, lookback_seconds=resolved_lookback
        )

        coerced_wo = [wo for wo in self._coerce_workorders(workorders) if wo.fleet_id == fleet_id]
        kept_wo, leaked_wo = partition_workorders_by_window(
            coerced_wo, cutoff_ts=cutoff_ts, lookback_seconds=resolved_lookback
        )

        metric_accs: dict[str, WelfordAccumulator] = {
            "soh_pct": WelfordAccumulator(),
            "dcir_mohm": WelfordAccumulator(),
            "fast_charge_ratio": WelfordAccumulator(),
            "cell_temp_delta_c": WelfordAccumulator(),
            "daily_mileage_km": WelfordAccumulator(),
        }

        by_vehicle: dict[str, list[AdaptedSohRecord]] = {}
        for rec in kept_records:
            welford_update(metric_accs["soh_pct"], rec.soh_pct_canonical)
            welford_update(metric_accs["dcir_mohm"], rec.dcir_mohm_canonical)
            welford_update(metric_accs["fast_charge_ratio"], rec.fast_charge_ratio_canonical)
            welford_update(metric_accs["cell_temp_delta_c"], rec.cell_temp_delta_c)
            welford_update(metric_accs["daily_mileage_km"], rec.daily_mileage_km)
            by_vehicle.setdefault(rec.canonical_vehicle_id, []).append(rec)

        metric_stats = {name: acc.to_stats() for name, acc in metric_accs.items()}

        wo_by_vehicle: dict[str, list[MaintWorkOrder]] = {}
        for wo in kept_wo:
            raw_id = wo.vin_or_vehicle_id
            canonical_vid = raw_id
            if alias_map:
                vin_key = f"vin:{raw_id.upper()}"
                canonical_vid = alias_map.get(vin_key, alias_map.get(raw_id, raw_id))
            wo_by_vehicle.setdefault(canonical_vid, []).append(wo)

        profiles: list[VehicleZScoreProfile] = []
        for vid in sorted(by_vehicle):
            v_records = by_vehicle[vid]
            latest = v_records[-1]
            v_wos = wo_by_vehicle.get(vid, [])
            z_soh, g_soh = safe_zscore(latest.soh_pct_canonical, metric_stats["soh_pct"])
            z_dcir, g_dcir = safe_zscore(latest.dcir_mohm_canonical, metric_stats["dcir_mohm"])
            z_fc, g_fc = safe_zscore(latest.fast_charge_ratio_canonical, metric_stats["fast_charge_ratio"])
            z_temp, g_temp = safe_zscore(latest.cell_temp_delta_c, metric_stats["cell_temp_delta_c"])
            z_mile, g_mile = safe_zscore(latest.daily_mileage_km, metric_stats["daily_mileage_km"])

            guarded_fields: list[str] = []
            for fname, flag in (
                ("soh_pct", g_soh),
                ("dcir_mohm", g_dcir),
                ("fast_charge_ratio", g_fc),
                ("cell_temp_delta_c", g_temp),
                ("daily_mileage_km", g_mile),
            ):
                if flag:
                    guarded_fields.append(fname)

            profiles.append(
                VehicleZScoreProfile(
                    canonical_vehicle_id=vid,
                    fleet_id=fleet_id,
                    latest_event_ts=latest.event_ts,
                    sample_count=len(v_records),
                    soh_pct=latest.soh_pct_canonical,
                    dcir_mohm=latest.dcir_mohm_canonical,
                    fast_charge_ratio=latest.fast_charge_ratio_canonical,
                    cell_temp_delta_c=latest.cell_temp_delta_c,
                    daily_mileage_km=latest.daily_mileage_km,
                    soh_zscore=z_soh,
                    dcir_zscore=z_dcir,
                    fast_charge_zscore=z_fc,
                    temp_delta_zscore=z_temp,
                    mileage_zscore=z_mile,
                    prior_workorder_count=len(v_wos),
                    prior_workorder_severity_sum=round(sum(w.severity for w in v_wos), 6),
                    zero_variance_fields=tuple(guarded_fields),
                )
            )

        vehicle_denom = max(1, len(by_vehicle))
        prior_wo_rate = round(min(1.0, len(kept_wo) / vehicle_denom), 6) if kept_records else 0.0

        return FleetStatsSnapshot(
            fleet_id=fleet_id,
            cutoff_ts=cutoff_ts,
            window_start_ts=window_start,
            included_event_count=len(kept_records),
            leaked_future_events=leaked_events,
            stale_expired_events=expired_events,
            included_workorders=len(kept_wo),
            leaked_future_workorders=leaked_wo,
            prior_workorder_rate=prior_wo_rate,
            metrics=metric_stats,
            vehicle_profiles=tuple(profiles),
        )
