"""SQLite WAL persistence for maintenance grade decisions and supersession chain.

Each active grade is keyed by ``(fleet_id, vehicle_id, cutoff_ts)``. A feature
update that re-grades the same cutoff with different evidence (e.g. the original
message was supplemented) commits the new content-addressed decision in one
``BEGIN IMMEDIATE`` transaction and marks the previous active decision
``superseded`` with ``superseded_by`` pointing at the replacement. Identical
evidence is idempotent and never invalidates anything.
"""

from __future__ import annotations

import json
from typing import Any

from ev_maint_feats.core.ev_wal_db import EvWalDatabase
from ev_maint_feats.maint_grading.contracts import (
    DECISION_ACTIVE,
    DECISION_SUPERSEDED,
    GradeDecision,
)

GRADE_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS ev_maint_grade_decisions (
    grade_id TEXT PRIMARY KEY,
    grade_key TEXT NOT NULL,
    fleet_id TEXT NOT NULL,
    vehicle_id TEXT NOT NULL,
    cutoff_ts INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    grade_level TEXT NOT NULL,
    grade_label_zh TEXT NOT NULL,
    routing TEXT NOT NULL,
    routing_label_zh TEXT NOT NULL,
    regular_scheduling_allowed INTEGER NOT NULL,
    schedule_blocked INTEGER NOT NULL,
    decision_status TEXT NOT NULL,
    policy_hash TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    source_message_ids_json TEXT NOT NULL,
    basis_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    superseded_by TEXT,
    superseded_at TEXT,
    superseded_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_ev_grade_key_status
    ON ev_maint_grade_decisions (grade_key, decision_status);

CREATE INDEX IF NOT EXISTS idx_ev_grade_fleet_cutoff
    ON ev_maint_grade_decisions (fleet_id, cutoff_ts DESC, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_ev_grade_status
    ON ev_maint_grade_decisions (decision_status, created_at DESC);
"""


def grade_key_for(fleet_id: str, vehicle_id: str, cutoff_ts: int) -> str:
    return f"{fleet_id}|{vehicle_id}|{int(cutoff_ts)}"


def _row_to_decision(row: Any) -> GradeDecision:
    payload = {
        "grade_id": row["grade_id"],
        "grade_key": row["grade_key"],
        "fleet_id": row["fleet_id"],
        "vehicle_id": row["vehicle_id"],
        "cutoff_ts": row["cutoff_ts"],
        "revision": row["revision"],
        "grade_level": row["grade_level"],
        "grade_label_zh": row["grade_label_zh"],
        "routing": row["routing"],
        "routing_label_zh": row["routing_label_zh"],
        "regular_scheduling_allowed": bool(row["regular_scheduling_allowed"]),
        "schedule_blocked": bool(row["schedule_blocked"]),
        "decision_status": row["decision_status"],
        "policy_hash": row["policy_hash"],
        "evidence_digest": row["evidence_digest"],
        "source_message_ids": json.loads(row["source_message_ids_json"]),
        "basis": json.loads(row["basis_json"]),
        "created_at": row["created_at"],
        "superseded_by": row["superseded_by"],
        "superseded_at": row["superseded_at"],
        "superseded_reason": row["superseded_reason"],
    }
    return GradeDecision.from_dict(payload)


class GradeDecisionWalStore:
    """Persists grade decisions with atomic same-cutoff invalidation."""

    def __init__(self, db: EvWalDatabase) -> None:
        self.db = db
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        conn = self.db.connect()
        try:
            conn.executescript(GRADE_SCHEMA_DDL)
        finally:
            conn.close()

    def commit(self, decision: GradeDecision) -> tuple[GradeDecision, str, str | None]:
        """Commit a decision, superseding the active grade for the same key.

        Returns ``(stored_decision, action, superseded_grade_id)`` where action
        is one of ``created``, ``superseded``, ``idempotent``, ``existing``.
        """
        with self.db.immediate_tx() as conn:
            existing_by_id = conn.execute(
                "SELECT * FROM ev_maint_grade_decisions WHERE grade_id = ?",
                (decision.grade_id,),
            ).fetchone()
            if existing_by_id is not None:
                return _row_to_decision(existing_by_id), "existing", None

            active_row = conn.execute(
                """
                SELECT * FROM ev_maint_grade_decisions
                WHERE grade_key = ? AND decision_status = ?
                ORDER BY revision DESC
                LIMIT 1
                """,
                (decision.grade_key, DECISION_ACTIVE),
            ).fetchone()

            action = "created"
            superseded_id: str | None = None
            revision = 1
            if active_row is not None:
                superseded_id = str(active_row["grade_id"])
                revision = int(active_row["revision"]) + 1
                conn.execute(
                    """
                    UPDATE ev_maint_grade_decisions
                    SET decision_status = ?,
                        superseded_by = ?,
                        superseded_at = ?,
                        superseded_reason = ?
                    WHERE grade_id = ?
                    """,
                    (
                        DECISION_SUPERSEDED,
                        decision.grade_id,
                        decision.created_at,
                        decision.superseded_reason or "evidence_supplemented_or_updated",
                        superseded_id,
                    ),
                )
                action = "superseded"

            conn.execute(
                """
                INSERT INTO ev_maint_grade_decisions (
                    grade_id, grade_key, fleet_id, vehicle_id, cutoff_ts, revision,
                    grade_level, grade_label_zh, routing, routing_label_zh,
                    regular_scheduling_allowed, schedule_blocked, decision_status,
                    policy_hash, evidence_digest, source_message_ids_json, basis_json,
                    created_at, superseded_by, superseded_at, superseded_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    decision.grade_id,
                    decision.grade_key,
                    decision.fleet_id,
                    decision.vehicle_id,
                    decision.cutoff_ts,
                    revision,
                    decision.grade_level,
                    decision.grade_label_zh,
                    decision.routing,
                    decision.routing_label_zh,
                    1 if decision.regular_scheduling_allowed else 0,
                    1 if decision.schedule_blocked else 0,
                    DECISION_ACTIVE,
                    decision.policy_hash,
                    decision.evidence_digest,
                    json.dumps(list(decision.source_message_ids), ensure_ascii=False),
                    json.dumps(decision.basis.to_dict(), sort_keys=True, ensure_ascii=False),
                    decision.created_at,
                    None,
                    None,
                    None,
                ),
            )

            stored_row = conn.execute(
                "SELECT * FROM ev_maint_grade_decisions WHERE grade_id = ?",
                (decision.grade_id,),
            ).fetchone()
            return _row_to_decision(stored_row), action, superseded_id

    def get_by_id(self, grade_id: str) -> GradeDecision | None:
        with self.db.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM ev_maint_grade_decisions WHERE grade_id = ?",
                (grade_id,),
            ).fetchone()
            return _row_to_decision(row) if row else None

    def get_active(self, grade_key: str) -> GradeDecision | None:
        with self.db.read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM ev_maint_grade_decisions
                WHERE grade_key = ? AND decision_status = ?
                ORDER BY revision DESC
                LIMIT 1
                """,
                (grade_key, DECISION_ACTIVE),
            ).fetchone()
            return _row_to_decision(row) if row else None

    def get_active_by_key_tuple(
        self, fleet_id: str, vehicle_id: str, cutoff_ts: int
    ) -> GradeDecision | None:
        return self.get_active(grade_key_for(fleet_id, vehicle_id, cutoff_ts))

    def list_history(self, grade_key: str) -> list[GradeDecision]:
        with self.db.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM ev_maint_grade_decisions WHERE grade_key = ? ORDER BY revision ASC",
                (grade_key,),
            ).fetchall()
            return [_row_to_decision(row) for row in rows]

    def list_recent(
        self,
        limit: int = 20,
        fleet_id: str | None = None,
        status: str | None = None,
    ) -> list[GradeDecision]:
        bounded = max(1, min(200, int(limit)))
        clauses: list[str] = []
        params: list[Any] = []
        if fleet_id:
            clauses.append("fleet_id = ?")
            params.append(fleet_id)
        if status:
            clauses.append("decision_status = ?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(bounded)
        with self.db.read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM ev_maint_grade_decisions
                {where}
                ORDER BY created_at DESC, grade_id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [_row_to_decision(row) for row in rows]

    def count(self) -> int:
        with self.db.read_conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM ev_maint_grade_decisions").fetchone()
            return int(row["c"]) if row else 0
