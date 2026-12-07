"""Service facade for M4 new-fleet cold-start fallback and config_hash cache invalidation."""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from ev_maint_feats.ev_view_version_db.contracts import (
    ViewVersionBinding,
    compute_view_config_hash,
)
from ev_maint_feats.fleet_zscore_reducer.contracts import FleetStatsSnapshot
from ev_maint_feats.new_fleet_coldstart.coldstart_prior import (
    DEFAULT_GLOBAL_V2,
    detect_prior_conflicts,
    normalize_prior_to_canonical_v2,
    select_hierarchical_prior,
    shrink_blend,
    validate_prior_intervals,
)
from ev_maint_feats.new_fleet_coldstart.contracts import (
    ColdStartEstimate,
    FleetCohortProfile,
    PriorPolicyRule,
)


def _initial_v1_binding() -> ViewVersionBinding:
    edges = (0.0, 0.7, 0.8, 0.9, 1.01)
    return ViewVersionBinding(
        view_name="ev_maint_soh_view",
        version_tag="v1",
        revision=1,
        config_hash=compute_view_config_hash(
            "ev_maint_soh_view", "v1", "fraction_v1", edges, "ohm", "percent_0_100"
        ),
        scale_mode="fraction_v1",
        soh_bin_edges=edges,
        dcir_unit="ohm",
        fast_charge_unit="percent_0_100",
        updated_at="1970-01-01T00:00:00Z",
    )


class NewFleetColdStartService:
    """Resolves hierarchical cold-start priors and invalidates cache on view config_hash change."""

    observer_name = "new_fleet_coldstart"

    def __init__(
        self,
        priors: Iterable[PriorPolicyRule | Mapping[str, Any]] | None = None,
        min_samples_for_empirical: int = 15,
        initial_binding: ViewVersionBinding | None = None,
    ) -> None:
        self.min_samples_for_empirical = max(1, int(min_samples_for_empirical))
        self._binding = initial_binding or _initial_v1_binding()
        self._rules: list[PriorPolicyRule] = [DEFAULT_GLOBAL_V2]
        self._prior_cache: dict[tuple[str, int, str], ColdStartEstimate] = {}
        self.invalidated_cache_entries: int = 0
        self.invalidation_events: list[tuple[str, str, int]] = []
        if priors is not None:
            self.register_priors(priors)

    @property
    def active_config_hash(self) -> str:
        return self._binding.config_hash

    @property
    def active_view_version(self) -> str:
        return self._binding.version_tag

    @staticmethod
    def _coerce_rules(priors: Iterable[PriorPolicyRule | Mapping[str, Any]]) -> list[PriorPolicyRule]:
        out: list[PriorPolicyRule] = []
        for item in priors:
            if isinstance(item, PriorPolicyRule):
                out.append(item)
            else:
                out.append(PriorPolicyRule.from_mapping(item))
        return out

    def register_priors(self, priors: Iterable[PriorPolicyRule | Mapping[str, Any]]) -> int:
        """Validate non-overlapping effective intervals and store prior rules."""
        rules = self._coerce_rules(priors)
        validated = validate_prior_intervals(rules)
        self._rules = validated if validated else [DEFAULT_GLOBAL_V2]
        self._prior_cache.clear()
        return len(self._rules)

    @staticmethod
    def inspect_conflicts(priors: Iterable[PriorPolicyRule | Mapping[str, Any]]) -> list[str]:
        """Inspect interval overlaps without raising so degraded pipelines can report them."""
        rules = NewFleetColdStartService._coerce_rules(priors)
        return detect_prior_conflicts(rules)

    def on_view_config_changed(self, binding: ViewVersionBinding, reason: str = "broadcast") -> None:
        """Invalidate cached priors tied to previous config_hash when view evolves/rolls back."""
        if binding.config_hash != self._binding.config_hash:
            evicted = len(self._prior_cache)
            self._prior_cache.clear()
            self.invalidated_cache_entries += evicted
            self.invalidation_events.append((binding.version_tag, binding.config_hash, evicted))
        self._binding = binding

    def estimate_fleet_baseline(
        self,
        fleet_snapshot: FleetStatsSnapshot,
        profile: FleetCohortProfile | Mapping[str, Any] | None = None,
    ) -> ColdStartEstimate:
        """Compute empirical or cold-start shrinkage baseline bound to active config_hash."""
        cohort = (
            profile
            if isinstance(profile, FleetCohortProfile)
            else FleetCohortProfile.from_mapping(fleet_snapshot.fleet_id, profile or {})
        )
        cache_key = (cohort.fleet_id, fleet_snapshot.cutoff_ts, self._binding.config_hash)
        cached = self._prior_cache.get(cache_key)
        if cached is not None and cached.empirical_count == fleet_snapshot.included_event_count:
            return ColdStartEstimate(
                fleet_id=cached.fleet_id,
                view_version=cached.view_version,
                config_hash=cached.config_hash,
                coldstart_fallback_used=cached.coldstart_fallback_used,
                selected_tier=cached.selected_tier,
                selected_prior_id=cached.selected_prior_id,
                empirical_count=cached.empirical_count,
                shrinkage_alpha=cached.shrinkage_alpha,
                blended_soh_pct=cached.blended_soh_pct,
                blended_dcir_mohm=cached.blended_dcir_mohm,
                blended_fast_charge_ratio=cached.blended_fast_charge_ratio,
                blended_temp_delta_c=cached.blended_temp_delta_c,
                blended_daily_mileage_km=cached.blended_daily_mileage_km,
                blended_workorder_rate=cached.blended_workorder_rate,
                cache_hit=True,
            )

        n = fleet_snapshot.included_event_count
        prior_rule = select_hierarchical_prior(
            self._rules,
            profile=cohort,
            cutoff_ts=fleet_snapshot.cutoff_ts,
            preferred_schema_version=self._binding.version_tag,
        )
        p_soh, p_dcir, p_fc, p_temp, p_mile, p_wo = normalize_prior_to_canonical_v2(prior_rule)

        if n >= self.min_samples_for_empirical:
            est = ColdStartEstimate(
                fleet_id=cohort.fleet_id,
                view_version=self._binding.version_tag,
                config_hash=self._binding.config_hash,
                coldstart_fallback_used=False,
                selected_tier="fleet_empirical",
                selected_prior_id="EMPIRICAL-DIRECT",
                empirical_count=n,
                shrinkage_alpha=1.0,
                blended_soh_pct=round(fleet_snapshot.metrics["soh_pct"].mean, 6),
                blended_dcir_mohm=round(fleet_snapshot.metrics["dcir_mohm"].mean, 6),
                blended_fast_charge_ratio=round(fleet_snapshot.metrics["fast_charge_ratio"].mean, 6),
                blended_temp_delta_c=round(fleet_snapshot.metrics["cell_temp_delta_c"].mean, 6),
                blended_daily_mileage_km=round(fleet_snapshot.metrics["daily_mileage_km"].mean, 6),
                blended_workorder_rate=round(fleet_snapshot.prior_workorder_rate, 6),
                cache_hit=False,
            )
        else:
            alpha = round(n / (n + prior_rule.prior_strength), 6) if n > 0 else 0.0
            emp_soh = fleet_snapshot.metrics["soh_pct"].mean if n > 0 else p_soh
            emp_dcir = fleet_snapshot.metrics["dcir_mohm"].mean if n > 0 else p_dcir
            emp_fc = fleet_snapshot.metrics["fast_charge_ratio"].mean if n > 0 else p_fc
            emp_temp = fleet_snapshot.metrics["cell_temp_delta_c"].mean if n > 0 else p_temp
            emp_mile = fleet_snapshot.metrics["daily_mileage_km"].mean if n > 0 else p_mile
            emp_wo = fleet_snapshot.prior_workorder_rate if n > 0 else p_wo

            est = ColdStartEstimate(
                fleet_id=cohort.fleet_id,
                view_version=self._binding.version_tag,
                config_hash=self._binding.config_hash,
                coldstart_fallback_used=True,
                selected_tier=prior_rule.tier,
                selected_prior_id=prior_rule.prior_id,
                empirical_count=n,
                shrinkage_alpha=alpha,
                blended_soh_pct=shrink_blend(emp_soh, p_soh, n, prior_rule.prior_strength),
                blended_dcir_mohm=shrink_blend(emp_dcir, p_dcir, n, prior_rule.prior_strength),
                blended_fast_charge_ratio=shrink_blend(emp_fc, p_fc, n, prior_rule.prior_strength),
                blended_temp_delta_c=shrink_blend(emp_temp, p_temp, n, prior_rule.prior_strength),
                blended_daily_mileage_km=shrink_blend(emp_mile, p_mile, n, prior_rule.prior_strength),
                blended_workorder_rate=shrink_blend(emp_wo, p_wo, n, prior_rule.prior_strength),
                cache_hit=False,
            )

        self._prior_cache[cache_key] = est
        return est
