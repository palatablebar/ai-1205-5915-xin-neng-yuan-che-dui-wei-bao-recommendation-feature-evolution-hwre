"""Public contracts for M7 feature pack lineage receipts and atomic snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ReceiptRecord:
    """Immutable audit receipt recording feature lineage, view hash, and cold-start path."""

    receipt_id: str
    fleet_id: str
    vehicle_id: str
    view_version: str
    config_hash: str
    coldstart_fallback_used: bool
    coldstart_tier: str
    welford_count: int
    leaked_future_count: int
    urgency_score: float
    vector_digest: str
    created_at: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "fleet_id": self.fleet_id,
            "vehicle_id": self.vehicle_id,
            "view_version": self.view_version,
            "config_hash": self.config_hash,
            "coldstart_fallback_used": self.coldstart_fallback_used,
            "coldstart_tier": self.coldstart_tier,
            "welford_count": self.welford_count,
            "leaked_future_count": self.leaked_future_count,
            "urgency_score": self.urgency_score,
            "vector_digest": self.vector_digest,
            "created_at": self.created_at,
            "payload": self.payload,
        }


@dataclass(frozen=True)
class ReceiptExportResult:
    """Summary returned after atomic JSON snapshot export."""

    output_path: str
    receipt_count: int
    snapshot_sha256: str
    active_view_version: str
    active_config_hash: str
