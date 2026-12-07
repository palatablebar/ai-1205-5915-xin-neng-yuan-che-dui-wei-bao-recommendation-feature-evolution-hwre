"""Public contracts for M5 maintenance recommendation feature vector assembly."""

from __future__ import annotations

from dataclasses import dataclass

from ev_maint_feats.ev_view_version_db.contracts import ViewVersionBinding
from ev_maint_feats.fleet_zscore_reducer.contracts import FleetStatsSnapshot, VehicleZScoreProfile
from ev_maint_feats.new_fleet_coldstart.contracts import ColdStartEstimate
from ev_maint_feats.soh_schema_adapter.contracts import AdaptedSohRecord

FEATURE_NAMES: tuple[str, ...] = (
    "soh_pct_norm",
    "soh_bin_norm",
    "dcir_mohm_norm",
    "fast_charge_ratio",
    "cell_temp_delta_norm",
    "daily_mileage_norm",
    "soh_zscore",
    "dcir_zscore",
    "coldstart_soh_delta",
    "coldstart_dcir_delta",
    "prior_workorder_severity",
    "coldstart_workorder_rate",
)


@dataclass(frozen=True)
class VehicleFeatureInput:
    """Joined per-vehicle input combining adapted SOH record and fleet z-score profile."""

    adapted_record: AdaptedSohRecord
    zscore_profile: VehicleZScoreProfile
    coldstart_estimate: ColdStartEstimate
    fleet_snapshot: FleetStatsSnapshot
    view_binding: ViewVersionBinding


@dataclass(frozen=True)
class AssembledFeatureVector:
    """Fixed 12-dimensional recommendation feature vector and maintenance urgency score."""

    fleet_id: str
    canonical_vehicle_id: str
    view_version: str
    config_hash: str
    cutoff_ts: int
    feature_names: tuple[str, ...]
    values: tuple[float, ...]
    urgency_score: float
    priority_tier: str
    coldstart_fallback_used: bool
    coldstart_tier: str
    vector_digest: str


@dataclass(frozen=True)
class AssembledFeaturePack:
    """Batch assembly output containing ordered vehicle feature vectors and parity diagnostics."""

    fleet_id: str
    view_version: str
    config_hash: str
    cutoff_ts: int
    vectors: tuple[AssembledFeatureVector, ...]
    batch_size: int
    max_single_batch_diff: float
