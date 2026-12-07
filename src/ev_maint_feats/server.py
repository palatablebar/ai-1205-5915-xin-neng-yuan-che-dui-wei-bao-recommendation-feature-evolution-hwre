"""HTTP server and unified feature-pipeline coordinator for ev_maint_feats."""

from __future__ import annotations

import json
import os
import signal
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse

from ev_maint_feats.bms_event_normalizer import BmsNormalizerService
from ev_maint_feats.core import EvWalDatabase, resolve_db_path
from ev_maint_feats.ev_feature_receipt import FeatureReceiptService
from ev_maint_feats.ev_view_version_db import (
    OptimisticLockConflictError,
    ViewNotFoundError,
    ViewVersionService,
)
from ev_maint_feats.fleet_zscore_reducer import FleetZScoreReducerService
from ev_maint_feats.maint_grading import (
    GradeDecisionNotFoundError,
    GradingInputError,
    GradingPolicy,
    MaintGradingService,
)
from ev_maint_feats.new_fleet_coldstart import (
    NewFleetColdStartService,
    PriorIntervalConflictError,
)
from ev_maint_feats.service_vector_assembler import VectorAssemblerService
from ev_maint_feats.soh_schema_adapter import (
    ConfigHashMismatchError,
    SohSchemaAdapterService,
)

ROUTES_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness probe and active view config_hash"},
    {"method": "GET", "path": "/routes", "summary": "Registered HTTP API routes"},
    {"method": "POST", "path": "/api/v1/ev/features/pack", "summary": "Normalize, adapt, reduce, coldstart-blend, assemble, and persist receipts"},
    {"method": "POST", "path": "/api/v1/ev/grading/evaluate", "summary": "Grade partially-missing battery telemetry with present-only fleet baselines and pending-review rules"},
    {"method": "POST", "path": "/api/v1/ev/grading/grade", "summary": "Alias of /api/v1/ev/grading/evaluate"},
    {"method": "POST", "path": "/api/v1/ev/grading/pack", "summary": "Alias of /api/v1/ev/grading/evaluate (fleet feature packaging with grades)"},
    {"method": "POST", "path": "/api/v1/ev/features/grade", "summary": "Alias of /api/v1/ev/grading/evaluate under the features namespace"},
    {"method": "POST", "path": "/api/v1/ev/grading/supplement", "summary": "Merge a supplemented original message and re-grade the same cutoff, invalidating the old grade"},
    {"method": "GET", "path": "/api/v1/ev/grading/decisions/recent", "summary": "Query recent maintenance grade decisions and supersession chain"},
    {"method": "GET", "path": "/api/v1/ev/grading/recent", "summary": "Alias of /api/v1/ev/grading/decisions/recent"},
    {"method": "GET", "path": "/api/v1/ev/grading/decisions/active", "summary": "Query the active grade for fleet/vehicle/cutoff"},
    {"method": "POST", "path": "/api/v1/ev/view/evolve", "summary": "Optimistic-lock view schema evolution and config_hash broadcast"},
    {"method": "POST", "path": "/api/v1/ev/view/rollback", "summary": "Optimistic-lock view rollback and cache invalidation"},
    {"method": "GET", "path": "/api/v1/ev/receipts/recent", "summary": "Query recent feature pack lineage receipts"},
)


def find_project_root() -> Path:
    """Locate project root containing configs/ and sample_data/."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "configs").is_dir() and (parent / "sample_data").is_dir():
            return parent
    return Path.cwd()


def load_json_file(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class EvMaintPipelineEngine:
    """Wires M1..M7 services with SQLite WAL persistence and config_hash observer sync."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        priors_data: list[dict[str, Any]] | None = None,
        allowed_vendors: list[str] | None = None,
        min_samples_for_empirical: int = 15,
        grading_policy: GradingPolicy | dict[str, Any] | None = None,
    ) -> None:
        self.db = EvWalDatabase(resolve_db_path(db_path))
        self.view_service = ViewVersionService(self.db, auto_bootstrap=True)
        self.normalizer = BmsNormalizerService(allowed_vendors=allowed_vendors)
        self.soh_adapter = SohSchemaAdapterService()
        self.zscore_reducer = FleetZScoreReducerService()
        self.coldstart = NewFleetColdStartService(
            priors=priors_data,
            min_samples_for_empirical=min_samples_for_empirical,
        )
        self.assembler = VectorAssemblerService()
        self.receipts = FeatureReceiptService(self.db)
        self.grading = MaintGradingService(db=self.db, policy=grading_policy)

        # Register 3 downstream observers for config_hash propagation
        self.view_service.register_observer(self.soh_adapter)
        self.view_service.register_observer(self.coldstart)
        self.view_service.register_observer(self.receipts)

    @classmethod
    def from_project_defaults(cls, db_path: str | Path | None = None) -> EvMaintPipelineEngine:
        root = find_project_root()
        policies_path = root / "configs" / "ev_maint_policies.json"
        priors_path = root / "sample_data" / "fleet_coldstart_priors.json"
        grading_policy_path = root / "configs" / "maint_grading_policy.json"

        allowed_vendors: list[str] | None = None
        min_samples = 15
        if policies_path.is_file():
            pol = load_json_file(policies_path)
            allowed_vendors = pol.get("normalization_policy", {}).get("allowed_vendors")
            min_samples = int(pol.get("coldstart_policy", {}).get("min_samples_for_empirical", 15))

        priors: list[dict[str, Any]] | None = None
        if priors_path.is_file():
            priors = load_json_file(priors_path).get("priors")

        grading_policy: GradingPolicy | None = None
        if grading_policy_path.is_file():
            grading_policy = GradingPolicy.from_mapping(load_json_file(grading_policy_path))

        return cls(
            db_path=db_path,
            priors_data=priors,
            allowed_vendors=allowed_vendors,
            min_samples_for_empirical=min_samples,
            grading_policy=grading_policy,
        )

    def pack_features(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Run full M1 -> M2 -> M3 -> M4 -> M5 -> M7 feature packing pipeline for a fleet."""
        fleet_id = str(payload.get("fleet_id") or "FLT-SZ-RIDE-01").strip()
        cutoff_ts = int(payload.get("cutoff_ts") or 1764892800)
        raw_events = payload.get("telemetry_events") or []
        alias_links = payload.get("alias_links") or []
        work_orders = payload.get("work_orders") or []
        fleet_profiles = payload.get("fleet_profiles") or {}
        fleet_profile = payload.get("fleet_profile") or fleet_profiles.get(fleet_id) or {}
        expected_hash = payload.get("expected_config_hash")
        receipt_out = payload.get("receipt_export_path")

        norm_batch = self.normalizer.normalize_batch(raw_events, alias_links=alias_links)
        adapted_batch = self.soh_adapter.adapt_events(
            norm_batch.valid_events,
            expected_config_hash=expected_hash,
        )
        snapshot = self.zscore_reducer.reduce_fleet(
            fleet_id=fleet_id,
            records=adapted_batch.records,
            cutoff_ts=cutoff_ts,
            workorders=work_orders,
            alias_map=norm_batch.canonical_alias_map,
        )
        coldstart_est = self.coldstart.estimate_fleet_baseline(snapshot, profile=fleet_profile)
        pack = self.assembler.assemble_fleet_pack(
            adapted_records=adapted_batch.records,
            fleet_snapshot=snapshot,
            coldstart_estimate=coldstart_est,
            view_binding=self.view_service.get_active_binding(),
        )
        stored_receipts = self.receipts.record_feature_pack(pack, snapshot, coldstart_est)

        # M8 missing-field tolerant grading: runs on the RAW messages so that a
        # missing metric never drops the rest of the measured data (M1's strict
        # whole-event quarantine is intentionally not used for this path). Scope
        # to the packed fleet, mirroring M3's fleet filter.
        fleet_raw_events = [
            event
            for event in raw_events
            if isinstance(event, Mapping)
            and str(event.get("fleet_id") or fleet_id).strip() == fleet_id
        ]
        grading_run = self.grading.evaluate_payload(
            {
                "fleet_id": fleet_id,
                "cutoff_ts": cutoff_ts,
                "telemetry_events": fleet_raw_events,
                "alias_links": alias_links,
                "grading_policy": payload.get("grading_policy"),
            }
        )

        export_info = None
        if receipt_out:
            exp = self.receipts.export_recent_atomic(receipt_out, limit=50, fleet_id=fleet_id)
            export_info = {
                "output_path": exp.output_path,
                "receipt_count": exp.receipt_count,
                "snapshot_sha256": exp.snapshot_sha256,
            }

        return {
            "fleet_id": fleet_id,
            "cutoff_ts": cutoff_ts,
            "normalization": {
                "status": norm_batch.status,
                "valid_count": len(norm_batch.valid_events),
                "quarantined_count": len(norm_batch.quarantined_events),
                "cluster_count": norm_batch.cluster_count,
            },
            "view_binding": {
                "version_tag": adapted_batch.view_version,
                "config_hash": adapted_batch.config_hash,
                "scale_mode": adapted_batch.scale_mode,
                "rescaled_count": adapted_batch.rescaled_count,
            },
            "window_guard": {
                "included_events": snapshot.included_event_count,
                "leaked_future_events": snapshot.leaked_future_events,
                "included_workorders": snapshot.included_workorders,
                "leaked_future_workorders": snapshot.leaked_future_workorders,
            },
            "coldstart": {
                "fallback_used": coldstart_est.coldstart_fallback_used,
                "selected_tier": coldstart_est.selected_tier,
                "selected_prior_id": coldstart_est.selected_prior_id,
                "shrinkage_alpha": coldstart_est.shrinkage_alpha,
                "blended_soh_pct": coldstart_est.blended_soh_pct,
                "cache_hit": coldstart_est.cache_hit,
            },
            "maint_grading": grading_run.to_dict(),
            "feature_pack": {
                "batch_size": pack.batch_size,
                "max_single_batch_diff": pack.max_single_batch_diff,
                "vectors": [
                    {
                        "vehicle_id": vec.canonical_vehicle_id,
                        "urgency_score": vec.urgency_score,
                        "priority_tier": vec.priority_tier,
                        "vector_digest": vec.vector_digest,
                        "values": list(vec.values),
                    }
                    for vec in pack.vectors
                ],
            },
            "receipt_ids": [r.receipt_id for r in stored_receipts],
            "receipt_export": export_info,
        }

    def grade_missing_telemetry(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Run M8 missing-field tolerant grading and return the full receipt run."""
        return self.grading.evaluate_payload(payload).to_dict()

    def supplement_missing_telemetry(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Merge a supplemented original message, re-grade same cutoff, invalidate old."""
        return self.grading.supplement_payload(payload).to_dict()

    def query_grade_decisions(
        self,
        limit: int = 20,
        fleet_id: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        rows = self.grading.recent_decisions(limit=limit, fleet_id=fleet_id, status=status)
        return {
            "count": len(rows),
            "policy_hash": self.grading.policy.policy_hash,
            "decisions": [row.to_dict() for row in rows],
        }

    def query_active_grade(
        self, fleet_id: str, vehicle_id: str, cutoff_ts: int
    ) -> dict[str, Any]:
        decision = self.grading.active_decision(fleet_id, vehicle_id, cutoff_ts)
        return {"decision": decision.to_dict() if decision else None}

    def evolve_view(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Evolve active view version with optimistic revision check and broadcast config_hash."""
        current = self.view_service.get_active_binding()
        expected_rev = int(payload.get("expected_revision", current.revision))
        version_tag = str(payload.get("version_tag") or "v2").strip()
        scale_mode = str(payload.get("scale_mode") or "percentage_v2").strip()
        edges = payload.get("soh_bin_edges")
        evt = self.view_service.evolve_view(
            version_tag=version_tag,
            scale_mode=scale_mode,
            expected_revision=expected_rev,
            soh_bin_edges=edges,
            dcir_unit=payload.get("dcir_unit"),
            fast_charge_unit=payload.get("fast_charge_unit"),
            actor=str(payload.get("actor") or "api"),
            reason=str(payload.get("reason") or "api_evolve"),
        )
        return {
            "action": evt.action,
            "previous_version": evt.previous_binding.version_tag if evt.previous_binding else None,
            "active_binding": evt.active_binding.to_dict(),
            "notified_subscribers": list(evt.notified_subscribers),
            "coldstart_invalidated_entries": self.coldstart.invalidated_cache_entries,
        }

    def rollback_view(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Roll back active view version with optimistic lock and broadcast config_hash."""
        current = self.view_service.get_active_binding()
        expected_rev = int(payload.get("expected_revision", current.revision))
        target_tag = str(payload.get("target_version_tag") or "v1").strip()
        evt = self.view_service.rollback_view(
            target_version_tag=target_tag,
            expected_revision=expected_rev,
            actor=str(payload.get("actor") or "api"),
            reason=str(payload.get("reason") or "api_rollback"),
        )
        return {
            "action": evt.action,
            "previous_version": evt.previous_binding.version_tag if evt.previous_binding else None,
            "active_binding": evt.active_binding.to_dict(),
            "notified_subscribers": list(evt.notified_subscribers),
            "coldstart_invalidated_entries": self.coldstart.invalidated_cache_entries,
        }


def make_http_handler(engine: EvMaintPipelineEngine) -> type[BaseHTTPRequestHandler]:
    """Bind EvMaintPipelineEngine into a ThreadingHTTPServer request handler class."""

    class EvMaintRequestHandler(BaseHTTPRequestHandler):
        server_version = "EvMaintFeats/0.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: Any) -> None:
            raw = json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON request body must be an object")
            return parsed

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if path == "/healthz":
                binding = engine.view_service.get_active_binding()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "ev-maint-feats",
                        "journal_mode": engine.db.journal_mode(),
                        "active_view": binding.version_tag,
                        "revision": binding.revision,
                        "config_hash": binding.config_hash,
                    },
                )
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": list(ROUTES_CATALOG)})
                return
            if path == "/api/v1/ev/receipts/recent":
                limit = int((qs.get("limit") or ["20"])[0])
                fleet_id = (qs.get("fleet_id") or [None])[0]
                rows = engine.receipts.recent_receipts(limit=limit, fleet_id=fleet_id)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "count": len(rows),
                        "active_config_hash": engine.receipts.active_config_hash,
                        "receipts": [r.to_dict() for r in rows],
                    },
                )
                return
            if path in (
                "/api/v1/ev/grading/decisions/recent",
                "/api/v1/ev/grading/recent",
            ):
                limit = int((qs.get("limit") or ["20"])[0])
                fleet_id = (qs.get("fleet_id") or [None])[0]
                status = (qs.get("status") or [None])[0]
                self._send_json(
                    HTTPStatus.OK,
                    engine.query_grade_decisions(limit=limit, fleet_id=fleet_id, status=status),
                )
                return
            if path == "/api/v1/ev/grading/decisions/active":
                fleet_id = (qs.get("fleet_id") or [""])[0]
                vehicle_id = (qs.get("vehicle_id") or [""])[0]
                cutoff_ts = int((qs.get("cutoff_ts") or ["0"])[0])
                self._send_json(
                    HTTPStatus.OK,
                    engine.query_active_grade(fleet_id=fleet_id, vehicle_id=vehicle_id, cutoff_ts=cutoff_ts),
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "path": path})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                body = self._read_json_body()
                if path == "/api/v1/ev/features/pack":
                    self._send_json(HTTPStatus.OK, engine.pack_features(body))
                    return
                if path in (
                    "/api/v1/ev/grading/evaluate",
                    "/api/v1/ev/grading/grade",
                    "/api/v1/ev/grading/pack",
                    "/api/v1/ev/features/grade",
                ):
                    self._send_json(HTTPStatus.OK, engine.grade_missing_telemetry(body))
                    return
                if path == "/api/v1/ev/grading/supplement":
                    self._send_json(HTTPStatus.OK, engine.supplement_missing_telemetry(body))
                    return
                if path == "/api/v1/ev/view/evolve":
                    self._send_json(HTTPStatus.OK, engine.evolve_view(body))
                    return
                if path == "/api/v1/ev/view/rollback":
                    self._send_json(HTTPStatus.OK, engine.rollback_view(body))
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "path": path})
            except GradeDecisionNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "grade_decision_not_found", "detail": str(exc)})
            except OptimisticLockConflictError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": "optimistic_lock_conflict", "detail": str(exc)})
            except ConfigHashMismatchError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": "config_hash_mismatch", "detail": str(exc)})
            except (ViewNotFoundError, PriorIntervalConflictError, GradingInputError, ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "bad_request", "detail": str(exc)})

    return EvMaintRequestHandler


def create_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    db_path: str | Path | None = None,
) -> tuple[ThreadingHTTPServer, EvMaintPipelineEngine]:
    """Instantiate ThreadingHTTPServer bound to EvMaintPipelineEngine."""
    engine = EvMaintPipelineEngine.from_project_defaults(db_path=db_path)
    handler_cls = make_http_handler(engine)
    httpd = ThreadingHTTPServer((host, port), handler_cls)
    return httpd, engine


def main(argv: list[str] | None = None) -> int:
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0")
    httpd, _ = create_server(host=host, port=port)

    def _shutdown(_signum: int, _frame: Any) -> None:
        httpd.shutdown()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
