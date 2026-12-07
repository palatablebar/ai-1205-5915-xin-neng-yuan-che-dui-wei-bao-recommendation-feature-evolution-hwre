"""Pure deterministic 12-dim vector math and batch=1 vs batch=N parity verification."""

from __future__ import annotations

import hashlib
import json
import math

from ev_maint_feats.service_vector_assembler.contracts import (
    FEATURE_NAMES,
    AssembledFeatureVector,
    VehicleFeatureInput,
)

URGENCY_WEIGHTS: tuple[float, ...] = (
    -2.40,  # soh_pct_norm (lower SOH => higher urgency)
    -0.85,  # soh_bin_norm
    1.15,   # dcir_mohm_norm
    0.70,   # fast_charge_ratio
    0.95,   # cell_temp_delta_norm
    0.45,   # daily_mileage_norm
    -0.55,  # soh_zscore (negative z-score => worse than fleet)
    0.65,   # dcir_zscore
    -1.25,  # coldstart_soh_delta
    0.80,   # coldstart_dcir_delta
    1.35,   # prior_workorder_severity
    1.10,   # coldstart_workorder_rate
)
URGENCY_BIAS = 0.35


def _sigmoid(logit: float) -> float:
    if logit >= 0:
        z = math.exp(-logit)
        return 1.0 / (1.0 + z)
    z = math.exp(logit)
    return z / (1.0 + z)


def _vector_digest(values: tuple[float, ...], config_hash: str) -> str:
    payload = {"config_hash": config_hash, "values": [round(v, 8) for v in values]}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_single_vector(item: VehicleFeatureInput) -> AssembledFeatureVector:
    """Deterministically build a 12-dim vector for one vehicle independent of batch size."""
    rec = item.adapted_record
    zp = item.zscore_profile
    cs = item.coldstart_estimate
    snap = item.fleet_snapshot
    binding = item.view_binding

    num_bins = max(1, len(binding.soh_bin_edges) - 2)
    soh_pct_norm = round(rec.soh_pct_canonical / 100.0, 8)
    soh_bin_norm = round(rec.soh_bin_idx / num_bins, 8)
    dcir_mohm_norm = round(rec.dcir_mohm_canonical / 100.0, 8)
    fast_charge_ratio = round(rec.fast_charge_ratio_canonical, 8)
    cell_temp_delta_norm = round(min(2.5, rec.cell_temp_delta_c / 20.0), 8)
    daily_mileage_norm = round(min(2.5, rec.daily_mileage_km / 300.0), 8)
    soh_zscore = round(zp.soh_zscore, 8)
    dcir_zscore = round(zp.dcir_zscore, 8)
    coldstart_soh_delta = round((rec.soh_pct_canonical - cs.blended_soh_pct) / 100.0, 8)
    coldstart_dcir_delta = round((rec.dcir_mohm_canonical - cs.blended_dcir_mohm) / 50.0, 8)
    prior_wo_sev = round(min(1.0, zp.prior_workorder_severity_sum), 8)
    coldstart_wo_rate = round(min(1.0, cs.blended_workorder_rate), 8)

    values = (
        soh_pct_norm,
        soh_bin_norm,
        dcir_mohm_norm,
        fast_charge_ratio,
        cell_temp_delta_norm,
        daily_mileage_norm,
        soh_zscore,
        dcir_zscore,
        coldstart_soh_delta,
        coldstart_dcir_delta,
        prior_wo_sev,
        coldstart_wo_rate,
    )

    # Order-independent exact floating-point summation via math.fsum
    weighted_terms = [w * x for w, x in zip(URGENCY_WEIGHTS, values)]
    logit = math.fsum([URGENCY_BIAS, *weighted_terms])
    urgency = round(_sigmoid(logit), 8)

    if urgency >= 0.65:
        tier = "critical"
    elif urgency >= 0.42:
        tier = "elevated"
    else:
        tier = "routine"

    return AssembledFeatureVector(
        fleet_id=snap.fleet_id,
        canonical_vehicle_id=zp.canonical_vehicle_id,
        view_version=binding.version_tag,
        config_hash=binding.config_hash,
        cutoff_ts=snap.cutoff_ts,
        feature_names=FEATURE_NAMES,
        values=values,
        urgency_score=urgency,
        priority_tier=tier,
        coldstart_fallback_used=cs.coldstart_fallback_used,
        coldstart_tier=cs.selected_tier,
        vector_digest=_vector_digest(values, binding.config_hash),
    )


def max_vector_difference(lhs: AssembledFeatureVector, rhs: AssembledFeatureVector) -> float:
    """Compute Linf norm difference across vector coordinates and urgency score."""
    coord_diffs = [abs(a - b) for a, b in zip(lhs.values, rhs.values)]
    coord_diffs.append(abs(lhs.urgency_score - rhs.urgency_score))
    return max(coord_diffs) if coord_diffs else 0.0
