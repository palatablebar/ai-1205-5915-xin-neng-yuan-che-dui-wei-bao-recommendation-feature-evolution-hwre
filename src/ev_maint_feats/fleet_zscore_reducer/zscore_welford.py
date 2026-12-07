"""Welford single-pass numerical accumulator, Chan parallel merge, and cutoff window filter."""

from __future__ import annotations

import math
from typing import Iterable

from ev_maint_feats.fleet_zscore_reducer.contracts import (
    FleetMetricStats,
    MaintWorkOrder,
    WelfordAccumulator,
)
from ev_maint_feats.soh_schema_adapter.contracts import AdaptedSohRecord

ZERO_VARIANCE_EPS = 1e-12
ZSCORE_CLIP = 6.0


def welford_update(acc: WelfordAccumulator, value: float) -> None:
    """Update Welford accumulator in a single pass without naive sum-of-squares."""
    if not math.isfinite(value):
        return
    if acc.count == 0:
        acc.count = 1
        acc.mean = value
        acc.m2 = 0.0
        acc.min_val = value
        acc.max_val = value
        return
    acc.count += 1
    delta = value - acc.mean
    acc.mean += delta / acc.count
    delta2 = value - acc.mean
    acc.m2 += delta * delta2
    if value < acc.min_val:
        acc.min_val = value
    if value > acc.max_val:
        acc.max_val = value


def merge_welford_states(left: WelfordAccumulator, right: WelfordAccumulator) -> WelfordAccumulator:
    """Merge two disjoint Welford accumulators using Chan's numerically stable formula."""
    if left.count == 0:
        return WelfordAccumulator(
            count=right.count,
            mean=right.mean,
            m2=right.m2,
            min_val=right.min_val,
            max_val=right.max_val,
        )
    if right.count == 0:
        return WelfordAccumulator(
            count=left.count,
            mean=left.mean,
            m2=left.m2,
            min_val=left.min_val,
            max_val=left.max_val,
        )
    total = left.count + right.count
    delta = right.mean - left.mean
    merged_mean = left.mean + delta * (right.count / total)
    merged_m2 = left.m2 + right.m2 + (delta * delta) * (left.count * right.count / total)
    return WelfordAccumulator(
        count=total,
        mean=merged_mean,
        m2=merged_m2,
        min_val=min(left.min_val, right.min_val),
        max_val=max(left.max_val, right.max_val),
    )


def safe_zscore(value: float, stats: FleetMetricStats) -> tuple[float, bool]:
    """Compute bounded z-score and return whether zero-variance guard was triggered."""
    if stats.zero_variance_guarded or stats.count < 2 or stats.stddev <= ZERO_VARIANCE_EPS:
        return 0.0, True
    raw_z = (value - stats.mean) / stats.stddev
    if not math.isfinite(raw_z):
        return 0.0, True
    if raw_z > ZSCORE_CLIP:
        return ZSCORE_CLIP, False
    if raw_z < -ZSCORE_CLIP:
        return -ZSCORE_CLIP, False
    return round(raw_z, 8), False


def partition_events_by_window(
    records: Iterable[AdaptedSohRecord],
    cutoff_ts: int,
    lookback_seconds: int | None = None,
) -> tuple[list[AdaptedSohRecord], int, int]:
    """Keep only records strictly within [window_start_ts, cutoff_ts]."""
    window_start = 0 if lookback_seconds is None else max(0, cutoff_ts - max(1, lookback_seconds))
    kept: list[AdaptedSohRecord] = []
    leaked_future = 0
    stale_expired = 0
    for rec in records:
        if rec.event_ts > cutoff_ts:
            leaked_future += 1
            continue
        if rec.event_ts < window_start:
            stale_expired += 1
            continue
        kept.append(rec)
    kept.sort(key=lambda r: (r.fleet_id, r.canonical_vehicle_id, r.event_ts, r.seq_id))
    return kept, leaked_future, stale_expired


def partition_workorders_by_window(
    workorders: Iterable[MaintWorkOrder],
    cutoff_ts: int,
    lookback_seconds: int | None = None,
) -> tuple[list[MaintWorkOrder], int]:
    """Exclude any maintenance work orders created after cutoff_ts to prevent label leakage."""
    window_start = 0 if lookback_seconds is None else max(0, cutoff_ts - max(1, lookback_seconds))
    kept: list[MaintWorkOrder] = []
    leaked_future = 0
    for wo in workorders:
        if wo.created_ts > cutoff_ts:
            leaked_future += 1
            continue
        if wo.created_ts < window_start:
            continue
        kept.append(wo)
    kept.sort(key=lambda w: (w.fleet_id, w.created_ts, w.workorder_id))
    return kept, leaked_future
