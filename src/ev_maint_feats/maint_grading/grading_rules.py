"""Deterministic evidence-to-grade decision rules for missing-field messages.

Decision order (all explicit and auditable in ``GradingBasis.rules_fired``):

1. A present valid reading in any metric's critical band is decisive: the
   grade is ``critical`` even when other slots are missing (measured evidence
   must not be discarded and a confirmed critical signal is never downgraded).
2. Otherwise, if the evidence cannot reliably exclude criticality, the result
   is ``pending_review`` (待复核) and must enter the manual-review queue:
   - fewer than ``min_core_metrics_for_clear`` core safety metrics have valid
     readings (coverage gap);
   - a core reading sits in the critical gray zone between warning and
     critical thresholds (boundary ambiguity).
3. Otherwise the grade is the worst observed band: warning / watch / normal.

Missing slots are only reported as coverage facts; they are never imputed and
never counted in a metric baseline.
"""

from __future__ import annotations

from typing import Any

from ev_maint_feats.maint_grading.baseline import zscore_against_baseline
from ev_maint_feats.maint_grading.contracts import (
    BAND_RANK,
    GRADE_CRITICAL,
    GRADE_LABELS_ZH,
    GRADE_NORMAL,
    GRADE_PENDING_REVIEW,
    GRADE_WARNING,
    GRADE_WATCH,
    OBS_PRESENT,
    GradingBasis,
    GradingPolicy,
    GradingRuleHit,
    MetricBaseline,
    MetricObservation,
    MetricBandPolicy,
    PartialTelemetryMessage,
    ROUTING_MANUAL_REVIEW,
    ROUTING_REGULAR,
)


def classify_band(value: float, policy: MetricBandPolicy) -> str:
    """Map a canonical value to normal/watch/warning/critical by direction."""
    if policy.direction == "lower_worse":
        if value < policy.band_critical:
            return GRADE_CRITICAL
        if value < policy.band_warning:
            return GRADE_WARNING
        if value < policy.band_watch:
            return GRADE_WATCH
        return GRADE_NORMAL
    # higher_worse
    if value >= policy.band_critical:
        return GRADE_CRITICAL
    if value >= policy.band_warning:
        return GRADE_WARNING
    if value >= policy.band_watch:
        return GRADE_WATCH
    return GRADE_NORMAL


def in_critical_gray_zone(value: float, policy: MetricBandPolicy, fraction: float) -> bool:
    """True when a warning-band value is within ``fraction`` of the critical edge."""
    fraction = max(0.0, min(1.0, float(fraction)))
    if policy.direction == "lower_worse":
        if not (policy.band_critical <= value < policy.band_warning):
            return False
        width = policy.band_warning - policy.band_critical
        return width > 0 and (value - policy.band_critical) <= fraction * width
    if not (policy.band_warning <= value < policy.band_critical):
        return False
    width = policy.band_critical - policy.band_warning
    return width > 0 and (policy.band_critical - value) <= fraction * width


def _fmt(value: float | None) -> str:
    if value is None:
        return "无有效读数"
    if abs(value) >= 100:
        return f"{value:.1f}"
    if abs(value) >= 10:
        return f"{value:.2f}"
    return f"{value:.3f}".rstrip("0").rstrip(".")


def enrich_observations(
    message: PartialTelemetryMessage,
    policy: GradingPolicy,
    baselines: dict[str, MetricBaseline],
) -> tuple[tuple[MetricObservation, ...], list[GradingRuleHit], list[dict[str, Any]]]:
    """Attach bands, gray flags and fleet z-scores to every observation."""
    enriched: list[MetricObservation] = []
    rules: list[GradingRuleHit] = []
    uncertainty: list[dict[str, Any]] = []

    for obs in message.observations:
        metric_policy = policy.metric(obs.metric)
        if obs.status != OBS_PRESENT or obs.value is None:
            enriched.append(obs)
            continue

        band = classify_band(obs.value, metric_policy)
        gray = band == GRADE_WARNING and in_critical_gray_zone(
            obs.value, metric_policy, policy.critical_gray_fraction
        )
        baseline = baselines.get(obs.metric)
        z_raw = z_clipped = None
        guarded = True
        if baseline is not None:
            z_raw, z_clipped, guarded = zscore_against_baseline(
                obs.value, baseline, clip=policy.zscore_clip
            )

        enriched.append(
            MetricObservation(
                metric=obs.metric,
                label_zh=obs.label_zh,
                raw_field=obs.raw_field,
                status=obs.status,
                raw_value=obs.raw_value,
                value=obs.value,
                unit=obs.unit,
                reason=obs.reason,
                band=band,
                gray_zone=gray,
                zscore=z_raw,
                zscore_clipped=z_clipped,
            )
        )

        if band == GRADE_CRITICAL:
            rules.append(
                GradingRuleHit(
                    rule_id=f"R-CRITICAL-{obs.metric}",
                    severity=GRADE_CRITICAL,
                    metric=obs.metric,
                    message_zh=(
                        f"{metric_policy.label_zh}实测 {_fmt(obs.value)}{obs.unit} "
                        f"达到危急阈值 {_fmt(metric_policy.band_critical)}{obs.unit}，"
                        f"证据明确指向危急。"
                    ),
                    detail={
                        "value": obs.value,
                        "threshold": metric_policy.band_critical,
                        "direction": metric_policy.direction,
                        "raw_field": obs.raw_field,
                        "fleet_zscore_clipped": z_clipped,
                    },
                )
            )
        elif band == GRADE_WARNING:
            rules.append(
                GradingRuleHit(
                    rule_id=f"R-WARNING-{obs.metric}",
                    severity=GRADE_WARNING,
                    metric=obs.metric,
                    message_zh=(
                        f"{metric_policy.label_zh}实测 {_fmt(obs.value)}{obs.unit} "
                        f"进入预警区间（预警线 {_fmt(metric_policy.band_warning)}"
                        f"{obs.unit}，危急线 {_fmt(metric_policy.band_critical)}{obs.unit}）。"
                    ),
                    detail={
                        "value": obs.value,
                        "warning_threshold": metric_policy.band_warning,
                        "critical_threshold": metric_policy.band_critical,
                        "gray_zone": gray,
                        "fleet_zscore_clipped": z_clipped,
                    },
                )
            )
            if gray and metric_policy.core:
                uncertainty.append(
                    {
                        "rule_id": f"R-CRITICAL-GRAY-{obs.metric}",
                        "metric": obs.metric,
                        "reason": "critical_gray_zone",
                        "message_zh": (
                            f"{metric_policy.label_zh} {_fmt(obs.value)}{obs.unit} 紧邻危急线 "
                            f"{_fmt(metric_policy.band_critical)}{obs.unit}，"
                            "边界读数无法可靠区分预警与危急。"
                        ),
                        "detail": {
                            "value": obs.value,
                            "critical_edge": metric_policy.band_critical,
                            "warning_edge": metric_policy.band_warning,
                            "gray_fraction": policy.critical_gray_fraction,
                        },
                    }
                )
        elif band == GRADE_WATCH:
            rules.append(
                GradingRuleHit(
                    rule_id=f"R-WATCH-{obs.metric}",
                    severity=GRADE_WATCH,
                    metric=obs.metric,
                    message_zh=(
                        f"{metric_policy.label_zh}实测 {_fmt(obs.value)}{obs.unit} "
                        f"超过关注线 {_fmt(metric_policy.band_watch)}{obs.unit}，需跟踪。"
                    ),
                    detail={
                        "value": obs.value,
                        "watch_threshold": metric_policy.band_watch,
                        "fleet_zscore_clipped": z_clipped,
                    },
                )
            )

        # Fleet-baseline extreme deviation is supporting evidence; a conflict
        # between absolute band and fleet-relative extremity is recorded.
        if (
            metric_policy.core
            and z_clipped is not None
            and abs(z_clipped) >= policy.z_extreme
            and band in (GRADE_NORMAL, GRADE_WATCH)
        ):
            rules.append(
                GradingRuleHit(
                    rule_id=f"R-BASELINE-EXTREME-{obs.metric}",
                    severity=GRADE_WATCH,
                    metric=obs.metric,
                    message_zh=(
                        f"{metric_policy.label_zh}偏离车队基线 {z_clipped:.2f} 个标准差"
                        f"（基线 n={baseline.count if baseline else 0}），"
                        "绝对阈值尚未越线，作为恶化趋势佐证。"
                    ),
                    detail={
                        "zscore_clipped": z_clipped,
                        "baseline_count": baseline.count if baseline else 0,
                        "baseline_mean": baseline.mean if baseline else None,
                        "baseline_stddev": baseline.stddev if baseline else None,
                    },
                )
            )

    return tuple(enriched), rules, uncertainty


def _coverage(message: PartialTelemetryMessage, policy: GradingPolicy) -> dict[str, Any]:
    core_metrics = policy.core_metrics
    core_present = tuple(
        m.metric
        for m in core_metrics
        if (obs := message.observation(m.metric)) is not None and obs.status == OBS_PRESENT
    )
    core_missing = tuple(
        m.metric
        for m in core_metrics
        if (obs := message.observation(m.metric)) is None or obs.status != OBS_PRESENT
    )
    all_present = message.present_metrics
    return {
        "core_total": len(core_metrics),
        "core_present_count": len(core_present),
        "core_present": list(core_present),
        "core_missing": list(core_missing),
        "min_required": policy.min_core_metrics_for_clear,
        "all_present_metrics": list(all_present),
        "missing_metrics": list(message.missing_metrics),
        "invalid_metrics": list(message.invalid_metrics),
        "has_any_measurement": len(all_present) > 0,
    }


def decide_grade(
    message: PartialTelemetryMessage,
    policy: GradingPolicy,
    baselines: dict[str, MetricBaseline],
) -> GradingBasis:
    """Run the deterministic decision procedure and return the full basis."""
    observations, rules, uncertainty = enrich_observations(message, policy, baselines)
    coverage = _coverage(message, policy)

    critical_hits = [r for r in rules if r.rule_id.startswith("R-CRITICAL-")]
    coverage_gap = coverage["core_present_count"] < policy.min_core_metrics_for_clear

    # Rule R-COVERAGE-GAP: not enough core evidence to exclude criticality.
    if coverage_gap:
        missing_labels = [
            policy.metric(name).label_zh for name in coverage["core_missing"]
        ] or ["全部核心指标"]
        uncertainty.insert(
            0,
            {
                "rule_id": "R-COVERAGE-GAP",
                "metric": None,
                "reason": "core_coverage_insufficient",
                "message_zh": (
                    f"核心安全指标仅 {coverage['core_present_count']}/"
                    f"{coverage['core_total']} 项有有效实测（要求至少 "
                    f"{policy.min_core_metrics_for_clear} 项），缺测："
                    f"{'、'.join(missing_labels)}；现有证据无法排除危急可能。"
                ),
                "detail": {
                    "core_present_count": coverage["core_present_count"],
                    "core_total": coverage["core_total"],
                    "min_required": policy.min_core_metrics_for_clear,
                    "core_missing": coverage["core_missing"],
                },
            },
        )

    if critical_hits:
        level = GRADE_CRITICAL
        hit_names = "、".join(h.message_zh.split("实测")[0] for h in critical_hits)
        rationale = (
            f"凭报文内 {len(critical_hits)} 项达到危急阈值的实测指标直接定级「危急」"
            f"（{hit_names}）；其余缺项不影响该明确结论，但需在复核时补齐。"
            f"调度动作：{policy.routing_labels_zh.get(policy.routing_by_grade[level], '立即检修')}。"
        )
    elif uncertainty:
        level = GRADE_PENDING_REVIEW
        reason_texts = [
            str(item.get("message_zh") or item.get("reason") or "").rstrip("。；;")
            for item in uncertainty
        ]
        reasons = "；".join(text for text in reason_texts if text)
        rationale = (
            "现有实测证据不足以可靠区分预警与危急：" + reasons +
            "。按缺项分级策略定级「待复核」，转人工复核队列，"
            "不得进入常规排班；原报文补齐后须以同一截止点重新特征更新并使本分级失效。"
        )
        rules.append(
            GradingRuleHit(
                rule_id="R-PENDING-REVIEW",
                severity=GRADE_PENDING_REVIEW,
                metric=None,
                message_zh="证据不足或处于危急灰区，结果标记待复核并阻断常规排班。",
                detail={"uncertainty_rule_ids": [u["rule_id"] for u in uncertainty]},
            )
        )
    else:
        observed_bands = [
            obs.band
            for obs in observations
            if obs.status == OBS_PRESENT and obs.band in BAND_RANK and obs.band != "unknown"
        ]
        worst = max(observed_bands, key=lambda band: BAND_RANK[band], default=GRADE_NORMAL)
        level = worst if worst in (GRADE_NORMAL, GRADE_WATCH, GRADE_WARNING) else GRADE_NORMAL
        if level == GRADE_NORMAL:
            rationale = (
                f"全部 {coverage['core_present_count']}/{coverage['core_total']} 项核心指标"
                "实测均在正常区间且覆盖度满足要求，定级「正常」，可按常规排班。"
            )
        elif level == GRADE_WATCH:
            watch_metrics = [r.metric for r in rules if r.rule_id.startswith("R-WATCH-")]
            rationale = (
                f"实测指标 {('、'.join(watch_metrics) if watch_metrics else '若干')} "
                "触发关注阈值，无预警/危急信号且核心覆盖充分，定级「关注」，"
                "纳入常规巡检跟踪。"
            )
        else:
            warn_metrics = [r.metric for r in rules if r.rule_id.startswith("R-WARNING-")]
            rationale = (
                f"实测指标 {('、'.join(warn_metrics) if warn_metrics else '若干')} "
                "进入预警区间，未触发危急阈值且无灰区歧义，定级「预警」，优先排检。"
            )

    return GradingBasis(
        grade_level=level,
        rationale_zh=rationale,
        rules_fired=tuple(rules),
        uncertainty_reasons=tuple(uncertainty),
        observations=observations,
        baselines=tuple(baselines.get(m.metric) or _empty_baseline(m) for m in policy.metrics),
        coverage=coverage,
        source_message=dict(message.raw),
    )


def _empty_baseline(metric_policy: MetricBandPolicy) -> MetricBaseline:
    return MetricBaseline(metric=metric_policy.metric, unit=metric_policy.unit, count=0)


def routing_for_grade(policy: GradingPolicy, grade_level: str) -> tuple[str, str, bool]:
    """Return (routing key, Chinese routing label, regular-scheduling allowed)."""
    routing = policy.routing_by_grade.get(grade_level, ROUTING_MANUAL_REVIEW)
    label = policy.routing_labels_zh.get(routing, routing)
    regular_allowed = grade_level in policy.regular_scheduling_allowed_grades
    if grade_level == GRADE_PENDING_REVIEW:
        routing = ROUTING_MANUAL_REVIEW
        label = policy.routing_labels_zh.get(ROUTING_MANUAL_REVIEW, "人工复核")
        regular_allowed = False
    if grade_level == GRADE_NORMAL and routing == ROUTING_REGULAR:
        regular_allowed = True
    return routing, label, regular_allowed


def grade_label_zh(level: str) -> str:
    return GRADE_LABELS_ZH.get(level, level)
