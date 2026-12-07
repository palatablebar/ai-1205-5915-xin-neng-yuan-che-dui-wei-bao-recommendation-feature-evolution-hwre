"""M8: Missing-field tolerant maintenance grading for fleet dispatchers.

When BMS telemetry arrives with missing metric slots, this subsystem still
returns a defensible maintenance grade: present measurements are preserved
per field, each metric's fleet baseline counts present values only, ambiguous
criticality is marked ``pending_review`` (待复核) and blocked from regular
scheduling, and a supplemented original message re-graded at the same cutoff
atomically invalidates the previous grade with a new basis receipt.
"""

from ev_maint_feats.maint_grading.contracts import (
    DECISION_ACTIVE,
    DECISION_SUPERSEDED,
    GRADE_CRITICAL,
    GRADE_LABELS_ZH,
    GRADE_NORMAL,
    GRADE_PENDING_REVIEW,
    GRADE_WARNING,
    GRADE_WATCH,
    GradeDecision,
    GradeDecisionNotFoundError,
    GradingBasis,
    GradingInputError,
    GradingPolicy,
    GradingRunResult,
    MetricBaseline,
    MetricObservation,
    MetricBandPolicy,
    PartialTelemetryMessage,
    ROUTING_IMMEDIATE,
    ROUTING_MANUAL_REVIEW,
    ROUTING_PRIORITY,
    ROUTING_REGULAR,
    ROUTING_ROUTINE,
)
from ev_maint_feats.maint_grading.grade_store import GradeDecisionWalStore, grade_key_for
from ev_maint_feats.maint_grading.service import (
    GradingService,
    MaintGradingService,
    MaintenanceGradeService,
    MissingFieldGradingService,
    build_grade_id,
    build_story_checks,
)

__all__ = [
    # Service facade and aliases
    "MaintGradingService",
    "MissingFieldGradingService",
    "MaintenanceGradeService",
    "GradingService",
    "GradeDecisionWalStore",
    "grade_key_for",
    "build_grade_id",
    "build_story_checks",
    # Contracts
    "GradingPolicy",
    "MetricBandPolicy",
    "MetricObservation",
    "MetricBaseline",
    "PartialTelemetryMessage",
    "GradingBasis",
    "GradeDecision",
    "GradingRunResult",
    # Errors
    "GradingInputError",
    "GradeDecisionNotFoundError",
    # Grade / routing vocabulary
    "GRADE_NORMAL",
    "GRADE_WATCH",
    "GRADE_WARNING",
    "GRADE_CRITICAL",
    "GRADE_PENDING_REVIEW",
    "GRADE_LABELS_ZH",
    "DECISION_ACTIVE",
    "DECISION_SUPERSEDED",
    "ROUTING_REGULAR",
    "ROUTING_ROUTINE",
    "ROUTING_PRIORITY",
    "ROUTING_IMMEDIATE",
    "ROUTING_MANUAL_REVIEW",
]
