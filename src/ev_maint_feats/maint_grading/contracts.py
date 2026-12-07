"""Public contracts for M8: missing-field tolerant maintenance grading.

The module answers the dispatcher question "given a BMS message with missing
telemetry fields, what maintenance grade can be defended from the evidence
that actually arrived?" All contracts are deterministic, JSON-serializable
dataclasses so the grading receipt can be persisted to SQLite WAL and
exported atomically.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Mapping

# ---------------------------------------------------------------------------
# Grade levels and routing vocabulary
# ---------------------------------------------------------------------------

GRADE_NORMAL = "normal"
GRADE_WATCH = "watch"
GRADE_WARNING = "warning"
GRADE_CRITICAL = "critical"
GRADE_PENDING_REVIEW = "pending_review"

GRADE_LEVELS: tuple[str, ...] = (
    GRADE_NORMAL,
    GRADE_WATCH,
    GRADE_WARNING,
    GRADE_CRITICAL,
    GRADE_PENDING_REVIEW,
)

# Observed metric band ranks (pending_review is a decision state, not a band).
BAND_RANK: dict[str, int] = {
    "normal": 0,
    "watch": 1,
    "warning": 2,
    "critical": 3,
    "unknown": -1,
    "not_applicable": -1,
}

GRADE_LABELS_ZH: dict[str, str] = {
    GRADE_NORMAL: "正常",
    GRADE_WATCH: "关注",
    GRADE_WARNING: "预警",
    GRADE_CRITICAL: "危急",
    GRADE_PENDING_REVIEW: "待复核",
}

ROUTING_REGULAR = "regular_schedule"
ROUTING_ROUTINE = "routine_inspection"
ROUTING_PRIORITY = "priority_inspection"
ROUTING_IMMEDIATE = "immediate_inspection"
ROUTING_MANUAL_REVIEW = "manual_review"

ROUTING_LABELS_ZH: dict[str, str] = {
    ROUTING_REGULAR: "常规排班",
    ROUTING_ROUTINE: "常规巡检",
    ROUTING_PRIORITY: "优先排检",
    ROUTING_IMMEDIATE: "立即检修",
    ROUTING_MANUAL_REVIEW: "人工复核",
}

DECISION_ACTIVE = "active"
DECISION_SUPERSEDED = "superseded"

OBS_PRESENT = "present"
OBS_MISSING = "missing"
OBS_INVALID = "invalid"

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class GradingError(Exception):
    """Base class for M8 grading failures."""


class GradingInputError(GradingError, ValueError):
    """Request payload cannot be interpreted as a grading request (HTTP 400)."""


class GradeDecisionNotFoundError(GradingError, KeyError):
    """No active grade decision matches the supplement/lookup key (HTTP 404)."""


# ---------------------------------------------------------------------------
# Policy contracts
# ---------------------------------------------------------------------------

DEFAULT_GRADING_POLICY: dict[str, Any] = {
    "policy_name": "missing_field_maint_grading",
    "policy_version": "1.0.0",
    "min_core_metrics_for_clear": 3,
    "critical_gray_fraction": 0.25,
    "z_extreme": 3.0,
    "min_baseline_samples": 2,
    "zscore_clip": 6.0,
    "metrics": [
        {
            "metric": "soh_pct",
            "label_zh": "电池健康度 SOH",
            "raw_fields": ["soh_raw", "soh_pct", "soh", "soh_percent"],
            "unit": "pct",
            "direction": "lower_worse",
            "schema_scaling": "soh",
            "core": True,
            "physical_range": [20.0, 100.0],
            "bands": {"watch": 88.0, "warning": 80.0, "critical": 70.0},
        },
        {
            "metric": "dcir_mohm",
            "label_zh": "直流内阻 DCIR",
            "raw_fields": ["dcir_raw", "dcir_mohm", "dcir", "internal_resistance"],
            "unit": "mohm",
            "direction": "higher_worse",
            "schema_scaling": "dcir",
            "core": True,
            "physical_range": [1.0, 350.0],
            "bands": {"watch": 40.0, "warning": 55.0, "critical": 80.0},
        },
        {
            "metric": "cell_temp_delta_c",
            "label_zh": "电芯最大温差",
            "raw_fields": ["cell_temp_delta_c", "temp_delta_c", "max_cell_temp_delta"],
            "unit": "celsius",
            "direction": "higher_worse",
            "schema_scaling": "none",
            "core": True,
            "physical_range": [0.0, 45.0],
            "bands": {"watch": 6.0, "warning": 9.0, "critical": 12.0},
        },
        {
            "metric": "cell_imbalance_mv",
            "label_zh": "电芯压差",
            "raw_fields": ["cell_imbalance_mv", "cell_imbalance", "imbalance_mv"],
            "unit": "mv",
            "direction": "higher_worse",
            "schema_scaling": "none",
            "core": True,
            "physical_range": [0.0, 500.0],
            "bands": {"watch": 25.0, "warning": 40.0, "critical": 60.0},
        },
        {
            "metric": "fast_charge_ratio",
            "label_zh": "历史快充占比",
            "raw_fields": ["fast_charge_raw", "fast_charge_ratio", "fast_charge"],
            "unit": "ratio",
            "direction": "higher_worse",
            "schema_scaling": "fast_charge",
            "core": False,
            "physical_range": [0.0, 1.0],
            "bands": {"watch": 0.6, "warning": 0.75, "critical": 0.9},
        },
        {
            "metric": "daily_mileage_km",
            "label_zh": "日均行驶里程",
            "raw_fields": ["daily_mileage_km", "mileage_km", "daily_mileage"],
            "unit": "km",
            "direction": "higher_worse",
            "schema_scaling": "none",
            "core": False,
            "physical_range": [0.0, 5000.0],
            "bands": {"watch": 250.0, "warning": 350.0, "critical": 450.0},
        },
    ],
    "routing_by_grade": {
        GRADE_NORMAL: ROUTING_REGULAR,
        GRADE_WATCH: ROUTING_ROUTINE,
        GRADE_WARNING: ROUTING_PRIORITY,
        GRADE_CRITICAL: ROUTING_IMMEDIATE,
        GRADE_PENDING_REVIEW: ROUTING_MANUAL_REVIEW,
    },
    "routing_labels_zh": dict(ROUTING_LABELS_ZH),
    "regular_scheduling_allowed_grades": [GRADE_NORMAL, GRADE_WATCH],
}


@dataclass(frozen=True)
class MetricBandPolicy:
    """Threshold bands and field mapping for one graded metric."""

    metric: str
    label_zh: str
    raw_fields: tuple[str, ...]
    unit: str
    direction: str  # "lower_worse" | "higher_worse"
    schema_scaling: str  # "soh" | "dcir" | "fast_charge" | "none"
    core: bool
    physical_low: float
    physical_high: float
    band_watch: float
    band_warning: float
    band_critical: float

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "MetricBandPolicy":
        bands = data.get("bands") or {}
        rng = data.get("physical_range") or [0.0, float("inf")]
        return cls(
            metric=str(data["metric"]),
            label_zh=str(data.get("label_zh") or data["metric"]),
            raw_fields=tuple(str(f) for f in data.get("raw_fields") or [data["metric"]]),
            unit=str(data.get("unit") or ""),
            direction=str(data.get("direction") or "higher_worse"),
            schema_scaling=str(data.get("schema_scaling") or "none"),
            core=bool(data.get("core", False)),
            physical_low=float(rng[0]),
            physical_high=float(rng[1]),
            band_watch=float(bands.get("watch", 0.0)),
            band_warning=float(bands.get("warning", 0.0)),
            band_critical=float(bands.get("critical", 0.0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "label_zh": self.label_zh,
            "raw_fields": list(self.raw_fields),
            "unit": self.unit,
            "direction": self.direction,
            "schema_scaling": self.schema_scaling,
            "core": self.core,
            "physical_range": [self.physical_low, self.physical_high],
            "bands": {
                "watch": self.band_watch,
                "warning": self.band_warning,
                "critical": self.band_critical,
            },
        }


@dataclass(frozen=True)
class GradingPolicy:
    """Deterministic grading policy with content fingerprint."""

    policy_name: str
    policy_version: str
    min_core_metrics_for_clear: int
    critical_gray_fraction: float
    z_extreme: float
    min_baseline_samples: int
    zscore_clip: float
    metrics: tuple[MetricBandPolicy, ...]
    routing_by_grade: dict[str, str]
    routing_labels_zh: dict[str, str]
    regular_scheduling_allowed_grades: tuple[str, ...]

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> "GradingPolicy":
        base = DEFAULT_GRADING_POLICY
        data = data or {}
        metrics_raw = data.get("metrics")
        metrics = tuple(
            MetricBandPolicy.from_mapping(item)
            for item in (metrics_raw if metrics_raw is not None else base["metrics"])
        )
        routing = dict(base["routing_by_grade"])
        routing.update(dict(data.get("routing_by_grade") or {}))
        labels = dict(base["routing_labels_zh"])
        labels.update(dict(data.get("routing_labels_zh") or {}))
        allowed = tuple(
            str(g)
            for g in (
                data.get("regular_scheduling_allowed_grades")
                or base["regular_scheduling_allowed_grades"]
            )
        )
        return cls(
            policy_name=str(data.get("policy_name") or base["policy_name"]),
            policy_version=str(data.get("policy_version") or base["policy_version"]),
            min_core_metrics_for_clear=int(
                data.get("min_core_metrics_for_clear", base["min_core_metrics_for_clear"])
            ),
            critical_gray_fraction=float(
                data.get("critical_gray_fraction", base["critical_gray_fraction"])
            ),
            z_extreme=float(data.get("z_extreme", base["z_extreme"])),
            min_baseline_samples=int(
                data.get("min_baseline_samples", base["min_baseline_samples"])
            ),
            zscore_clip=float(data.get("zscore_clip", base["zscore_clip"])),
            metrics=metrics,
            routing_by_grade=routing,
            routing_labels_zh=labels,
            regular_scheduling_allowed_grades=allowed,
        )

    @classmethod
    def default(cls) -> "GradingPolicy":
        return cls.from_mapping(DEFAULT_GRADING_POLICY)

    def metric(self, metric_name: str) -> MetricBandPolicy:
        for item in self.metrics:
            if item.metric == metric_name:
                return item
        raise KeyError(f"Unknown grading metric: {metric_name}")

    @property
    def core_metrics(self) -> tuple[MetricBandPolicy, ...]:
        return tuple(m for m in self.metrics if m.core)

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_name": self.policy_name,
            "policy_version": self.policy_version,
            "min_core_metrics_for_clear": self.min_core_metrics_for_clear,
            "critical_gray_fraction": self.critical_gray_fraction,
            "z_extreme": self.z_extreme,
            "min_baseline_samples": self.min_baseline_samples,
            "zscore_clip": self.zscore_clip,
            "metrics": [m.to_dict() for m in self.metrics],
            "routing_by_grade": dict(self.routing_by_grade),
            "routing_labels_zh": dict(self.routing_labels_zh),
            "regular_scheduling_allowed_grades": list(self.regular_scheduling_allowed_grades),
        }

    @property
    def policy_hash(self) -> str:
        serialized = json.dumps(
            self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Parsed observations and baselines
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MetricObservation:
    """One metric slot of a message: present+valid, missing, or invalid."""

    metric: str
    label_zh: str
    raw_field: str | None
    status: str
    raw_value: Any
    value: float | None
    unit: str
    reason: str = ""
    band: str = "unknown"
    gray_zone: bool = False
    zscore: float | None = None
    zscore_clipped: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "label_zh": self.label_zh,
            "raw_field": self.raw_field,
            "status": self.status,
            "raw_value": self.raw_value,
            "value": self.value,
            "unit": self.unit,
            "reason": self.reason,
            "band": self.band,
            "gray_zone": self.gray_zone,
            "zscore": self.zscore,
            "zscore_clipped": self.zscore_clipped,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MetricObservation":
        return cls(
            metric=str(data["metric"]),
            label_zh=str(data.get("label_zh") or data["metric"]),
            raw_field=data.get("raw_field"),
            status=str(data["status"]),
            raw_value=data.get("raw_value"),
            value=data.get("value"),
            unit=str(data.get("unit") or ""),
            reason=str(data.get("reason") or ""),
            band=str(data.get("band") or "unknown"),
            gray_zone=bool(data.get("gray_zone", False)),
            zscore=data.get("zscore"),
            zscore_clipped=data.get("zscore_clipped"),
        )


@dataclass(frozen=True)
class PartialTelemetryMessage:
    """A tolerant parse of one raw BMS message: every metric slot retained."""

    seq_id: str
    fleet_id: str
    vehicle_id: str
    event_ts: int
    schema_version: str
    observations: tuple[MetricObservation, ...]
    identity_tokens: tuple[str, ...]
    raw: dict[str, Any]
    alias_cluster_size: int = 1

    def observation(self, metric: str) -> MetricObservation | None:
        for obs in self.observations:
            if obs.metric == metric:
                return obs
        return None

    @property
    def present_metrics(self) -> tuple[str, ...]:
        return tuple(o.metric for o in self.observations if o.status == OBS_PRESENT)

    @property
    def missing_metrics(self) -> tuple[str, ...]:
        return tuple(o.metric for o in self.observations if o.status == OBS_MISSING)

    @property
    def invalid_metrics(self) -> tuple[str, ...]:
        return tuple(o.metric for o in self.observations if o.status == OBS_INVALID)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_id": self.seq_id,
            "fleet_id": self.fleet_id,
            "vehicle_id": self.vehicle_id,
            "event_ts": self.event_ts,
            "schema_version": self.schema_version,
            "alias_cluster_size": self.alias_cluster_size,
            "identity_tokens": list(self.identity_tokens),
            "present_metrics": list(self.present_metrics),
            "missing_metrics": list(self.missing_metrics),
            "invalid_metrics": list(self.invalid_metrics),
            "observations": [o.to_dict() for o in self.observations],
            "raw": self.raw,
        }


@dataclass(frozen=True)
class MetricBaseline:
    """Per-metric fleet baseline computed over present values only."""

    metric: str
    unit: str
    count: int
    mean: float | None
    stddev: float | None
    min_value: float | None
    max_value: float | None
    median: float | None
    missing_count: int = 0
    invalid_count: int = 0
    population_size: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "unit": self.unit,
            "count": self.count,
            "mean": _round8(self.mean),
            "stddev": _round8(self.stddev),
            "min_value": self.min_value,
            "max_value": self.max_value,
            "median": _round8(self.median),
            "missing_count": self.missing_count,
            "invalid_count": self.invalid_count,
            "population_size": self.population_size,
            "baseline_rule": "present_values_only__missing_excluded",
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MetricBaseline":
        return cls(
            metric=str(data["metric"]),
            unit=str(data.get("unit") or ""),
            count=int(data.get("count", 0)),
            mean=data.get("mean"),
            stddev=data.get("stddev"),
            min_value=data.get("min_value"),
            max_value=data.get("max_value"),
            median=data.get("median"),
            missing_count=int(data.get("missing_count", 0)),
            invalid_count=int(data.get("invalid_count", 0)),
            population_size=int(data.get("population_size", 0)),
        )


def _round8(value: float | None) -> float | None:
    return None if value is None else round(float(value), 8)


# ---------------------------------------------------------------------------
# Basis and decision
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GradingRuleHit:
    """One deterministic rule fired while grading a message."""

    rule_id: str
    severity: str
    metric: str | None
    message_zh: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "metric": self.metric,
            "message_zh": self.message_zh,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "GradingRuleHit":
        return cls(
            rule_id=str(data["rule_id"]),
            severity=str(data.get("severity") or "info"),
            metric=data.get("metric"),
            message_zh=str(data.get("message_zh") or ""),
            detail=dict(data.get("detail") or {}),
        )


@dataclass(frozen=True)
class GradingBasis:
    """Human/auditor-readable grading basis attached to every decision receipt."""

    grade_level: str
    rationale_zh: str
    rules_fired: tuple[GradingRuleHit, ...]
    uncertainty_reasons: tuple[dict[str, Any], ...]
    observations: tuple[MetricObservation, ...]
    baselines: tuple[MetricBaseline, ...]
    coverage: dict[str, Any]
    source_message: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "grade_level": self.grade_level,
            "grade_label_zh": GRADE_LABELS_ZH.get(self.grade_level, self.grade_level),
            "rationale_zh": self.rationale_zh,
            "rules_fired": [r.to_dict() for r in self.rules_fired],
            "uncertainty_reasons": [dict(r) for r in self.uncertainty_reasons],
            "coverage": dict(self.coverage),
            "observations": [o.to_dict() for o in self.observations],
            "baselines": [b.to_dict() for b in self.baselines],
            "source_message": dict(self.source_message),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "GradingBasis":
        return cls(
            grade_level=str(data["grade_level"]),
            rationale_zh=str(data.get("rationale_zh") or ""),
            rules_fired=tuple(
                GradingRuleHit.from_dict(item) for item in data.get("rules_fired") or []
            ),
            uncertainty_reasons=tuple(dict(item) for item in data.get("uncertainty_reasons") or []),
            observations=tuple(
                MetricObservation.from_dict(item) for item in data.get("observations") or []
            ),
            baselines=tuple(
                MetricBaseline.from_dict(item) for item in data.get("baselines") or []
            ),
            coverage=dict(data.get("coverage") or {}),
            source_message=dict(data.get("source_message") or {}),
        )


@dataclass(frozen=True)
class GradeDecision:
    """One immutable maintenance grade for (fleet, vehicle, cutoff)."""

    grade_id: str
    grade_key: str
    fleet_id: str
    vehicle_id: str
    cutoff_ts: int
    revision: int
    grade_level: str
    grade_label_zh: str
    routing: str
    routing_label_zh: str
    regular_scheduling_allowed: bool
    schedule_blocked: bool
    decision_status: str
    policy_hash: str
    evidence_digest: str
    source_message_ids: tuple[str, ...]
    basis: GradingBasis
    created_at: str
    superseded_by: str | None = None
    superseded_at: str | None = None
    superseded_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "grade_id": self.grade_id,
            "grade_key": self.grade_key,
            "fleet_id": self.fleet_id,
            "vehicle_id": self.vehicle_id,
            "cutoff_ts": self.cutoff_ts,
            "revision": self.revision,
            "grade_level": self.grade_level,
            "grade_label_zh": self.grade_label_zh,
            "routing": self.routing,
            "routing_label_zh": self.routing_label_zh,
            "regular_scheduling_allowed": self.regular_scheduling_allowed,
            "schedule_blocked": self.schedule_blocked,
            "decision_status": self.decision_status,
            "policy_hash": self.policy_hash,
            "evidence_digest": self.evidence_digest,
            "source_message_ids": list(self.source_message_ids),
            "created_at": self.created_at,
            "superseded_by": self.superseded_by,
            "superseded_at": self.superseded_at,
            "superseded_reason": self.superseded_reason,
            "basis": self.basis.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "GradeDecision":
        return cls(
            grade_id=str(data["grade_id"]),
            grade_key=str(data["grade_key"]),
            fleet_id=str(data["fleet_id"]),
            vehicle_id=str(data["vehicle_id"]),
            cutoff_ts=int(data["cutoff_ts"]),
            revision=int(data.get("revision", 1)),
            grade_level=str(data["grade_level"]),
            grade_label_zh=str(data.get("grade_label_zh") or ""),
            routing=str(data["routing"]),
            routing_label_zh=str(data.get("routing_label_zh") or ""),
            regular_scheduling_allowed=bool(data.get("regular_scheduling_allowed")),
            schedule_blocked=bool(data.get("schedule_blocked")),
            decision_status=str(data.get("decision_status", DECISION_ACTIVE)),
            policy_hash=str(data.get("policy_hash") or ""),
            evidence_digest=str(data.get("evidence_digest") or ""),
            source_message_ids=tuple(data.get("source_message_ids") or ()),
            basis=GradingBasis.from_dict(data.get("basis") or {}),
            created_at=str(data.get("created_at") or ""),
            superseded_by=data.get("superseded_by"),
            superseded_at=data.get("superseded_at"),
            superseded_reason=data.get("superseded_reason"),
        )


@dataclass(frozen=True)
class GradingRunResult:
    """Outcome of one feature-pack grading update at a cutoff point."""

    fleet_id: str
    cutoff_ts: int
    policy_hash: str
    decisions: tuple[GradeDecision, ...]
    invalidated: tuple[dict[str, Any], ...]
    rejected_messages: tuple[dict[str, Any], ...]
    leaked_future_messages: int
    summary: dict[str, Any]
    supplement_info: dict[str, Any] | None = None
    export: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "fleet_id": self.fleet_id,
            "cutoff_ts": self.cutoff_ts,
            "policy_hash": self.policy_hash,
            "decision_count": len(self.decisions),
            "decisions": [d.to_dict() for d in self.decisions],
            "invalidated": [dict(item) for item in self.invalidated],
            "rejected_messages": [dict(item) for item in self.rejected_messages],
            "leaked_future_messages": self.leaked_future_messages,
            "summary": dict(self.summary),
            "supplement_info": dict(self.supplement_info) if self.supplement_info else None,
            "receipt_export": dict(self.export) if self.export else None,
        }
