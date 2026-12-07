"""Public contracts and errors for M2 SOH cross-generation schema adaptation."""

from __future__ import annotations

from dataclasses import dataclass, field


class ConfigHashMismatchError(RuntimeError):
    """Raised when caller expected_config_hash conflicts with active view binding."""

    def __init__(self, expected_hash: str, active_hash: str) -> None:
        self.expected_hash = expected_hash
        self.active_hash = active_hash
        super().__init__(
            f"View config_hash mismatch: expected '{expected_hash[:12]}', active '{active_hash[:12]}'"
        )


class UnsupportedSchemaVersionError(ValueError):
    """Raised when telemetry payload declares an unknown SOH schema version."""


@dataclass(frozen=True)
class AdaptedSohRecord:
    """Telemetry record rescaled and discretized to the active view schema."""

    seq_id: str
    canonical_vehicle_id: str
    fleet_id: str
    source_vendor: str
    event_ts: int
    source_schema_version: str
    target_view_version: str
    config_hash: str
    soh_value: float
    soh_pct_canonical: float
    soh_bin_idx: int
    dcir_value: float
    dcir_mohm_canonical: float
    fast_charge_value: float
    fast_charge_ratio_canonical: float
    cell_temp_delta_c: float
    cell_imbalance_mv: float
    odometer_km: float
    daily_mileage_km: float
    ambient_temp_c: float
    rescaled_from_legacy: bool


@dataclass(frozen=True)
class AdaptedSohBatch:
    """Batch output from M2 SOH schema adapter bound to a specific view revision."""

    view_version: str
    config_hash: str
    scale_mode: str
    records: tuple[AdaptedSohRecord, ...]
    rescaled_count: int
    passthrough_count: int
    warnings: tuple[str, ...] = field(default_factory=tuple)
