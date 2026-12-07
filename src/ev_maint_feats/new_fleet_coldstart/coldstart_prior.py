"""Interval conflict detection, hierarchical prior matching, and shrinkage math."""

from __future__ import annotations

from typing import Iterable

from ev_maint_feats.new_fleet_coldstart.contracts import (
    FleetCohortProfile,
    PriorIntervalConflictError,
    PriorPolicyRule,
)

DEFAULT_GLOBAL_V2 = PriorPolicyRule(
    prior_id="PRI-DEFAULT-GLOBAL-V2",
    tier="global_ev_prior",
    cohort_key="GLOBAL",
    schema_version="v2",
    effective_from=0,
    effective_to=4_102_444_800,
    prior_strength=8.0,
    mean_soh=91.5,
    mean_dcir=34.2,
    mean_fast_charge=0.38,
    mean_temp_delta_c=4.8,
    mean_daily_mileage_km=165.0,
    workorder_rate=0.12,
)


def validate_prior_intervals(rules: Iterable[PriorPolicyRule]) -> list[PriorPolicyRule]:
    """Validate half-open [effective_from, effective_to) intervals and detect overlaps."""
    grouped: dict[tuple[str, str, str], list[PriorPolicyRule]] = {}
    ordered_all: list[PriorPolicyRule] = []
    for rule in rules:
        if rule.effective_from >= rule.effective_to:
            raise ValueError(
                f"Invalid prior interval for '{rule.prior_id}': "
                f"{rule.effective_from} >= {rule.effective_to}"
            )
        key = (rule.tier, rule.cohort_key, rule.schema_version)
        grouped.setdefault(key, []).append(rule)
        ordered_all.append(rule)

    for (tier, cohort_key, schema_ver), bucket in grouped.items():
        bucket.sort(key=lambda r: (r.effective_from, r.effective_to, r.prior_id))
        for idx in range(len(bucket) - 1):
            curr = bucket[idx]
            nxt = bucket[idx + 1]
            # Half-open [start, end): curr.effective_to == nxt.effective_from is adjacent, not overlapping
            if curr.effective_to > nxt.effective_from:
                raise PriorIntervalConflictError(
                    cohort_key=f"{tier}:{cohort_key}",
                    schema_version=schema_ver,
                    prior_a=curr.prior_id,
                    prior_b=nxt.prior_id,
                )
    return ordered_all


def detect_prior_conflicts(rules: Iterable[PriorPolicyRule]) -> list[str]:
    """Non-throwing interval conflict inspector returning human-readable conflict diagnostics."""
    grouped: dict[tuple[str, str, str], list[PriorPolicyRule]] = {}
    issues: list[str] = []
    for rule in rules:
        if rule.effective_from >= rule.effective_to:
            issues.append(f"invalid_bounds:{rule.prior_id}")
            continue
        key = (rule.tier, rule.cohort_key, rule.schema_version)
        grouped.setdefault(key, []).append(rule)
    for (tier, cohort_key, schema_ver), bucket in grouped.items():
        bucket.sort(key=lambda r: (r.effective_from, r.effective_to, r.prior_id))
        for idx in range(len(bucket) - 1):
            curr, nxt = bucket[idx], bucket[idx + 1]
            if curr.effective_to > nxt.effective_from:
                issues.append(
                    f"interval_overlap:{tier}:{cohort_key}:{schema_ver}:{curr.prior_id}<>{nxt.prior_id}"
                )
    return issues


def normalize_prior_to_canonical_v2(rule: PriorPolicyRule) -> tuple[float, float, float, float, float, float]:
    """Normalize a prior rule from v1 or v2 units into canonical v2 physical units."""
    if rule.schema_version == "v1":
        soh_pct = rule.mean_soh * 100.0 if rule.mean_soh <= 1.5 else rule.mean_soh
        dcir_mohm = rule.mean_dcir * 1000.0 if rule.mean_dcir < 2.0 else rule.mean_dcir
        fc_ratio = rule.mean_fast_charge / 100.0 if rule.mean_fast_charge > 1.0 else rule.mean_fast_charge
    else:
        soh_pct = rule.mean_soh * 100.0 if rule.mean_soh <= 1.5 else rule.mean_soh
        dcir_mohm = rule.mean_dcir * 1000.0 if rule.mean_dcir < 1.0 else rule.mean_dcir
        fc_ratio = rule.mean_fast_charge / 100.0 if rule.mean_fast_charge > 1.0 else rule.mean_fast_charge
    return (
        soh_pct,
        dcir_mohm,
        fc_ratio,
        rule.mean_temp_delta_c,
        rule.mean_daily_mileage_km,
        rule.workorder_rate,
    )


def select_hierarchical_prior(
    rules: Iterable[PriorPolicyRule],
    profile: FleetCohortProfile,
    cutoff_ts: int,
    preferred_schema_version: str,
) -> PriorPolicyRule:
    """Resolve most specific active prior across cohort hierarchy for cutoff_ts."""
    candidates = [
        r for r in rules if r.effective_from <= cutoff_ts < r.effective_to
    ]
    cohort_3 = f"{profile.chemistry_type}|{profile.climate_zone}|{profile.duty_cycle}"
    cohort_2 = f"{profile.chemistry_type}|{profile.climate_zone}"

    lookup_order = (
        ("chemistry_climate_duty", cohort_3),
        ("chemistry_climate", cohort_2),
        ("global_ev_prior", "GLOBAL"),
    )
    for tier, cohort_key in lookup_order:
        exact_ver = [
            r
            for r in candidates
            if r.tier == tier and r.cohort_key == cohort_key and r.schema_version == preferred_schema_version
        ]
        if exact_ver:
            exact_ver.sort(key=lambda r: (r.effective_from, r.prior_id))
            return exact_ver[-1]
        any_ver = [r for r in candidates if r.tier == tier and r.cohort_key == cohort_key]
        if any_ver:
            any_ver.sort(key=lambda r: (r.effective_from, r.prior_id))
            return any_ver[-1]
    return DEFAULT_GLOBAL_V2


def shrink_blend(empirical: float, prior: float, count: int, prior_strength: float) -> float:
    """Compute Empirical Bayes shrinkage blend: alpha * empirical + (1 - alpha) * prior."""
    if count <= 0:
        return round(prior, 6)
    alpha = count / (count + max(1.0, prior_strength))
    return round(alpha * empirical + (1.0 - alpha) * prior, 6)
