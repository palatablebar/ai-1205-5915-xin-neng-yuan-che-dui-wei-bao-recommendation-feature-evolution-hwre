"""Public contracts for M3 online Welford fleet z-score reduction."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True)
class MaintWorkOrder:
    """Historical maintenance work order used for repair-rate computation."""

    workorder_id: str
    fleet_id: str
    vin_or_vehicle_id: str
    created_ts: int
    fault_code: str
    severity: float = 0.5

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> MaintWorkOrder:
        ident = str(data.get("canonical_vehicle_id") or data.get("vin") or "").strip()
        return cls(
            workorder_id=str(data.get("workorder_id") or "WO-UNKNOWN").strip(),
            fleet_id=str(data.get("fleet_id") or "FLT-UNKNOWN").strip(),
            vin_or_vehicle_id=ident,
            created_ts=int(data.get("created_ts") or 0),
            fault_code=str(data.get("fault_code") or "GENERAL_INSPECT").strip(),
            severity=float(data.get("severity") or 0.5),
        )


@dataclass
class WelfordAccumulator:
    """Mutable single-pass Welford state (count, mean, m2) with min/max tracking."""

    count: int = 0
    mean: float = 0.0
    m2: float = 0.0
    min_val: float = 0.0
    max_val: float = 0.0

    def to_stats(self, zero_var_eps: float = 1e-12) -> FleetMetricStats:
        if self.count <= 0:
            return FleetMetricStats(
                count=0,
                mean=0.0,
                variance=0.0,
                stddev=0.0,
                min_val=0.0,
                max_val=0.0,
                zero_variance_guarded=True,
            )
        if self.count == 1:
            return FleetMetricStats(
                count=1,
                mean=self.mean,
                variance=0.0,
                stddev=0.0,
                min_val=self.min_val,
                max_val=self.max_val,
                zero_variance_guarded=True,
            )
        variance = max(0.0, self.m2 / (self.count - 1))
        guarded = variance <= zero_var_eps
        stddev = 0.0 if guarded else variance ** 0.5
        return FleetMetricStats(
            count=self.count,
            mean=self.mean,
            variance=0.0 if guarded else variance,
            stddev=stddev,
            min_val=self.min_val,
            max_val=self.max_val,
            zero_variance_guarded=guarded,
        )


@dataclass(frozen=True)
class FleetMetricStats:
    """Immutable Welford summary for one telemetry feature dimension."""

    count: int
    mean: float
    variance: float
    stddev: float
    min_val: float
    max_val: float
    zero_variance_guarded: bool


@dataclass(frozen=True)
class VehicleZScoreProfile:
    """Per-vehicle standardized telemetry vector within its fleet observation window."""

    canonical_vehicle_id: str
    fleet_id: str
    latest_event_ts: int
    sample_count: int
    soh_pct: float
    dcir_mohm: float
    fast_charge_ratio: float
    cell_temp_delta_c: float
    daily_mileage_km: float
    soh_zscore: float
    dcir_zscore: float
    fast_charge_zscore: float
    temp_delta_zscore: float
    mileage_zscore: float
    prior_workorder_count: int
    prior_workorder_severity_sum: float
    zero_variance_fields: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class FleetStatsSnapshot:
    """Fleet-level statistical snapshot produced strictly within [window_start, cutoff_ts]."""

    fleet_id: str
    cutoff_ts: int
    window_start_ts: int
    included_event_count: int
    leaked_future_events: int
    stale_expired_events: int
    included_workorders: int
    leaked_future_workorders: int
    prior_workorder_rate: float
    metrics: dict[str, FleetMetricStats]
    vehicle_profiles: tuple[VehicleZScoreProfile, ...]
