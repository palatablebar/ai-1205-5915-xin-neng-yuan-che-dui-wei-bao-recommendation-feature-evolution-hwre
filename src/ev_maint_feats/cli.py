"""Command-line interface for ev_maint_feats (demo, degraded, pack-features, evolve-view)."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from ev_maint_feats.new_fleet_coldstart import NewFleetColdStartService
from ev_maint_feats.server import (
    EvMaintPipelineEngine,
    find_project_root,
    load_json_file,
)


def run_demo_command(db_path: str | None = None) -> dict[str, Any]:
    """Run full demo workflow: v1->v2 view evolution, config_hash broadcast, mature + coldstart packing."""
    root = find_project_root()
    telemetry = load_json_file(root / "sample_data" / "ev_bms_telemetry.json")
    with tempfile.TemporaryDirectory(prefix="ev_maint_demo_") as tmpdir:
        resolved_db = db_path or str(Path(tmpdir) / "demo.db")
        receipt_out = str(Path(tmpdir) / "demo_receipts.json")
        engine = EvMaintPipelineEngine.from_project_defaults(db_path=resolved_db)

        v1_pack = engine.pack_features(
            {
                "fleet_id": "FLT-SZ-RIDE-01",
                "cutoff_ts": telemetry["cutoff_ts"],
                "telemetry_events": telemetry["telemetry_events"],
                "alias_links": telemetry["alias_links"],
                "work_orders": telemetry["work_orders"],
                "fleet_profiles": telemetry["fleet_profiles"],
            }
        )

        # Warm coldstart cache under v1, then evolve to v2 to verify hash broadcast & cache invalidation
        active_rev = engine.view_service.get_active_binding().revision
        evolve_res = engine.evolve_view(
            {
                "version_tag": "v2",
                "scale_mode": "percentage_v2",
                "expected_revision": active_rev,
                "reason": "cli_demo_v2_upgrade",
            }
        )

        v2_mature = engine.pack_features(
            {
                "fleet_id": "FLT-SZ-RIDE-01",
                "cutoff_ts": telemetry["cutoff_ts"],
                "telemetry_events": telemetry["telemetry_events"],
                "alias_links": telemetry["alias_links"],
                "work_orders": telemetry["work_orders"],
                "fleet_profiles": telemetry["fleet_profiles"],
            }
        )
        v2_coldstart = engine.pack_features(
            {
                "fleet_id": "FLT-CD-LOGISTICS-NEW",
                "cutoff_ts": telemetry["cutoff_ts"],
                "telemetry_events": telemetry["telemetry_events"],
                "alias_links": telemetry["alias_links"],
                "work_orders": telemetry["work_orders"],
                "fleet_profiles": telemetry["fleet_profiles"],
                "receipt_export_path": receipt_out,
            }
        )
        return {
            "command": "demo",
            "status": "ok",
            "v1_config_hash": v1_pack["view_binding"]["config_hash"],
            "evolve_result": evolve_res,
            "mature_fleet_pack": v2_mature,
            "coldstart_fleet_pack": v2_coldstart,
        }


def run_degraded_command(db_path: str | None = None) -> dict[str, Any]:
    """Run dirty/degraded edge cases: empty input, NaN/missing-ID, zero-variance, conflicting intervals."""
    root = find_project_root()
    dirty = load_json_file(root / "sample_data" / "dirty_ev_maint_cases.json")
    with tempfile.TemporaryDirectory(prefix="ev_maint_degraded_") as tmpdir:
        resolved_db = db_path or str(Path(tmpdir) / "degraded.db")
        engine = EvMaintPipelineEngine.from_project_defaults(db_path=resolved_db)

        empty_norm = engine.normalizer.normalize_batch(dirty["empty_batch_events"])
        malformed_norm = engine.normalizer.normalize_batch(dirty["malformed_telemetry"])
        zv_pack = engine.pack_features(
            {
                "fleet_id": "FLT-CONST-01",
                "cutoff_ts": dirty["cutoff_ts"],
                "telemetry_events": dirty["zero_variance_fleet"],
            }
        )
        conflicts = NewFleetColdStartService.inspect_conflicts(dirty["conflicting_priors"])
        return {
            "command": "degraded",
            "status": "degraded_handled",
            "empty_input": {
                "status": empty_norm.status,
                "valid_count": len(empty_norm.valid_events),
                "reasons": list(empty_norm.diagnostic_reasons),
            },
            "malformed_telemetry": {
                "status": malformed_norm.status,
                "valid_count": len(malformed_norm.valid_events),
                "quarantined": [
                    {"seq_id": q.seq_id, "reason": q.reason}
                    for q in malformed_norm.quarantined_events
                ],
            },
            "zero_variance_fleet": {
                "batch_size": zv_pack["feature_pack"]["batch_size"],
                "max_single_batch_diff": zv_pack["feature_pack"]["max_single_batch_diff"],
                "vectors": zv_pack["feature_pack"]["vectors"],
            },
            "conflicting_prior_intervals": conflicts,
        }


def run_pack_features_command(args: argparse.Namespace) -> dict[str, Any]:
    root = find_project_root()
    src_path = Path(args.input) if args.input else (root / "sample_data" / "ev_bms_telemetry.json")
    payload = load_json_file(src_path)
    if args.fleet_id:
        payload["fleet_id"] = args.fleet_id
    if args.cutoff_ts is not None:
        payload["cutoff_ts"] = args.cutoff_ts
    if args.receipt_out:
        payload["receipt_export_path"] = args.receipt_out
    engine = EvMaintPipelineEngine.from_project_defaults(db_path=args.db_path)
    return engine.pack_features(payload)


def run_evolve_view_command(args: argparse.Namespace) -> dict[str, Any]:
    engine = EvMaintPipelineEngine.from_project_defaults(db_path=args.db_path)
    active = engine.view_service.get_active_binding()
    expected_rev = active.revision if args.expected_revision is None else args.expected_revision
    return engine.evolve_view(
        {
            "version_tag": args.version_tag,
            "scale_mode": args.scale_mode,
            "expected_revision": expected_rev,
            "reason": args.reason,
        }
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ev_maint_feats.cli",
        description="EV fleet maintenance feature evolution and cold-start CLI",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_demo = sub.add_parser("demo", help="Run standard v1->v2 evolution and coldstart demo")
    p_demo.add_argument("--db-path", default=None, help="Optional SQLite DB path")

    p_deg = sub.add_parser("degraded", help="Run dirty and degraded boundary diagnostics")
    p_deg.add_argument("--db-path", default=None, help="Optional SQLite DB path")

    p_pack = sub.add_parser("pack-features", help="Pack EV fleet maintenance features from JSON")
    p_pack.add_argument("--input", default=None, help="Input telemetry JSON path")
    p_pack.add_argument("--fleet-id", default=None, help="Target fleet ID")
    p_pack.add_argument("--cutoff-ts", type=int, default=None, help="Strict observation cutoff epoch")
    p_pack.add_argument("--db-path", default=None, help="SQLite DB path")
    p_pack.add_argument("--receipt-out", default=None, help="Atomic JSON receipt snapshot output path")

    p_evo = sub.add_parser("evolve-view", help="Evolve active view schema with optimistic lock")
    p_evo.add_argument("--version-tag", required=True, help="Target view version tag (e.g. v2)")
    p_evo.add_argument("--scale-mode", default="percentage_v2", help="View scale mode")
    p_evo.add_argument("--expected-revision", type=int, default=None, help="Expected revision")
    p_evo.add_argument("--reason", default="cli_evolve", help="Evolution audit reason")
    p_evo.add_argument("--db-path", default=None, help="SQLite DB path")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.subcommand == "demo":
        out = run_demo_command(db_path=args.db_path)
    elif args.subcommand == "degraded":
        out = run_degraded_command(db_path=args.db_path)
    elif args.subcommand == "pack-features":
        out = run_pack_features_command(args)
    elif args.subcommand == "evolve-view":
        out = run_evolve_view_command(args)
    else:
        parser.error(f"Unknown subcommand: {args.subcommand}")
        return 2
    print(json.dumps(out, indent=2, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
