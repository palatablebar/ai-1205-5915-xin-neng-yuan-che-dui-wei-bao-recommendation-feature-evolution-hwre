"""Per-metric fleet baseline built from present values only.

For every metric the baseline accumulator counts exactly the messages that
carried a valid finite measurement for that metric. Missing slots and invalid
readings are counted separately but never enter mean/variance/sample count, so
a missing field can neither become zero nor silently shrink the baseline.
"""

from __future__ import annotations

import math
from typing import Iterable, Mapping

from ev_maint_feats.maint_grading.contracts import (
    OBS_INVALID,
    OBS_MISSING,
    OBS_PRESENT,
    GradingPolicy,
    MetricBaseline,
    PartialTelemetryMessage,
)


class _WelfordAccumulator:
    """Single-pass Welford mean/variance with min/max tracking."""

    __slots__ = ("count", "mean", "m2", "min_value", "max_value")

    def __init__(self) -> None:
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0
        self.min_value: float | None = None
        self.max_value: float | None = None

    def update(self, value: float) -> None:
        if not math.isfinite(value):
            return
        if self.count == 0:
            self.count = 1
            self.mean = value
            self.m2 = 0.0
            self.min_value = value
            self.max_value = value
            return
        self.count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        delta2 = value - self.mean
        self.m2 += delta * delta2
        self.min_value = value if self.min_value is None else min(self.min_value, value)
        self.max_value = value if self.max_value is None else max(self.max_value, value)

    @property
    def stddev(self) -> float | None:
        if self.count < 2:
            return None
        variance = self.m2 / (self.count - 1)  # sample stddev
        return math.sqrt(max(0.0, variance))


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def compute_metric_baselines(
    messages: Iterable[PartialTelemetryMessage],
    policy: GradingPolicy,
) -> dict[str, MetricBaseline]:
    """Compute one baseline per policy metric across the fleet observation set."""
    message_list = list(messages)
    baselines: dict[str, MetricBaseline] = {}

    for metric_policy in policy.metrics:
        acc = _WelfordAccumulator()
        values: list[float] = []
        missing_count = 0
        invalid_count = 0
        for message in message_list:
            obs = message.observation(metric_policy.metric)
            if obs is None:
                # The parser always emits a slot for every policy metric; this is
                # a defensive branch for externally constructed messages.
                missing_count += 1
                continue
            if obs.status == OBS_PRESENT and obs.value is not None:
                acc.update(obs.value)
                values.append(obs.value)
            elif obs.status == OBS_MISSING:
                missing_count += 1
            elif obs.status == OBS_INVALID:
                invalid_count += 1
            else:
                missing_count += 1

        baselines[metric_policy.metric] = MetricBaseline(
            metric=metric_policy.metric,
            unit=metric_policy.unit,
            count=acc.count,
            mean=round(acc.mean, 8) if acc.count else None,
            stddev=round(acc.stddev, 8) if acc.stddev is not None else None,
            min_value=acc.min_value,
            max_value=acc.max_value,
            median=_median(values),
            missing_count=missing_count,
            invalid_count=invalid_count,
            population_size=len(message_list),
        )
    return baselines


def zscore_against_baseline(value: float, baseline: MetricBaseline, clip: float = 6.0) -> tuple[float | None, float | None, bool]:
    """Return (raw_z, clipped_z, guarded) with zero-variance/sample guards."""
    if baseline.count < 2 or baseline.stddev is None or baseline.stddev <= 1e-12:
        return None, 0.0, True
    raw_z = (value - (baseline.mean or 0.0)) / baseline.stddev
    if not math.isfinite(raw_z):
        return None, 0.0, True
    clipped = max(-clip, min(clip, raw_z))
    return round(raw_z, 8), round(clipped, 8), False


def baselines_from_dicts(data: Mapping[str, Mapping[str, Any]] | None) -> dict[str, MetricBaseline]:
    """Reconstruct baselines from a prior receipt's serialized basis."""
    if not data:
        return {}
    return {metric: MetricBaseline.from_dict(item) for metric, item in data.items()}
