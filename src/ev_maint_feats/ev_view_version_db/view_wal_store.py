"""SQLite WAL optimistic-locking store for EV feature view versions."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from ev_maint_feats.core.ev_wal_db import EvWalDatabase
from ev_maint_feats.ev_view_version_db.contracts import (
    OptimisticLockConflictError,
    ViewNotFoundError,
    ViewVersionBinding,
    compute_view_config_hash,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_to_binding(row: Any, revision_override: int | None = None) -> ViewVersionBinding:
    edges = tuple(float(x) for x in json.loads(row["soh_bin_edges_json"]))
    return ViewVersionBinding(
        view_name=str(row["view_name"]),
        version_tag=str(row["version_tag"]),
        revision=int(revision_override if revision_override is not None else row["revision"]),
        config_hash=str(row["config_hash"]),
        scale_mode=str(row["scale_mode"]),
        soh_bin_edges=edges,
        dcir_unit=str(row["dcir_unit"]),
        fast_charge_unit=str(row["fast_charge_unit"]),
        updated_at=str(row["updated_at"]),
    )


class ViewWalStore:
    """Persistent WAL-backed storage for view definitions and revision head."""

    def __init__(self, db: EvWalDatabase) -> None:
        self.db = db

    def ensure_default_view(
        self,
        view_name: str = "ev_maint_soh_view",
        version_tag: str = "v1",
        scale_mode: str = "fraction_v1",
        soh_bin_edges: tuple[float, ...] = (0.0, 0.7, 0.8, 0.9, 1.01),
        dcir_unit: str = "ohm",
        fast_charge_unit: str = "percent_0_100",
    ) -> ViewVersionBinding:
        """Seed initial view version inside BEGIN IMMEDIATE if absent."""
        now_iso = _utc_now_iso()
        cfg_hash = compute_view_config_hash(
            view_name=view_name,
            version_tag=version_tag,
            scale_mode=scale_mode,
            soh_bin_edges=soh_bin_edges,
            dcir_unit=dcir_unit,
            fast_charge_unit=fast_charge_unit,
        )
        with self.db.immediate_tx() as conn:
            head = conn.execute(
                "SELECT current_revision, active_version_tag FROM ev_view_revision_head WHERE view_name = ?",
                (view_name,),
            ).fetchone()
            if head is not None:
                row = conn.execute(
                    "SELECT * FROM ev_view_versions WHERE view_name = ? AND version_tag = ?",
                    (view_name, head["active_version_tag"]),
                ).fetchone()
                if row is not None:
                    return _row_to_binding(row, revision_override=int(head["current_revision"]))

            conn.execute(
                """
                INSERT OR REPLACE INTO ev_view_versions (
                    view_name, version_tag, revision, config_hash, scale_mode,
                    soh_bin_edges_json, dcir_unit, fast_charge_unit, is_active, updated_at
                ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    view_name,
                    version_tag,
                    cfg_hash,
                    scale_mode,
                    json.dumps(list(soh_bin_edges)),
                    dcir_unit,
                    fast_charge_unit,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO ev_view_revision_head (
                    view_name, current_revision, active_version_tag, active_config_hash, updated_at
                ) VALUES (?, 1, ?, ?, ?)
                """,
                (view_name, version_tag, cfg_hash, now_iso),
            )
            conn.execute(
                """
                INSERT INTO ev_view_audit (
                    view_name, action, from_version, to_version, from_revision,
                    to_revision, config_hash, actor, reason, created_at
                ) VALUES (?, 'bootstrap', NULL, ?, 0, 1, ?, 'system', 'initial_seed', ?)
                """,
                (view_name, version_tag, cfg_hash, now_iso),
            )
            row = conn.execute(
                "SELECT * FROM ev_view_versions WHERE view_name = ? AND version_tag = ?",
                (view_name, version_tag),
            ).fetchone()
            return _row_to_binding(row, revision_override=1)

    def get_active_binding(self, view_name: str = "ev_maint_soh_view") -> ViewVersionBinding:
        """Fetch currently active view binding."""
        with self.db.read_conn() as conn:
            head = conn.execute(
                "SELECT current_revision, active_version_tag FROM ev_view_revision_head WHERE view_name = ?",
                (view_name,),
            ).fetchone()
            if head is None:
                raise ViewNotFoundError(f"View '{view_name}' is not initialized")
            row = conn.execute(
                "SELECT * FROM ev_view_versions WHERE view_name = ? AND version_tag = ?",
                (view_name, head["active_version_tag"]),
            ).fetchone()
            if row is None:
                raise ViewNotFoundError(f"Active version '{head['active_version_tag']}' missing")
            return _row_to_binding(row, revision_override=int(head["current_revision"]))

    def evolve_with_lock(
        self,
        view_name: str,
        version_tag: str,
        scale_mode: str,
        soh_bin_edges: tuple[float, ...],
        dcir_unit: str,
        fast_charge_unit: str,
        expected_revision: int,
        actor: str = "operator",
        reason: str = "schema_evolution",
    ) -> tuple[ViewVersionBinding | None, ViewVersionBinding]:
        """Atomically evolve view version with BEGIN IMMEDIATE and optimistic revision check."""
        now_iso = _utc_now_iso()
        cfg_hash = compute_view_config_hash(
            view_name=view_name,
            version_tag=version_tag,
            scale_mode=scale_mode,
            soh_bin_edges=soh_bin_edges,
            dcir_unit=dcir_unit,
            fast_charge_unit=fast_charge_unit,
        )
        with self.db.immediate_tx() as conn:
            head = conn.execute(
                "SELECT current_revision, active_version_tag FROM ev_view_revision_head WHERE view_name = ?",
                (view_name,),
            ).fetchone()
            if head is None:
                raise ViewNotFoundError(f"View '{view_name}' does not exist")
            actual_rev = int(head["current_revision"])
            prev_tag = str(head["active_version_tag"])
            prev_row = conn.execute(
                "SELECT * FROM ev_view_versions WHERE view_name = ? AND version_tag = ?",
                (view_name, prev_tag),
            ).fetchone()
            prev_binding = _row_to_binding(prev_row, revision_override=actual_rev) if prev_row else None

            if actual_rev != int(expected_revision):
                raise OptimisticLockConflictError(view_name, int(expected_revision), actual_rev)

            next_rev = actual_rev + 1
            cur = conn.execute(
                """
                UPDATE ev_view_revision_head
                SET current_revision = ?, active_version_tag = ?, active_config_hash = ?, updated_at = ?
                WHERE view_name = ? AND current_revision = ?
                """,
                (next_rev, version_tag, cfg_hash, now_iso, view_name, int(expected_revision)),
            )
            if cur.rowcount != 1:
                raise OptimisticLockConflictError(view_name, int(expected_revision), actual_rev)

            conn.execute(
                "UPDATE ev_view_versions SET is_active = 0 WHERE view_name = ?",
                (view_name,),
            )
            conn.execute(
                """
                INSERT INTO ev_view_versions (
                    view_name, version_tag, revision, config_hash, scale_mode,
                    soh_bin_edges_json, dcir_unit, fast_charge_unit, is_active, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(view_name, version_tag) DO UPDATE SET
                    revision = excluded.revision,
                    config_hash = excluded.config_hash,
                    scale_mode = excluded.scale_mode,
                    soh_bin_edges_json = excluded.soh_bin_edges_json,
                    dcir_unit = excluded.dcir_unit,
                    fast_charge_unit = excluded.fast_charge_unit,
                    is_active = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    view_name,
                    version_tag,
                    next_rev,
                    cfg_hash,
                    scale_mode,
                    json.dumps(list(soh_bin_edges)),
                    dcir_unit,
                    fast_charge_unit,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO ev_view_audit (
                    view_name, action, from_version, to_version, from_revision,
                    to_revision, config_hash, actor, reason, created_at
                ) VALUES (?, 'evolve', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (view_name, prev_tag, version_tag, actual_rev, next_rev, cfg_hash, actor, reason, now_iso),
            )
            row = conn.execute(
                "SELECT * FROM ev_view_versions WHERE view_name = ? AND version_tag = ?",
                (view_name, version_tag),
            ).fetchone()
            return prev_binding, _row_to_binding(row, revision_override=next_rev)

    def rollback_with_lock(
        self,
        view_name: str,
        target_version_tag: str,
        expected_revision: int,
        actor: str = "operator",
        reason: str = "emergency_rollback",
    ) -> tuple[ViewVersionBinding | None, ViewVersionBinding]:
        """Roll back active view pointer to an existing target version with optimistic lock."""
        now_iso = _utc_now_iso()
        with self.db.immediate_tx() as conn:
            head = conn.execute(
                "SELECT current_revision, active_version_tag FROM ev_view_revision_head WHERE view_name = ?",
                (view_name,),
            ).fetchone()
            if head is None:
                raise ViewNotFoundError(f"View '{view_name}' does not exist")
            actual_rev = int(head["current_revision"])
            prev_tag = str(head["active_version_tag"])
            prev_row = conn.execute(
                "SELECT * FROM ev_view_versions WHERE view_name = ? AND version_tag = ?",
                (view_name, prev_tag),
            ).fetchone()
            prev_binding = _row_to_binding(prev_row, revision_override=actual_rev) if prev_row else None

            target_row = conn.execute(
                "SELECT * FROM ev_view_versions WHERE view_name = ? AND version_tag = ?",
                (view_name, target_version_tag),
            ).fetchone()
            if target_row is None:
                raise ViewNotFoundError(f"Target version '{target_version_tag}' not found for '{view_name}'")

            if actual_rev != int(expected_revision):
                raise OptimisticLockConflictError(view_name, int(expected_revision), actual_rev)

            next_rev = actual_rev + 1
            target_hash = str(target_row["config_hash"])
            cur = conn.execute(
                """
                UPDATE ev_view_revision_head
                SET current_revision = ?, active_version_tag = ?, active_config_hash = ?, updated_at = ?
                WHERE view_name = ? AND current_revision = ?
                """,
                (next_rev, target_version_tag, target_hash, now_iso, view_name, int(expected_revision)),
            )
            if cur.rowcount != 1:
                raise OptimisticLockConflictError(view_name, int(expected_revision), actual_rev)

            conn.execute("UPDATE ev_view_versions SET is_active = 0 WHERE view_name = ?", (view_name,))
            conn.execute(
                """
                UPDATE ev_view_versions
                SET is_active = 1, revision = ?, updated_at = ?
                WHERE view_name = ? AND version_tag = ?
                """,
                (next_rev, now_iso, view_name, target_version_tag),
            )
            conn.execute(
                """
                INSERT INTO ev_view_audit (
                    view_name, action, from_version, to_version, from_revision,
                    to_revision, config_hash, actor, reason, created_at
                ) VALUES (?, 'rollback', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (view_name, prev_tag, target_version_tag, actual_rev, next_rev, target_hash, actor, reason, now_iso),
            )
            refreshed = conn.execute(
                "SELECT * FROM ev_view_versions WHERE view_name = ? AND version_tag = ?",
                (view_name, target_version_tag),
            ).fetchone()
            return prev_binding, _row_to_binding(refreshed, revision_override=next_rev)

    def list_audit_history(self, view_name: str = "ev_maint_soh_view", limit: int = 20) -> list[dict[str, Any]]:
        """Return recent evolution and rollback audit entries."""
        with self.db.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT audit_id, view_name, action, from_version, to_version,
                       from_revision, to_revision, config_hash, actor, reason, created_at
                FROM ev_view_audit
                WHERE view_name = ?
                ORDER BY audit_id DESC
                LIMIT ?
                """,
                (view_name, max(1, int(limit))),
            ).fetchall()
            return [dict(row) for row in rows]
