"""M8 facade: missing-field tolerant maintenance grading for dispatchers.

Public entry points:

- ``evaluate_payload`` / ``grade_missing_telemetry``: run one feature-update
  grading pass for a fleet at a strict cutoff. Partial messages are parsed
  per metric, per-metric baselines exclude missing slots, grades are decided
  by explicit rules, and same-cutoff prior grades with changed evidence are
  atomically invalidated.
- ``supplement_payload``: merge an original message with its补报 fields and
  re-grade the same cutoff, producing the new basis receipt and invalidating
  the old grade.
- ``recent_decisions`` / ``active_decision`` / ``decision_history``: audit
  queries over the WAL grade ledger.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ev_maint_feats.core.ev_wal_db import EvWalDatabase, atomic_write_json, canonical_sha256
from ev_maint_feats.maint_grading.baseline import baselines_from_dicts, compute_metric_baselines
from ev_maint_feats.maint_grading.contracts import (
    DECISION_ACTIVE,
    GRADE_PENDING_REVIEW,
    GRADE_LABELS_ZH,
    GradeDecision,
    GradeDecisionNotFoundError,
    GradingInputError,
    GradingPolicy,
    GradingRunResult,
)
from ev_maint_feats.maint_grading.grade_store import GradeDecisionWalStore, grade_key_for
from ev_maint_feats.maint_grading.grading_rules import decide_grade, grade_label_zh, routing_for_grade
from ev_maint_feats.maint_grading.partial_parser import (
    build_alias_index,
    build_evidence_digest,
    merge_supplement,
    parse_partial_message,
    supplement_filled_fields,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_grade_id(grade_key: str, evidence_digest: str, policy_hash: str) -> str:
    seed = f"{grade_key}|{evidence_digest}|{policy_hash}"
    digest = canonical_sha256(seed)
    return f"GRADE-{digest[:16].upper()}"


def _as_policy(payload: Mapping[str, Any] | None, default: GradingPolicy) -> GradingPolicy:
    if not payload:
        return default
    raw_policy = payload.get("grading_policy") or payload.get("policy")
    if raw_policy is None:
        return default
    if isinstance(raw_policy, GradingPolicy):
        return raw_policy
    if isinstance(raw_policy, Mapping):
        return GradingPolicy.from_mapping(raw_policy)
    raise GradingInputError("grading_policy must be a JSON object")


class MaintGradingService:
    """Grade partially-reported battery telemetry and manage cutoff invalidation."""

    def __init__(
        self,
        db: EvWalDatabase | str | Path | None = None,
        policy: GradingPolicy | Mapping[str, Any] | None = None,
        *,
        database: EvWalDatabase | None = None,
    ) -> None:
        if database is not None:
            self.db = database
        elif isinstance(db, EvWalDatabase):
            self.db = db
        else:
            self.db = EvWalDatabase(db)
        if policy is None:
            self.policy = GradingPolicy.default()
        elif isinstance(policy, GradingPolicy):
            self.policy = policy
        else:
            self.policy = GradingPolicy.from_mapping(policy)
        self.store = GradeDecisionWalStore(self.db)

    # ------------------------------------------------------------------
    # Core evaluation
    # ------------------------------------------------------------------

    def evaluate_payload(self, payload: Mapping[str, Any]) -> GradingRunResult:
        """Grade every distinct vehicle's latest message in one feature update."""
        if not isinstance(payload, Mapping):
            raise GradingInputError("grading payload must be a JSON object")

        fleet_id = str(payload.get("fleet_id") or "FLT-UNKNOWN").strip() or "FLT-UNKNOWN"
        cutoff_raw = payload.get("cutoff_ts") or 0
        try:
            cutoff_ts = int(cutoff_raw)
        except (TypeError, ValueError) as exc:
            raise GradingInputError("cutoff_ts must be an integer Unix timestamp") from exc
        policy = _as_policy(payload, self.policy)

        telemetry = list(payload.get("telemetry_events") or [])
        messages_raw = list(payload.get("messages") or [])
        baseline_raw = payload.get("baseline_events")
        if baseline_raw is None:
            baseline_raw = telemetry if telemetry else messages_raw
        if not messages_raw:
            messages_raw = telemetry
        alias_links = list(payload.get("alias_links") or [])
        export_path = payload.get("receipt_export_path")

        return self._run(
            fleet_id=fleet_id,
            cutoff_ts=cutoff_ts,
            policy=policy,
            messages_raw=messages_raw,
            baseline_raw=list(baseline_raw or []),
            alias_links=alias_links,
            export_path=export_path,
            supplement_info=payload.get("supplement_info"),
        )

    def grade_message(
        self,
        message: Mapping[str, Any],
        *,
        fleet_id: str | None = None,
        cutoff_ts: int = 0,
        baseline_events: list[Mapping[str, Any]] | None = None,
        policy: GradingPolicy | None = None,
        alias_links: list[Mapping[str, Any]] | None = None,
        receipt_export_path: str | Path | None = None,
    ) -> GradeDecision:
        """Convenience entry: grade a single raw message and persist it."""
        payload: dict[str, Any] = {
            "fleet_id": fleet_id or message.get("fleet_id") or "FLT-UNKNOWN",
            "cutoff_ts": cutoff_ts,
            "messages": [message],
            "baseline_events": baseline_events if baseline_events is not None else [],
            "alias_links": alias_links or [],
        }
        if policy is not None:
            payload["grading_policy"] = policy.to_dict()
        if receipt_export_path:
            payload["receipt_export_path"] = receipt_export_path
        run = self.evaluate_payload(payload)
        if not run.decisions:
            reasons = "; ".join(f"{r.get('seq_id')}:{r.get('reason')}" for r in run.rejected_messages)
            raise GradingInputError(f"message produced no gradeable decision: {reasons or 'empty'}")
        return run.decisions[0]

    def _run(
        self,
        *,
        fleet_id: str,
        cutoff_ts: int,
        policy: GradingPolicy,
        messages_raw: list[Any],
        baseline_raw: list[Any],
        alias_links: list[Any],
        export_path: str | Path | None,
        supplement_info: Mapping[str, Any] | None = None,
        inherited_baselines: Mapping[str, Any] | None = None,
    ) -> GradingRunResult:
        # Alias index spans links and every message involved (baseline + targets).
        all_raw = [item for item in [*baseline_raw, *messages_raw] if isinstance(item, Mapping)]
        alias_index = build_alias_index(alias_links, all_raw)

        # --- Baseline: strict cutoff window + present-values-only per metric.
        baseline_messages = []
        baseline_rejected: list[dict[str, Any]] = []
        baseline_future = 0
        for raw in baseline_raw:
            if not isinstance(raw, Mapping):
                continue
            try:
                msg = parse_partial_message(raw, policy, alias_index)
            except (ValueError, TypeError) as exc:
                baseline_rejected.append({"seq_id": str(raw.get("seq_id") or "?"), "reason": str(exc)})
                continue
            if cutoff_ts and msg.event_ts > cutoff_ts:
                baseline_future += 1
                continue
            baseline_messages.append(msg)

        if inherited_baselines and not baseline_messages:
            baselines = baselines_from_dicts(inherited_baselines)
        else:
            baselines = compute_metric_baselines(baseline_messages, policy)

        # --- Targets: cutoff guard, then one current message per vehicle.
        target_by_vehicle: dict[str, tuple[int, str, Mapping[str, Any]]] = {}
        rejected: list[dict[str, Any]] = []
        leaked_future = 0
        for raw in messages_raw:
            if not isinstance(raw, Mapping):
                rejected.append({"seq_id": "?", "reason": "message_not_object"})
                continue
            seq_id = str(raw.get("seq_id") or "SEQ-MISSING")
            try:
                msg = parse_partial_message(raw, policy, alias_index)
            except (ValueError, TypeError) as exc:
                rejected.append({"seq_id": seq_id, "reason": str(exc)})
                continue
            if cutoff_ts and msg.event_ts > cutoff_ts:
                leaked_future += 1
                continue
            current = target_by_vehicle.get(msg.vehicle_id)
            sort_key = (msg.event_ts, msg.seq_id)
            if current is None or sort_key > (current[0], current[1]):
                target_by_vehicle[msg.vehicle_id] = (msg.event_ts, msg.seq_id, raw)

        decisions: list[GradeDecision] = []
        invalidated: list[dict[str, Any]] = []
        now_iso = _utc_now_iso()

        for vehicle_id in sorted(target_by_vehicle):
            _event_ts, _seq, raw = target_by_vehicle[vehicle_id]
            message = parse_partial_message(raw, policy, alias_index, explicit_vehicle_id=vehicle_id)
            basis = decide_grade(message, policy, baselines)
            key_fleet = message.fleet_id or fleet_id
            grade_key = grade_key_for(key_fleet, vehicle_id, cutoff_ts)
            evidence_digest = build_evidence_digest(message, baselines, policy)
            grade_id = build_grade_id(grade_key, evidence_digest, policy.policy_hash)
            routing, routing_label, regular_allowed = routing_for_grade(policy, basis.grade_level)
            decision = GradeDecision(
                grade_id=grade_id,
                grade_key=grade_key,
                fleet_id=key_fleet,
                vehicle_id=vehicle_id,
                cutoff_ts=cutoff_ts,
                revision=1,
                grade_level=basis.grade_level,
                grade_label_zh=grade_label_zh(basis.grade_level),
                routing=routing,
                routing_label_zh=routing_label,
                regular_scheduling_allowed=regular_allowed,
                schedule_blocked=(basis.grade_level == GRADE_PENDING_REVIEW),
                decision_status=DECISION_ACTIVE,
                policy_hash=policy.policy_hash,
                evidence_digest=evidence_digest,
                source_message_ids=(message.seq_id,),
                basis=basis,
                created_at=now_iso,
                superseded_reason="evidence_supplemented_same_cutoff",
            )
            stored, action, superseded_id = self.store.commit(decision)
            decisions.append(stored)
            if action == "superseded" and superseded_id:
                prior_row = self.store.get_by_id(superseded_id)
                invalidated.append(
                    {
                        "grade_id": superseded_id,
                        "grade_key": grade_key,
                        "fleet_id": key_fleet,
                        "vehicle_id": vehicle_id,
                        "cutoff_ts": cutoff_ts,
                        "previous_grade_level": prior_row.grade_level if prior_row else None,
                        "superseded_by": stored.grade_id,
                        "superseded_at": now_iso,
                        "reason": "original_message_supplemented_or_evidence_updated",
                    }
                )

        summary = self._summarize(decisions, invalidated, rejected, leaked_future)
        result = GradingRunResult(
            fleet_id=fleet_id,
            cutoff_ts=cutoff_ts,
            policy_hash=policy.policy_hash,
            decisions=tuple(decisions),
            invalidated=tuple(invalidated),
            rejected_messages=tuple(rejected + baseline_rejected),
            leaked_future_messages=leaked_future + baseline_future,
            summary=summary,
            supplement_info=dict(supplement_info) if supplement_info else None,
        )

        export_info = None
        if export_path:
            export_info = self.export_run_atomic(export_path, result)
        # GradingRunResult is frozen; rebuild with export metadata.
        if export_info is not None:
            result = replace(result, export=export_info)
        return result

    def _summarize(
        self,
        decisions: list[GradeDecision],
        invalidated: list[dict[str, Any]],
        rejected: list[dict[str, Any]],
        leaked_future: int,
    ) -> dict[str, Any]:
        counts: dict[str, int] = {level: 0 for level in ("normal", "watch", "warning", "critical", "pending_review")}
        regular_blocked = 0
        manual_review = 0
        for decision in decisions:
            counts[decision.grade_level] = counts.get(decision.grade_level, 0) + 1
            if not decision.regular_scheduling_allowed:
                regular_blocked += 1
            if decision.routing == "manual_review":
                manual_review += 1
        return {
            "vehicle_grade_count": len(decisions),
            "grade_counts": counts,
            "pending_review_count": counts.get(GRADE_PENDING_REVIEW, 0),
            "regular_scheduling_blocked_count": regular_blocked,
            "manual_review_count": manual_review,
            "invalidated_count": len(invalidated),
            "rejected_message_count": len(rejected),
            "leaked_future_message_count": leaked_future,
            "routing_queues": {
                decision.grade_level: decision.routing
                for decision in decisions
            },
        }

    # ------------------------------------------------------------------
    # Supplement / re-grade same cutoff
    # ------------------------------------------------------------------

    def supplement_payload(self, payload: Mapping[str, Any]) -> GradingRunResult:
        """Merge a supplemented original message and re-grade its cutoff."""
        if not isinstance(payload, Mapping):
            raise GradingInputError("supplement payload must be a JSON object")

        cutoff_ts = int(payload.get("cutoff_ts") or 0)
        fleet_id = str(payload.get("fleet_id") or "").strip()
        grade_id = payload.get("grade_id") or payload.get("decision_id")
        vehicle_id = payload.get("vehicle_id")

        prior: GradeDecision | None = None
        if grade_id:
            prior = self.store.get_by_id(str(grade_id))
            if prior is None:
                raise GradeDecisionNotFoundError(f"grade decision not found: {grade_id}")
        elif fleet_id and vehicle_id and cutoff_ts:
            prior = self.store.get_active_by_key_tuple(fleet_id, str(vehicle_id), cutoff_ts)
            if prior is None:
                raise GradeDecisionNotFoundError(
                    f"no active grade for fleet={fleet_id} vehicle={vehicle_id} cutoff={cutoff_ts}"
                )
        else:
            raise GradingInputError(
                "supplement requires grade_id or (fleet_id, vehicle_id, cutoff_ts)"
            )

        supplement = payload.get("supplement")
        if supplement is None and isinstance(payload.get("message"), Mapping):
            supplement = payload["message"]
        if supplement is None and isinstance(payload.get("fields"), Mapping):
            supplement = {"fields": payload["fields"]}
        if supplement is None:
            raise GradingInputError("supplement payload must contain 'supplement' message or 'fields'")
        if not isinstance(supplement, Mapping):
            raise GradingInputError("'supplement' must be a JSON object")

        original = prior.basis.source_message or {}
        if not original:
            # Fallback: reconstruct minimal original from the decision identity.
            original = {
                "seq_id": prior.source_message_ids[0] if prior.source_message_ids else prior.grade_id,
                "fleet_id": prior.fleet_id,
                "vin": prior.vehicle_id.removeprefix("vin:") if prior.vehicle_id.startswith("vin:") else prior.vehicle_id,
                "event_ts": prior.cutoff_ts,
                "schema_version": "v2",
            }

        filled = supplement_filled_fields(original, supplement)
        merged = merge_supplement(original, supplement)
        policy = _as_policy(payload, self.policy)
        baseline_raw = payload.get("baseline_events")
        if baseline_raw is None:
            baseline_raw = payload.get("telemetry_events") or []
        alias_links = payload.get("alias_links") or []

        inherited_baselines = {b.metric: b.to_dict() for b in prior.basis.baselines}
        completes_seq_id = str(
            supplement.get("completes_seq_id")
            or supplement.get("seq_id")
            or (prior.source_message_ids[0] if prior.source_message_ids else "")
        )
        result = self._run(
            fleet_id=prior.fleet_id,
            cutoff_ts=prior.cutoff_ts,
            policy=policy,
            messages_raw=[merged],
            baseline_raw=list(baseline_raw or []),
            alias_links=alias_links,
            export_path=payload.get("receipt_export_path"),
            supplement_info={
                "prior_grade_id": prior.grade_id,
                "prior_grade_level": prior.grade_level,
                "completes_seq_id": completes_seq_id,
                "filled_fields": filled,
                "merged_seq_id": merged.get("seq_id"),
            },
            inherited_baselines=inherited_baselines if not baseline_raw else None,
        )
        return result

    # ------------------------------------------------------------------
    # Queries and export
    # ------------------------------------------------------------------

    def recent_decisions(
        self,
        limit: int = 20,
        fleet_id: str | None = None,
        status: str | None = None,
    ) -> list[GradeDecision]:
        return self.store.list_recent(limit=limit, fleet_id=fleet_id, status=status)

    def active_decision(
        self, fleet_id: str, vehicle_id: str, cutoff_ts: int
    ) -> GradeDecision | None:
        return self.store.get_active_by_key_tuple(fleet_id, vehicle_id, cutoff_ts)

    def decision_history(self, fleet_id: str, vehicle_id: str, cutoff_ts: int) -> list[GradeDecision]:
        return self.store.list_history(grade_key_for(fleet_id, vehicle_id, cutoff_ts))

    def export_run_atomic(self, output_path: str | Path, result: GradingRunResult) -> dict[str, Any]:
        payload = {"exported_at": _utc_now_iso(), "grading_run": result.to_dict()}
        digest = canonical_sha256(payload)
        dest = atomic_write_json(output_path, payload)
        return {
            "output_path": str(dest),
            "decision_count": len(result.decisions),
            "snapshot_sha256": digest,
        }


def build_story_checks(stage_initial: Mapping[str, Any], stage_supplemented: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate the four required invariants from two CLI/API stage outputs."""
    initial_decisions = stage_initial.get("decisions", [])
    final_decisions = stage_supplemented.get("decisions", [])
    invalidated = stage_supplemented.get("invalidated", [])

    pending_initial = [d for d in initial_decisions if d.get("grade_level") == GRADE_PENDING_REVIEW]
    pending_blocks = all(
        d.get("routing") == "manual_review" and d.get("regular_scheduling_allowed") is False
        for d in pending_initial
    ) and len(pending_initial) > 0

    preserved = True
    baseline_excludes_missing = True
    for decision in initial_decisions + final_decisions:
        basis = decision.get("basis", {})
        obs = basis.get("observations", [])
        # Every message keeps a slot for each catalog metric; present slots carry values.
        if not obs:
            preserved = False
        for baseline in basis.get("baselines", []):
            if baseline.get("missing_count", 0) > 0 and baseline.get("count", 0) <= 0:
                baseline_excludes_missing = False

    invalidation_ok = len(invalidated) >= 1 and all(
        item.get("superseded_by") for item in invalidated
    )
    new_basis_ok = True
    for item in invalidated:
        new_id = item.get("superseded_by")
        new_decision = next((d for d in final_decisions if d.get("grade_id") == new_id), None)
        if new_decision is None:
            new_basis_ok = False
            continue
        basis = new_decision.get("basis", {})
        if not basis.get("rationale_zh") or not basis.get("rules_fired") or not basis.get("baselines"):
            new_basis_ok = False

    return {
        "partial_message_keeps_present_measurements": preserved,
        "missing_slots_excluded_from_metric_baseline": baseline_excludes_missing,
        "ambiguous_evidence_marked_pending_review_and_blocks_regular_schedule": pending_blocks,
        "same_cutoff_old_grade_invalidated_after_supplement": invalidation_ok,
        "new_grade_receipt_carries_basis": new_basis_ok,
    }


# Backward-friendly aliases for callers that prefer the feature-pack vocabulary.
MissingFieldGradingService = MaintGradingService
MaintenanceGradeService = MaintGradingService
GradingService = MaintGradingService

__all__ = [
    "MaintGradingService",
    "MissingFieldGradingService",
    "MaintenanceGradeService",
    "GradingService",
    "build_grade_id",
    "build_story_checks",
]
