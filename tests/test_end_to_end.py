"""End-to-end integration tests for ev_maint_feats pipeline, CLI, and HTTP server."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ev_maint_feats.cli import run_degraded_command, run_demo_command
from ev_maint_feats.server import (
    EvMaintPipelineEngine,
    create_server,
    find_project_root,
    load_json_file,
)


class TestEndToEndWorkflow(unittest.TestCase):
    """End-to-end tests spanning M1..M7, version broadcast, CLI, and live HTTP server."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "e2e.db"
        self.root = find_project_root()
        self.telemetry = load_json_file(self.root / "sample_data" / "ev_bms_telemetry.json")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_e2e_config_hash_propagation_across_three_modules(self) -> None:
        """Evolving view propagates config_hash to M2 adapter, M4 coldstart, and M7 receipts."""
        engine = EvMaintPipelineEngine.from_project_defaults(db_path=self.db_path)
        v1_hash = engine.view_service.get_active_binding().config_hash
        self.assertEqual(engine.soh_adapter.active_config_hash, v1_hash)
        self.assertEqual(engine.coldstart.active_config_hash, v1_hash)
        self.assertEqual(engine.receipts.active_config_hash, v1_hash)

        # Populate coldstart cache under v1
        engine.pack_features(
            {
                "fleet_id": "FLT-CD-LOGISTICS-NEW",
                "cutoff_ts": self.telemetry["cutoff_ts"],
                "telemetry_events": self.telemetry["telemetry_events"],
                "alias_links": self.telemetry["alias_links"],
                "fleet_profiles": self.telemetry["fleet_profiles"],
            }
        )

        evo = engine.evolve_view(
            {"version_tag": "v2", "scale_mode": "percentage_v2", "expected_revision": 1}
        )
        v2_hash = evo["active_binding"]["config_hash"]
        self.assertNotEqual(v1_hash, v2_hash)
        self.assertEqual(engine.soh_adapter.active_config_hash, v2_hash)
        self.assertEqual(engine.coldstart.active_config_hash, v2_hash)
        self.assertEqual(engine.receipts.active_config_hash, v2_hash)
        self.assertGreaterEqual(engine.coldstart.invalidated_cache_entries, 1)

    def test_e2e_future_leakage_and_alias_merge_in_full_pack(self) -> None:
        """Full pack merges plate/VIN aliases and isolates future events and work orders."""
        engine = EvMaintPipelineEngine.from_project_defaults(db_path=self.db_path)
        engine.evolve_view({"version_tag": "v2", "scale_mode": "percentage_v2", "expected_revision": 1})
        out = engine.pack_features(
            {
                "fleet_id": "FLT-SZ-RIDE-01",
                "cutoff_ts": self.telemetry["cutoff_ts"],
                "telemetry_events": self.telemetry["telemetry_events"],
                "alias_links": self.telemetry["alias_links"],
                "work_orders": self.telemetry["work_orders"],
                "fleet_profiles": self.telemetry["fleet_profiles"],
                "receipt_export_path": str(self.tmp_dir / "e2e_receipts.json"),
            }
        )
        self.assertEqual(out["window_guard"]["leaked_future_events"], 1)
        self.assertEqual(out["window_guard"]["leaked_future_workorders"], 1)
        self.assertLess(out["feature_pack"]["max_single_batch_diff"], 1e-6)
        self.assertTrue((self.tmp_dir / "e2e_receipts.json").is_file())

    def test_cli_demo_produces_valid_summary(self) -> None:
        """CLI demo command returns complete v1->v2 evolution and coldstart JSON payload."""
        res = run_demo_command(db_path=str(self.tmp_dir / "cli_demo.db"))
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["coldstart_fleet_pack"]["coldstart"]["fallback_used"])
        self.assertEqual(res["evolve_result"]["active_binding"]["version_tag"], "v2")

    def test_cli_degraded_handles_dirty_cases(self) -> None:
        """CLI degraded command cleanly handles empty batch, NaN telemetry, and interval overlap."""
        res = run_degraded_command(db_path=str(self.tmp_dir / "cli_deg.db"))
        self.assertEqual(res["status"], "degraded_handled")
        self.assertEqual(res["empty_input"]["status"], "empty")
        self.assertEqual(res["malformed_telemetry"]["status"], "degraded")
        self.assertEqual(len(res["conflicting_prior_intervals"]), 1)

    def test_http_server_health_routes_pack_evolve_rollback_receipts(self) -> None:
        """Live ThreadingHTTPServer handles GET/POST endpoints and optimistic lock conflicts."""
        httpd, _ = create_server(host="127.0.0.1", port=0, db_path=self.db_path)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"

        def _req(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
            data = None if body is None else json.dumps(body).encode("utf-8")
            req = urllib.request.Request(
                f"{base}{path}",
                data=data,
                method=method,
                headers={"Content-Type": "application/json"} if data is not None else {},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        try:
            st, health = _req("GET", "/healthz")
            self.assertEqual(st, 200)
            self.assertEqual(health["active_view"], "v1")
            self.assertEqual(health["journal_mode"].lower(), "wal")

            st, routes = _req("GET", "/routes")
            self.assertEqual(st, 200)
            self.assertGreaterEqual(len(routes["routes"]), 6)

            st, evo = _req(
                "POST",
                "/api/v1/ev/view/evolve",
                {"version_tag": "v2", "scale_mode": "percentage_v2", "expected_revision": 1},
            )
            self.assertEqual(st, 200)
            self.assertEqual(evo["active_binding"]["revision"], 2)

            st_conflict, err_body = _req(
                "POST",
                "/api/v1/ev/view/evolve",
                {"version_tag": "v3", "scale_mode": "percentage_v2", "expected_revision": 1},
            )
            self.assertEqual(st_conflict, 409)
            self.assertEqual(err_body["error"], "optimistic_lock_conflict")

            st, pack = _req(
                "POST",
                "/api/v1/ev/features/pack",
                {
                    "fleet_id": "FLT-CD-LOGISTICS-NEW",
                    "cutoff_ts": self.telemetry["cutoff_ts"],
                    "telemetry_events": self.telemetry["telemetry_events"],
                    "alias_links": self.telemetry["alias_links"],
                    "fleet_profiles": self.telemetry["fleet_profiles"],
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(pack["coldstart"]["fallback_used"])

            st, rcpts = _req("GET", "/api/v1/ev/receipts/recent?limit=10")
            self.assertEqual(st, 200)
            self.assertGreaterEqual(rcpts["count"], 1)

            st, rb = _req(
                "POST",
                "/api/v1/ev/view/rollback",
                {"target_version_tag": "v1", "expected_revision": 2},
            )
            self.assertEqual(st, 200)
            self.assertEqual(rb["active_binding"]["version_tag"], "v1")
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)

    def test_http_server_rejects_stale_expected_config_hash(self) -> None:
        """HTTP pack endpoint returns 409 when caller passes stale expected_config_hash."""
        httpd, _ = create_server(host="127.0.0.1", port=0, db_path=self.db_path)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/ev/features/pack",
                data=json.dumps(
                    {
                        "fleet_id": "FLT-SZ-RIDE-01",
                        "cutoff_ts": self.telemetry["cutoff_ts"],
                        "telemetry_events": self.telemetry["telemetry_events"],
                        "expected_config_hash": "stale-deadbeef-0000",
                    }
                ).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 409)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
