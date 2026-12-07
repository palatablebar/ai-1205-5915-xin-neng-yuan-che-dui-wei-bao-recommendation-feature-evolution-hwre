"""Cross-version SOH/DCIR/fast-charge scaling, clamping, and discretization logic."""

from __future__ import annotations

from bisect import bisect_right

from ev_maint_feats.bms_event_normalizer.contracts import NormalizedBmsEvent
from ev_maint_feats.ev_view_version_db.contracts import ViewVersionBinding
from ev_maint_feats.soh_schema_adapter.contracts import (
    AdaptedSohRecord,
    UnsupportedSchemaVersionError,
)


def clamp_float(value: float, low: float, high: float) -> float:
    """Clamp float into inclusive physical bounds [low, high]."""
    if value < low:
        return low
    if value > high:
        return high
    return value


def compute_bin_index(value: float, edges: tuple[float, ...]) -> int:
    """Map scalar SOH into zero-based bin index over monotonic bin edges."""
    if len(edges) < 2:
        return 0
    idx = bisect_right(edges, value) - 1
    if idx < 0:
        return 0
    max_bin = len(edges) - 2
    return min(idx, max_bin)


def to_canonical_v2_metrics(event: NormalizedBmsEvent) -> tuple[float, float, float, str]:
    """Convert raw vendor metrics from v1 or v2 into canonical v2 physical units."""
    ver = event.schema_version.strip().lower()
    if ver == "v1":
        soh_raw = event.soh_raw
        if soh_raw <= 1.5:
            soh_pct = soh_raw * 100.0
        elif soh_raw <= 100.0:
            soh_pct = soh_raw
        else:
            soh_pct = soh_raw / 10.0

        dcir_raw = event.dcir_raw
        dcir_mohm = dcir_raw * 1000.0 if dcir_raw < 2.0 else dcir_raw

        fc_raw = event.fast_charge_raw
        fc_ratio = fc_raw / 100.0 if fc_raw > 1.0 else fc_raw
    elif ver == "v2":
        soh_pct = event.soh_raw * 100.0 if event.soh_raw <= 1.2 else event.soh_raw
        dcir_mohm = event.dcir_raw * 1000.0 if event.dcir_raw < 1.0 else event.dcir_raw
        fc_ratio = event.fast_charge_raw / 100.0 if event.fast_charge_raw > 1.0 else event.fast_charge_raw
    else:
        raise UnsupportedSchemaVersionError(f"Unsupported BMS schema version: '{event.schema_version}'")

    soh_pct = clamp_float(soh_pct, 20.0, 100.0)
    dcir_mohm = clamp_float(dcir_mohm, 1.0, 350.0)
    fc_ratio = clamp_float(fc_ratio, 0.0, 1.0)
    return round(soh_pct, 6), round(dcir_mohm, 6), round(fc_ratio, 6), ver


def project_to_view_scale(
    soh_pct: float,
    dcir_mohm: float,
    fc_ratio: float,
    binding: ViewVersionBinding,
) -> tuple[float, float, float, int]:
    """Project canonical v2 physical units into active ViewVersionBinding scale and bins."""
    mode = binding.scale_mode.strip().lower()
    if mode == "fraction_v1" or binding.version_tag == "v1":
        soh_out = round(soh_pct / 100.0, 6)
        dcir_out = round(dcir_mohm / 1000.0, 6)
        fc_out = round(fc_ratio * 100.0, 6)
    else:
        soh_out = round(soh_pct, 6)
        dcir_out = round(dcir_mohm, 6)
        fc_out = round(fc_ratio, 6)
    bin_idx = compute_bin_index(soh_out, binding.soh_bin_edges)
    return soh_out, dcir_out, fc_out, bin_idx


def adapt_single_event(event: NormalizedBmsEvent, binding: ViewVersionBinding) -> AdaptedSohRecord:
    """Adapt one normalized event into the active view binding."""
    soh_pct, dcir_mohm, fc_ratio, src_ver = to_canonical_v2_metrics(event)
    soh_val, dcir_val, fc_val, bin_idx = project_to_view_scale(soh_pct, dcir_mohm, fc_ratio, binding)
    rescaled = src_ver != binding.version_tag
    return AdaptedSohRecord(
        seq_id=event.seq_id,
        canonical_vehicle_id=event.canonical_vehicle_id,
        fleet_id=event.fleet_id,
        source_vendor=event.source_vendor,
        event_ts=event.event_ts,
        source_schema_version=src_ver,
        target_view_version=binding.version_tag,
        config_hash=binding.config_hash,
        soh_value=soh_val,
        soh_pct_canonical=soh_pct,
        soh_bin_idx=bin_idx,
        dcir_value=dcir_val,
        dcir_mohm_canonical=dcir_mohm,
        fast_charge_value=fc_val,
        fast_charge_ratio_canonical=fc_ratio,
        cell_temp_delta_c=clamp_float(event.cell_temp_delta_c, 0.0, 45.0),
        cell_imbalance_mv=clamp_float(event.cell_imbalance_mv, 0.0, 500.0),
        odometer_km=event.odometer_km,
        daily_mileage_km=event.daily_mileage_km,
        ambient_temp_c=clamp_float(event.ambient_temp_c, -45.0, 65.0),
        rescaled_from_legacy=rescaled,
    )
