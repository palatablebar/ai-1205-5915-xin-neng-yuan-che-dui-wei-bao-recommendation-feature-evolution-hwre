"""Service facade for M7 feature lineage receipts, cold-start audit, and config_hash sync."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from ev_maint_feats.core.ev_wal_db import EvWalDatabase
from ev_maint_feats.ev_feature_receipt.contracts import (
    ReceiptExportResult,
    ReceiptRecord,
)
from ev_maint_feats.ev_feature_receipt.receipt_ledger import (
    ReceiptWalLedger,
    build_receipt_id,
)
from ev_maint_feats.ev_view_version_db.contracts import (
    ViewVersionBinding,
    compute_view_config_hash,
)
from ev_maint_feats.fleet_zscore_reducer.contracts import FleetStatsSnapshot
from ev_maint_feats.new_fleet_coldstart.contracts import ColdStartEstimate
from ev_maint_feats.service_vector_assembler.contracts import AssembledFeaturePack


def _default_binding() -> ViewVersionBinding:
    edges = (0.0, 0.7, 0.8, 0.9, 1.01)
    return ViewVersionBinding(
        view_name="ev_maint_soh_view",
        version_tag="v1",
        revision=1,
        config_hash=compute_view_config_hash(
            "ev_maint_soh_view", "v1", "fraction_v1", edges, "ohm", "percent_0_100"
        ),
        scale_mode="fraction_v1",
        soh_bin_edges=edges,
        dcir_unit="ohm",
        fast_charge_unit="percent_0_100",
        updated_at="1970-01-01T00:00:00Z",
    )


class FeatureReceiptService:
    """Records immutable feature-pack receipts and observes active view config_hash updates."""

    observer_name = "ev_feature_receipt"

    def __init__(
        self,
        db: EvWalDatabase,
        initial_binding: ViewVersionBinding | None = None,
    ) -> None:
        self.db = db
        self.ledger = ReceiptWalLedger(db)
        self._binding = initial_binding or _default_binding()
        self.seen_config_hashes: list[tuple[str, str, str]] = []

    @property
    def active_config_hash(self) -> str:
        return self._binding.config_hash

    @property
    def active_view_version(self) -> str:
        return self._binding.version_tag

    def on_view_config_changed(self, binding: ViewVersionBinding, reason: str = "broadcast") -> None:
        """Synchronize active view config_hash from ViewVersionService broadcasts."""
        self._binding = binding
        self.seen_config_hashes.append((binding.version_tag, binding.config_hash, reason))

    def record_feature_pack(
        self,
        pack: AssembledFeaturePack,
        fleet_snapshot: FleetStatsSnapshot,
        coldstart: ColdStartEstimate,
    ) -> list[ReceiptRecord]:
        """Persist per-vehicle receipts (or a fleet fallback receipt when empty)."""
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        leaked_total = fleet_snapshot.leaked_future_events + fleet_snapshot.leaked_future_workorders
        records: list[ReceiptRecord] = []

        if not pack.vectors:
            digest = build_receipt_id(
                fleet_snapshot.fleet_id,
                "FLEET-EMPTY-FALLBACK",
                pack.config_hash,
                pack.cutoff_ts,
                "empty",
            )
            records.append(
                ReceiptRecord(
                    receipt_id=digest,
                    fleet_id=fleet_snapshot.fleet_id,
                    vehicle_id="FLEET-EMPTY-FALLBACK",
                    view_version=pack.view_version,
                    config_hash=pack.config_hash,
                    coldstart_fallback_used=coldstart.coldstart_fallback_used,
                    coldstart_tier=coldstart.selected_tier,
                    welford_count=fleet_snapshot.included_event_count,
                    leaked_future_count=leaked_total,
                    urgency_score=0.0,
                    vector_digest="empty",
                    created_at=now_iso,
                    payload={
                        "mode": "empty_fleet_degraded_receipt",
                        "prior_id": coldstart.selected_prior_id,
                        "shrinkage_alpha": coldstart.shrinkage_alpha,
                        "blended_soh_pct": coldstart.blended_soh_pct,
                    },
                )
            )
        else:
            for vec in pack.vectors:
                rcpt_id = build_receipt_id(
                    vec.fleet_id,
                    vec.canonical_vehicle_id,
                    vec.config_hash,
                    vec.cutoff_ts,
                    vec.vector_digest,
                )
                records.append(
                    ReceiptRecord(
                        receipt_id=rcpt_id,
                        fleet_id=vec.fleet_id,
                        vehicle_id=vec.canonical_vehicle_id,
                        view_version=vec.view_version,
                        config_hash=vec.config_hash,
                        coldstart_fallback_used=vec.coldstart_fallback_used,
                        coldstart_tier=vec.coldstart_tier,
                        welford_count=fleet_snapshot.included_event_count,
                        leaked_future_count=leaked_total,
                        urgency_score=vec.urgency_score,
                        vector_digest=vec.vector_digest,
                        created_at=now_iso,
                        payload={
                            "priority_tier": vec.priority_tier,
                            "prior_id": coldstart.selected_prior_id,
                            "shrinkage_alpha": coldstart.shrinkage_alpha,
                            "feature_values": dict(zip(vec.feature_names, vec.values)),
                            "max_single_batch_diff": pack.max_single_batch_diff,
                        },
                    )
                )

        self.ledger.upsert_receipts(records)
        return records

    def recent_receipts(self, limit: int = 20, fleet_id: str | None = None) -> list[ReceiptRecord]:
        """Query recently stored lineage receipts."""
        return self.ledger.query_recent(limit=limit, fleet_id=fleet_id)

    def export_recent_atomic(
        self,
        output_path: str | Path,
        limit: int = 50,
        fleet_id: str | None = None,
    ) -> ReceiptExportResult:
        """Atomically export recent receipts to JSON snapshot file."""
        rows = self.recent_receipts(limit=limit, fleet_id=fleet_id)
        dest, digest = self.ledger.export_snapshot_atomic(
            output_path=output_path,
            receipts=rows,
            active_version=self._binding.version_tag,
            active_config_hash=self._binding.config_hash,
        )
        return ReceiptExportResult(
            output_path=str(dest),
            receipt_count=len(rows),
            snapshot_sha256=digest,
            active_view_version=self._binding.version_tag,
            active_config_hash=self._binding.config_hash,
        )
