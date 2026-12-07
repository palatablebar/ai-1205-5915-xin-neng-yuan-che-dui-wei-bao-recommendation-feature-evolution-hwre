"""SQLite WAL persistence and atomic JSON export for feature lineage receipts."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ev_maint_feats.core.ev_wal_db import (
    EvWalDatabase,
    atomic_write_json,
    canonical_sha256,
)
from ev_maint_feats.ev_feature_receipt.contracts import ReceiptRecord


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_receipt_id(
    fleet_id: str,
    vehicle_id: str,
    config_hash: str,
    cutoff_ts: int,
    vector_digest: str,
) -> str:
    """Generate deterministic receipt identifier from lineage tuple."""
    seed = f"{fleet_id}|{vehicle_id}|{config_hash}|{cutoff_ts}|{vector_digest}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    return f"RCPT-{digest.upper()}"


def _row_to_receipt(row: Any) -> ReceiptRecord:
    return ReceiptRecord(
        receipt_id=str(row["receipt_id"]),
        fleet_id=str(row["fleet_id"]),
        vehicle_id=str(row["vehicle_id"]),
        view_version=str(row["view_version"]),
        config_hash=str(row["config_hash"]),
        coldstart_fallback_used=bool(row["coldstart_fallback_used"]),
        coldstart_tier=str(row["coldstart_tier"]),
        welford_count=int(row["welford_count"]),
        leaked_future_count=int(row["leaked_future_count"]),
        urgency_score=float(row["urgency_score"]),
        vector_digest=str(row["vector_digest"]),
        created_at=str(row["created_at"]),
        payload=json.loads(str(row["payload_json"])),
    )


class ReceiptWalLedger:
    """Persists feature lineage receipts in SQLite WAL and exports atomic snapshots."""

    def __init__(self, db: EvWalDatabase) -> None:
        self.db = db

    def upsert_receipts(self, receipts: list[ReceiptRecord]) -> int:
        """Persist receipt batch inside an atomic BEGIN IMMEDIATE SQLite transaction."""
        if not receipts:
            return 0
        with self.db.immediate_tx() as conn:
            for rec in receipts:
                conn.execute(
                    """
                    INSERT INTO ev_feature_receipts (
                        receipt_id, fleet_id, vehicle_id, view_version, config_hash,
                        coldstart_fallback_used, coldstart_tier, welford_count,
                        leaked_future_count, urgency_score, vector_digest,
                        payload_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(receipt_id) DO UPDATE SET
                        view_version = excluded.view_version,
                        config_hash = excluded.config_hash,
                        coldstart_fallback_used = excluded.coldstart_fallback_used,
                        coldstart_tier = excluded.coldstart_tier,
                        welford_count = excluded.welford_count,
                        leaked_future_count = excluded.leaked_future_count,
                        urgency_score = excluded.urgency_score,
                        vector_digest = excluded.vector_digest,
                        payload_json = excluded.payload_json,
                        created_at = excluded.created_at
                    """,
                    (
                        rec.receipt_id,
                        rec.fleet_id,
                        rec.vehicle_id,
                        rec.view_version,
                        rec.config_hash,
                        1 if rec.coldstart_fallback_used else 0,
                        rec.coldstart_tier,
                        rec.welford_count,
                        rec.leaked_future_count,
                        rec.urgency_score,
                        rec.vector_digest,
                        json.dumps(rec.payload, sort_keys=True, ensure_ascii=False),
                        rec.created_at,
                    ),
                )
        return len(receipts)

    def query_recent(self, limit: int = 20, fleet_id: str | None = None) -> list[ReceiptRecord]:
        """Fetch recent receipts ordered by creation timestamp descending."""
        bounded = max(1, min(200, int(limit)))
        with self.db.read_conn() as conn:
            if fleet_id:
                rows = conn.execute(
                    """
                    SELECT * FROM ev_feature_receipts
                    WHERE fleet_id = ?
                    ORDER BY created_at DESC, receipt_id DESC
                    LIMIT ?
                    """,
                    (fleet_id, bounded),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM ev_feature_receipts
                    ORDER BY created_at DESC, receipt_id DESC
                    LIMIT ?
                    """,
                    (bounded,),
                ).fetchall()
            return [_row_to_receipt(row) for row in rows]

    def export_snapshot_atomic(
        self,
        output_path: str | Path,
        receipts: list[ReceiptRecord],
        active_version: str,
        active_config_hash: str,
    ) -> tuple[Path, str]:
        """Atomically write receipt snapshot JSON file via tempfile + os.replace."""
        payload = {
            "exported_at": _utc_now_iso(),
            "active_view_version": active_version,
            "active_config_hash": active_config_hash,
            "receipt_count": len(receipts),
            "receipts": [rec.to_dict() for rec in receipts],
        }
        digest = canonical_sha256(payload)
        dest = atomic_write_json(output_path, payload)
        return dest, digest
