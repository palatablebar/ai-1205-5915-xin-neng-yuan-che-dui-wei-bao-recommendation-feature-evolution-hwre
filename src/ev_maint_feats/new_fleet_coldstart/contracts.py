"""Public contracts and errors for M4 hierarchical fleet cold-start prior service."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


class PriorIntervalConflictError(ValueError):
    """Raised when two cold-start priors share cohort/version and overlap in effective interval."""

    def __init__(self, cohort_key: str, schema_version: str, prior_a: str, prior_b: str) -> None:
        self.cohort_key = cohort_key
        self.schema_version = schema_version
        self.prior_a = prior_a
        self.prior_b = prior_b
        super().__init__(
            f"Overlapping effective intervals for ({cohort_key}, {schema_version}): "
            f"'{prior_a}' vs '{prior_b}'"
        )


@dataclass(frozen=True)
class FleetCohortProfile:
    """Fleet metadata identifying battery chemistry, climate zone, and duty cycle."""

    fleet_id: str
    chemistry_type: str = "LFP"
    climate_zone: str = "temperate"
    duty_cycle: str = "urban_delivery"
    onboarded_ts: int = 0

    @classmethod
    def from_mapping(cls, fleet_id: str, data: Mapping[str, Any]) -> FleetCohortProfile:
        return cls(
            fleet_id=fleet_id,
            chemistry_type=str(data.get("chemistry_type") or "LFP").strip(),
            climate_zone=str(data.get("climate_zone") or "temperate").strip(),
            duty_cycle=str(data.get("duty_cycle") or "urban_delivery").strip(),
            onboarded_ts=int(data.get("onboarded_ts") or 0),
        )


@dataclass(frozen=True)
class PriorPolicyRule:
    """Time-bounded cohort prior specification for cold-start shrinkage."""

    prior_id: str
    tier: str
    cohort_key: str
    schema_version: str
    effective_from: int
    effective_to: int
    prior_strength: float
    mean_soh: float
    mean_dcir: float
    mean_fast_charge: float
    mean_temp_delta_c: float
    mean_daily_mileage_km: float
    workorder_rate: float

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> PriorPolicyRule:
        return cls(
            prior_id=str(data.get("prior_id") or "PRI-UNKNOWN").strip(),
            tier=str(data.get("tier") or "global_ev_prior").strip(),
            cohort_key=str(data.get("cohort_key") or "GLOBAL").strip(),
            schema_version=str(data.get("schema_version") or "v2").strip().lower(),
            effective_from=int(data.get("effective_from") or 0),
            effective_to=int(data.get("effective_to") or 0),
            prior_strength=max(1.0, float(data.get("prior_strength") or 10.0)),
            mean_soh=float(data.get("mean_soh") or 91.5),
            mean_dcir=float(data.get("mean_dcir") or 34.2),
            mean_fast_charge=float(data.get("mean_fast_charge") or 0.38),
            mean_temp_delta_c=float(data.get("mean_temp_delta_c") or 4.8),
            mean_daily_mileage_km=float(data.get("mean_daily_mileage_km") or 165.0),
            workorder_rate=float(data.get("workorder_rate") or 0.12),
        )


@dataclass(frozen=True)
class ColdStartEstimate:
    """Blended Empirical Bayes estimate for a fleet under an active view config_hash."""

    fleet_id: str
    view_version: str
    config_hash: str
    coldstart_fallback_used: bool
    selected_tier: str
    selected_prior_id: str
    empirical_count: int
    shrinkage_alpha: float
    blended_soh_pct: float
    blended_dcir_mohm: float
    blended_fast_charge_ratio: float
    blended_temp_delta_c: float
    blended_daily_mileage_km: float
    blended_workorder_rate: float
    cache_hit: bool
