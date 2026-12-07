"""Public data contracts for M1 BMS telemetry normalization."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


def _coerce_opt_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


@dataclass(frozen=True)
class AliasLink:
    """Identity equivalence link across VIN, license plate, pack SN, and OBD device."""

    vin: str = ""
    plate: str = ""
    pack_sn: str = ""
    obd_device_id: str = ""
    source_vendor: str = ""

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> AliasLink:
        return cls(
            vin=_coerce_opt_str(data.get("vin")),
            plate=_coerce_opt_str(data.get("plate")),
            pack_sn=_coerce_opt_str(data.get("pack_sn")),
            obd_device_id=_coerce_opt_str(data.get("obd_device_id")),
            source_vendor=_coerce_opt_str(data.get("source_vendor")),
        )


@dataclass(frozen=True)
class RawBmsEvent:
    """Unnormalized vendor BMS telemetry payload."""

    seq_id: str
    fleet_id: str
    vin: str = ""
    plate: str = ""
    pack_sn: str = ""
    obd_device_id: str = ""
    source_vendor: str = "UNKNOWN"
    event_ts: int = 0
    schema_version: str = "v2"
    soh_raw: Any = None
    dcir_raw: Any = None
    fast_charge_raw: Any = None
    cell_temp_delta_c: Any = 0.0
    cell_imbalance_mv: Any = 0.0
    odometer_km: Any = 0.0
    daily_mileage_km: Any = 0.0
    ambient_temp_c: Any = 20.0

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> RawBmsEvent:
        return cls(
            seq_id=_coerce_opt_str(data.get("seq_id") or "SEQ-MISSING"),
            fleet_id=_coerce_opt_str(data.get("fleet_id") or "FLT-UNKNOWN"),
            vin=_coerce_opt_str(data.get("vin")),
            plate=_coerce_opt_str(data.get("plate")),
            pack_sn=_coerce_opt_str(data.get("pack_sn")),
            obd_device_id=_coerce_opt_str(data.get("obd_device_id")),
            source_vendor=_coerce_opt_str(data.get("source_vendor") or "UNKNOWN"),
            event_ts=int(data.get("event_ts") or 0),
            schema_version=_coerce_opt_str(data.get("schema_version") or "v2").lower(),
            soh_raw=data.get("soh_raw"),
            dcir_raw=data.get("dcir_raw"),
            fast_charge_raw=data.get("fast_charge_raw"),
            cell_temp_delta_c=data.get("cell_temp_delta_c", 0.0),
            cell_imbalance_mv=data.get("cell_imbalance_mv", 0.0),
            odometer_km=data.get("odometer_km", 0.0),
            daily_mileage_km=data.get("daily_mileage_km", 0.0),
            ambient_temp_c=data.get("ambient_temp_c", 20.0),
        )


@dataclass(frozen=True)
class NormalizedBmsEvent:
    """Canonicalized BMS telemetry event with resolved equivalence-class representative."""

    seq_id: str
    canonical_vehicle_id: str
    fleet_id: str
    source_vendor: str
    event_ts: int
    schema_version: str
    soh_raw: float
    dcir_raw: float
    fast_charge_raw: float
    cell_temp_delta_c: float
    cell_imbalance_mv: float
    odometer_km: float
    daily_mileage_km: float
    ambient_temp_c: float
    alias_cluster_size: int
    matched_identifiers: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class QuarantinedEvent:
    """Telemetry record rejected during normalization due to invalid identifiers or numerics."""

    seq_id: str
    fleet_id: str
    reason: str


@dataclass(frozen=True)
class NormalizedBmsBatch:
    """Output envelope of M1 normalizer with status and deterministic cluster summary."""

    status: str
    valid_events: tuple[NormalizedBmsEvent, ...]
    quarantined_events: tuple[QuarantinedEvent, ...]
    canonical_alias_map: dict[str, str]
    cluster_count: int
    diagnostic_reasons: tuple[str, ...] = field(default_factory=tuple)
