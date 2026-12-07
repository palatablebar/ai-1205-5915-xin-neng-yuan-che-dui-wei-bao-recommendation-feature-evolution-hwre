"""Compatibility facade for the missing-field maintenance grading subsystem.

The canonical implementation lives in :mod:`ev_maint_feats.maint_grading`
(M8). This module re-exports its public API so callers may import either name.
"""

from ev_maint_feats.maint_grading import (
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
    GradingService,
    MaintGradingService,
    MaintenanceGradeService,
    MetricBaseline,
    MetricObservation,
    MissingFieldGradingService,
    build_story_checks,
)

__all__ = [
    "MaintGradingService",
    "GradingService",
    "MaintenanceGradeService",
    "MissingFieldGradingService",
    "GradingPolicy",
    "GradeDecision",
    "GradingBasis",
    "GradingRunResult",
    "MetricObservation",
    "MetricBaseline",
    "GradingInputError",
    "GradeDecisionNotFoundError",
    "build_story_checks",
    "GRADE_NORMAL",
    "GRADE_WATCH",
    "GRADE_WARNING",
    "GRADE_CRITICAL",
    "GRADE_PENDING_REVIEW",
    "GRADE_LABELS_ZH",
]
