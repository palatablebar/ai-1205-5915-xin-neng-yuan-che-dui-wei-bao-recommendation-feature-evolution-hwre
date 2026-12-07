"""Tests for M8 missing-field tolerant maintenance grading.

Covers the four business invariants from the requirement:

1. A missing field must not drop the rest of the measured message.
2. Missing slots are excluded from that metric's fleet baseline.
3. Ambiguous criticality is marked ``pending_review`` and cannot use the
   regular scheduling queue.
4. After the original message is supplemented, a feature update at the same
   cutoff invalidates the old grade and the new receipt carries the basis.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ev_maint_feats.cli import run_grade_missing_command
from ev_maint_feats.grading import MaintGradingService as ShimService
from ev_maint_feats.maint_grading import (
    GRADE_CRITICAL,
    GRADE_PENDING_REVIEW,
    GradeDecisionNotFoundError,
    GradingPolicy,
    MaintGradingService,
)
from ev_maint_feats.maint_grading.baseline import compute_metric_baselines
from ev_maint_feats.maint_grading.partial_parser import (
    build_alias_index,
    merge_supplement,
    parse_partial_message,
)
from ev_maint_feats.server import create_server, find_project_root, load_json_file


def _policy() -> GradingPolicy:
    return GradingPolicy.default()


def _msg(**overrides: object) -> dict:
    base: dict[str, object] = {
        "seq_id": "MSG-T",
        "fleet_id": "FLT-T",
        "vin": "VINTEST0000000001",
        "plate": "粤A-T0001",
        "pack_sn": "PACK-T-001",
        "source_vendor": "CATL-G3",
        "event_ts": 1_764_806_400,
        "schema_version": "v2",
    }
    base.update(overrides)
    return base


class TestPartialMessagePreservation(unittest.TestCase):
    """Per-field parsing keeps every arrived measurement."""

    def test_partial_message_keeps_present_measurements_and_lists_missing(self) -> None:
        policy = _policy()
        raw = _msg(soh_raw=96.2, daily_mileage_km=182.0)  # dcir/temp/imbalance/fc absent
        message = parse_partial_message(raw, policy)

        self.assertEqual(len(message.observations), len(policy.metrics))
        soh = message.observation("soh_pct")
        self.assertIsNotNone(soh)
        self.assertEqual(soh.status, "present")
        self.assertAlmostEqual(soh.value, 96.2, places=6)
        self.assertEqual(soh.raw_field, "soh_raw")

        for metric in ("dcir_mohm", "cell_temp_delta_c", "cell_imbalance_mv", "fast_charge_ratio"):
            obs = message.observation(metric)
            self.assertEqual(obs.status, "missing", metric)
            self.assertIsNone(obs.value)
            self.assertEqual(obs.reason, "absent")

        mileage = message.observation("daily_mileage_km")
        self.assertEqual(mileage.status, "present")
        self.assertEqual(mileage.value, 182.0)
        # The original payload is retained verbatim for the supplement receipt.
        self.assertEqual(message.raw["soh_raw"], 96.2)
        self.assertEqual(message.raw["daily_mileage_km"], 182.0)
        self.assertEqual(set(message.present_metrics), {"soh_pct", "daily_mileage_km"})

    def test_blank_and_null_slots_are_missing_not_zero(self) -> None:
        message = parse_partial_message(
            _msg(soh_raw="   ", dcir_raw=None, cell_temp_delta_c="null"), _policy()
        )
        self.assertEqual(message.observation("soh_pct").status, "missing")
        self.assertEqual(message.observation("dcir_mohm").status, "missing")
        self.assertEqual(message.observation("cell_temp_delta_c").status, "missing")

    def test_unparseable_and_out_of_range_slots_are_isolated(self) -> None:
        message = parse_partial_message(
            _msg(soh_raw="not-a-number", dcir_raw=-5.0, cell_imbalance_mv=9999.0),
            _policy(),
        )
        self.assertEqual(message.observation("soh_pct").status, "invalid")
        self.assertEqual(message.observation("soh_pct").reason, "non_numeric")
        dcir = message.observation("dcir_mohm")
        self.assertEqual(dcir.status, "invalid")
        self.assertTrue(dcir.reason.startswith("out_of_range"))
        imb = message.observation("cell_imbalance_mv")
        self.assertEqual(imb.status, "invalid")
        self.assertTrue(imb.reason.startswith("out_of_range"))
        # Other fields in the same message survive.
        self.assertEqual(message.observation("cell_temp_delta_c").status, "missing")

    def test_legacy_v1_scales_canonicalize_for_grading(self) -> None:
        message = parse_partial_message(
            _msg(
                schema_version="v1",
                soh_raw=0.874,
                dcir_raw=0.0365,
                fast_charge_raw=62.5,
                cell_temp_delta_c=5.4,
                cell_imbalance_mv=18.0,
            ),
            _policy(),
        )
        self.assertAlmostEqual(message.observation("soh_pct").value, 87.4, places=5)
        self.assertAlmostEqual(message.observation("dcir_mohm").value, 36.5, places=5)
        self.assertAlmostEqual(message.observation("fast_charge_ratio").value, 0.625, places=5)

    def test_alias_index_resolves_plate_only_message_to_vin_representative(self) -> None:
        links = [
            {
                "vin": "VINTEST0000000001",
                "plate": "粤A-T0001",
                "pack_sn": "PACK-T-001",
            }
        ]
        index = build_alias_index(links, [_msg(vin="", pack_sn="", plate="粤A-T0001")])
        message = parse_partial_message(_msg(vin="", pack_sn="", plate="粤A-T0001"), _policy(), index)
        self.assertEqual(message.vehicle_id, "vin:VINTEST0000000001")
        self.assertGreaterEqual(message.alias_cluster_size, 2)

    def test_merge_supplement_fills_only_missing_and_keeps_original(self) -> None:
        original = _msg(soh_raw=96.2)
        supplement = {
            "completes_seq_id": "MSG-T",
            "fields": {"dcir_raw": 78.5, "cell_temp_delta_c": 12.8},
        }
        merged = merge_supplement(original, supplement)
        self.assertEqual(merged["soh_raw"], 96.2)
        self.assertEqual(merged["dcir_raw"], 78.5)
        self.assertEqual(merged["cell_temp_delta_c"], 12.8)
        self.assertEqual(merged["_completes_seq_id"], "MSG-T")
        # Explicit null must not erase an already measured value.
        merged2 = merge_supplement(original, {"fields": {"soh_raw": None, "dcir_raw": 10.0}})
        self.assertEqual(merged2["soh_raw"], 96.2)
        self.assertEqual(merged2["dcir_raw"], 10.0)


class TestPresentOnlyFleetBaseline(unittest.TestCase):
    """Missing metric slots never enter that metric's baseline."""

    def test_missing_and_invalid_excluded_from_per_metric_counts(self) -> None:
        policy = _policy()
        raw_messages = [
            _msg(seq_id="B1", vin="VINBASE0000000001", event_ts=1, soh_raw=90.0, dcir_raw=30.0),
            _msg(seq_id="B2", vin="VINBASE0000000002", event_ts=2, soh_raw=80.0),  # dcir missing
            _msg(seq_id="B3", vin="VINBASE0000000003", event_ts=3, soh_raw="NaN", dcir_raw=40.0),
        ]
        messages = [parse_partial_message(m, policy) for m in raw_messages]
        baselines = compute_metric_baselines(messages, policy)

        soh = baselines["soh_pct"]
        self.assertEqual(soh.count, 2)  # 90 and 80 only; "NaN" token is unavailable
        self.assertAlmostEqual(soh.mean, 85.0)
        self.assertEqual(soh.population_size, 3)

        dcir = baselines["dcir_mohm"]
        self.assertEqual(dcir.count, 2)  # 30 and 40 only; B2 missing
        self.assertEqual(dcir.missing_count, 1)
        self.assertAlmostEqual(dcir.mean, 35.0)
        self.assertNotEqual(dcir.mean, 0.0)

    def test_baseline_statistics_are_order_independent(self) -> None:
        policy = _policy()
        raws = [
            _msg(seq_id=f"O{i}", vin=f"VINORDER{i:010d}", event_ts=i,
                 soh_raw=float(90 + i), dcir_raw=float(30 + i * 2))
            for i in range(6)
        ]
        first = compute_metric_baselines([parse_partial_message(m, policy) for m in raws], policy)
        shuffled = list(reversed(raws))
        second = compute_metric_baselines(
            [parse_partial_message(m, policy) for m in shuffled], policy
        )
        self.assertEqual(first["soh_pct"].mean, second["soh_pct"].mean)
        self.assertEqual(first["dcir_mohm"].stddev, second["dcir_mohm"].stddev)


class TestGradingDecisionRules(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = MaintGradingService(Path(self.tmp.name) / "grade.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _grade(self, raw: dict, **policy_overrides: object):
        policy = GradingPolicy.from_mapping(
            {"policy_version": "test", **policy_overrides} if policy_overrides else None
        )
        return self.svc.grade_message(raw, fleet_id="FLT-T", cutoff_ts=200, policy=policy)

    def test_healthy_full_message_is_normal_and_regular(self) -> None:
        decision = self._grade(
            _msg(
                soh_raw=97.0, dcir_raw=24.0, fast_charge_raw=0.30,
                cell_temp_delta_c=3.2, cell_imbalance_mv=8.0, daily_mileage_km=120.0,
                event_ts=100,
            )
        )
        self.assertEqual(decision.grade_level, "normal")
        self.assertEqual(decision.routing, "regular_schedule")
        self.assertTrue(decision.regular_scheduling_allowed)
        self.assertFalse(decision.schedule_blocked)
        self.assertIn("正常", decision.basis.rationale_zh)

    def test_confirmed_critical_reading_grades_critical_despite_gaps(self) -> None:
        decision = self._grade(_msg(soh_raw=63.4, event_ts=100))
        self.assertEqual(decision.grade_level, GRADE_CRITICAL)
        self.assertEqual(decision.routing, "immediate_inspection")
        self.assertFalse(decision.regular_scheduling_allowed)
        rule_ids = [r.rule_id for r in decision.basis.rules_fired]
        self.assertIn("R-CRITICAL-soh_pct", rule_ids)
        # Missing core metrics remain visible in the receipt basis.
        self.assertIn("dcir_mohm", decision.basis.coverage["core_missing"])

    def test_coverage_gap_with_normal_soh_is_pending_and_blocks_regular(self) -> None:
        decision = self._grade(_msg(soh_raw=96.2, daily_mileage_km=182.0, event_ts=100))
        self.assertEqual(decision.grade_level, GRADE_PENDING_REVIEW)
        self.assertEqual(decision.grade_label_zh, "待复核")
        self.assertEqual(decision.routing, "manual_review")
        self.assertEqual(decision.routing_label_zh, "人工复核")
        self.assertFalse(decision.regular_scheduling_allowed)
        self.assertTrue(decision.schedule_blocked)
        reasons = [u["rule_id"] for u in decision.basis.uncertainty_reasons]
        self.assertIn("R-COVERAGE-GAP", reasons)

    def test_critical_gray_zone_is_pending_review(self) -> None:
        decision = self._grade(
            _msg(
                soh_raw=71.5, dcir_raw=77.0, fast_charge_raw=0.78,
                cell_temp_delta_c=10.2, cell_imbalance_mv=45.0, event_ts=100,
            )
        )
        self.assertEqual(decision.grade_level, GRADE_PENDING_REVIEW)
        self.assertEqual(decision.routing, "manual_review")
        gray_metrics = {
            u["metric"] for u in decision.basis.uncertainty_reasons
            if u["rule_id"].startswith("R-CRITICAL-GRAY")
        }
        self.assertIn("soh_pct", gray_metrics)
        self.assertIn("dcir_mohm", gray_metrics)

    def test_warning_band_with_full_coverage_routes_priority(self) -> None:
        decision = self._grade(
            _msg(
                soh_raw=78.0, dcir_raw=30.0, fast_charge_raw=0.4,
                cell_temp_delta_c=4.0, cell_imbalance_mv=12.0, event_ts=100,
            )
        )
        self.assertEqual(decision.grade_level, "warning")
        self.assertEqual(decision.routing, "priority_inspection")
        self.assertFalse(decision.regular_scheduling_allowed)

    def test_watch_band_allows_routine_scheduling(self) -> None:
        decision = self._grade(
            _msg(
                soh_raw=85.0, dcir_raw=30.0, fast_charge_raw=0.4,
                cell_temp_delta_c=4.0, cell_imbalance_mv=12.0, event_ts=100,
            )
        )
        self.assertEqual(decision.grade_level, "watch")
        self.assertEqual(decision.routing, "routine_inspection")
        self.assertTrue(decision.regular_scheduling_allowed)

    def test_message_without_any_measurement_returns_pending_not_crash(self) -> None:
        decision = self._grade(_msg(event_ts=100))
        self.assertEqual(decision.grade_level, GRADE_PENDING_REVIEW)
        self.assertEqual(decision.routing, "manual_review")

    def test_policy_override_changes_grade_and_policy_hash(self) -> None:
        strict = GradingPolicy.from_mapping(
            {
                "policy_version": "strict-test",
                "min_core_metrics_for_clear": 1,
                "metrics": [
                    {
                        "metric": "soh_pct", "label_zh": "SOH",
                        "raw_fields": ["soh_raw"], "unit": "pct",
                        "direction": "lower_worse", "schema_scaling": "soh", "core": True,
                        "physical_range": [20.0, 100.0],
                        "bands": {"watch": 95.0, "warning": 92.0, "critical": 90.0},
                    }
                ],
            }
        )
        decision = self.svc.grade_message(_msg(soh_raw=85.0, event_ts=100), cutoff_ts=200, policy=strict)
        self.assertEqual(decision.grade_level, GRADE_CRITICAL)
        self.assertEqual(decision.policy_hash, strict.policy_hash)


class TestSameCutoffInvalidationAndReceipt(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "grading.db"
        self.svc = MaintGradingService(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _partial(self) -> dict:
        return _msg(seq_id="MSG-A", fleet_id="FLT-I", vin="VININVALIDATE0001",
                    plate="粤A-I0001", pack_sn="PACK-I-001", soh_raw=96.2, event_ts=100)

    def _completed(self) -> dict:
        return _msg(
            seq_id="MSG-A", fleet_id="FLT-I", vin="VININVALIDATE0001", plate="粤A-I0001",
            pack_sn="PACK-I-001",
            soh_raw=96.2, dcir_raw=78.5, cell_temp_delta_c=12.8, cell_imbalance_mv=68.0,
            fast_charge_raw=0.92, event_ts=100,
        )

    def test_supplement_update_invalidates_old_grade_at_same_cutoff(self) -> None:
        first = self.svc.evaluate_payload(
            {"fleet_id": "FLT-I", "cutoff_ts": 200, "messages": [self._partial()]}
        )
        old = first.decisions[0]
        self.assertEqual(old.grade_level, GRADE_PENDING_REVIEW)
        self.assertEqual(old.revision, 1)
        self.assertEqual(old.decision_status, "active")

        second = self.svc.evaluate_payload(
            {"fleet_id": "FLT-I", "cutoff_ts": 200, "messages": [self._completed()]}
        )
        new = second.decisions[0]
        self.assertEqual(new.grade_level, GRADE_CRITICAL)
        self.assertEqual(new.revision, 2)
        self.assertEqual(new.grade_key, old.grade_key)
        self.assertNotEqual(new.grade_id, old.grade_id)

        self.assertEqual(len(second.invalidated), 1)
        event = second.invalidated[0]
        self.assertEqual(event["grade_id"], old.grade_id)
        self.assertEqual(event["superseded_by"], new.grade_id)
        self.assertEqual(event["previous_grade_level"], GRADE_PENDING_REVIEW)

        # Old row is superseded; active lookup returns the new grade.
        old_row = self.svc.store.get_by_id(old.grade_id)
        self.assertEqual(old_row.decision_status, "superseded")
        self.assertEqual(old_row.superseded_by, new.grade_id)
        self.assertIsNotNone(old_row.superseded_at)
        active = self.svc.active_decision("FLT-I", old.vehicle_id, 200)
        self.assertEqual(active.grade_id, new.grade_id)
        history = self.svc.decision_history("FLT-I", old.vehicle_id, 200)
        self.assertEqual([(h.revision, h.grade_level) for h in history],
                         [(1, "pending_review"), (2, "critical")])

        # New receipt carries the full basis: rationale, rules, per-metric evidence, baselines.
        basis = new.basis.to_dict()
        self.assertTrue(basis["rationale_zh"])
        self.assertTrue(any(r["rule_id"].startswith("R-CRITICAL-") for r in basis["rules_fired"]))
        metric_names = {o["metric"] for o in basis["observations"]}
        self.assertEqual(
            metric_names,
            {m.metric for m in GradingPolicy.default().metrics},
        )
        self.assertEqual(len(basis["baselines"]), len(GradingPolicy.default().metrics))
        self.assertEqual(basis["source_message"]["seq_id"], "MSG-A")

    def test_identical_replay_is_idempotent_and_does_not_invalidate(self) -> None:
        payload = {"fleet_id": "FLT-I", "cutoff_ts": 200, "messages": [self._completed()]}
        first = self.svc.evaluate_payload(payload)
        second = self.svc.evaluate_payload(payload)
        self.assertEqual(first.decisions[0].grade_id, second.decisions[0].grade_id)
        self.assertEqual(second.invalidated, ())
        self.assertEqual(self.svc.store.count(), 1)

    def test_supplement_endpoint_merges_fields_and_regrades(self) -> None:
        first = self.svc.evaluate_payload(
            {"fleet_id": "FLT-I", "cutoff_ts": 200, "messages": [self._partial()]}
        )
        old_id = first.decisions[0].grade_id
        result = self.svc.supplement_payload(
            {
                "fleet_id": "FLT-I",
                "cutoff_ts": 200,
                "grade_id": old_id,
                "supplement": {
                    "completes_seq_id": "MSG-A",
                    "fields": {
                        "dcir_raw": 78.5,
                        "cell_temp_delta_c": 12.8,
                        "cell_imbalance_mv": 68.0,
                        "fast_charge_raw": 0.92,
                    },
                },
            }
        )
        new = result.decisions[0]
        self.assertEqual(new.grade_level, GRADE_CRITICAL)
        self.assertEqual(new.revision, 2)
        self.assertEqual(result.invalidated[0]["grade_id"], old_id)
        self.assertIn("cell_temp_delta_c", result.supplement_info["filled_fields"])
        # The merged receipt source message contains both old and new fields.
        self.assertEqual(new.basis.source_message["soh_raw"], 96.2)
        self.assertEqual(new.basis.source_message["cell_temp_delta_c"], 12.8)

    def test_supplement_with_unknown_grade_raises_not_found(self) -> None:
        with self.assertRaises(GradeDecisionNotFoundError):
            self.svc.supplement_payload(
                {"grade_id": "GRADE-DOES-NOT-EXIST", "supplement": {"fields": {"soh_raw": 1}}}
            )

    def test_decisions_survive_new_service_instance_on_same_wal_db(self) -> None:
        self.svc.evaluate_payload(
            {"fleet_id": "FLT-I", "cutoff_ts": 200, "messages": [self._partial()]}
        )
        reopened = MaintGradingService(self.db_path)
        recent = reopened.recent_decisions(limit=10, fleet_id="FLT-I")
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0].grade_level, GRADE_PENDING_REVIEW)

    def test_atomic_receipt_export_contains_new_basis(self) -> None:
        out = Path(self.tmp.name) / "grade_snapshot.json"
        self.svc.evaluate_payload(
            {
                "fleet_id": "FLT-I", "cutoff_ts": 200,
                "messages": [self._partial()],
                "receipt_export_path": str(out),
            }
        )
        self.assertTrue(out.is_file())
        snapshot = json.loads(out.read_text(encoding="utf-8"))
        self.assertIn("grading_run", snapshot)
        self.assertEqual(snapshot["grading_run"]["decisions"][0]["basis"]["grade_level"],
                         GRADE_PENDING_REVIEW)


class TestBundledScenarioAndCli(unittest.TestCase):
    def test_cli_grade_missing_two_stage_story(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipt_out = Path(tmp) / "cli_grade_receipts.json"
            result = run_grade_missing_command(
                db_path=str(Path(tmp) / "cli_grade.db"),
                receipt_out=str(receipt_out),
            )
            self.assertTrue(receipt_out.exists())
        self.assertEqual(result["status"], "ok")
        self.assertTrue(all(result["invariant_checks"].values()), result["invariant_checks"])
        initial = {g["seq_id"]: g for g in result["stage_initial"]["grades"]}
        final = {g["seq_id"]: g for g in result["stage_supplemented"]["grades"]}
        self.assertEqual(initial["MSG-MISS-001"]["grade_level"], "pending_review")
        self.assertEqual(initial["MSG-MISS-002"]["grade_level"], "pending_review")
        self.assertEqual(initial["MSG-MISS-003"]["grade_level"], "critical")
        self.assertEqual(final["MSG-MISS-001"]["grade_level"], "critical")
        self.assertEqual(final["MSG-MISS-001"]["revision"], 2)
        self.assertEqual(len(result["stage_supplemented"]["invalidated"]), 1)


class TestGradingHttpAndPackIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "http_grade.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _server(self):
        httpd, engine = create_server(host="127.0.0.1", port=0, db_path=self.db_path)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        return httpd, engine, f"http://127.0.0.1:{port}", thread

    @staticmethod
    def _req(base: str, method: str, path: str, body: dict | None = None):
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

    def test_http_evaluate_supplement_recent_and_routes(self) -> None:
        httpd, _engine, base, thread = self._server()
        try:
            st, routes = self._req(base, "GET", "/routes")
            self.assertEqual(st, 200)
            paths = {r["path"] for r in routes["routes"]}
            self.assertIn("/api/v1/ev/grading/evaluate", paths)
            self.assertIn("/api/v1/ev/grading/supplement", paths)
            self.assertIn("/api/v1/ev/grading/decisions/recent", paths)

            partial = {
                "fleet_id": "FLT-HTTP", "cutoff_ts": 200,
                "messages": [
                    {"seq_id": "HTTP-1", "fleet_id": "FLT-HTTP", "vin": "VINHTTP000000001",
                     "event_ts": 100, "schema_version": "v2", "soh_raw": 96.0}
                ],
            }
            st, run = self._req(base, "POST", "/api/v1/ev/grading/evaluate", partial)
            self.assertEqual(st, 200, run)
            grade = run["decisions"][0]
            self.assertEqual(grade["grade_level"], "pending_review")
            self.assertEqual(grade["routing"], "manual_review")
            self.assertFalse(grade["regular_scheduling_allowed"])
            old_id = grade["grade_id"]

            st, supp = self._req(
                base,
                "POST",
                "/api/v1/ev/grading/supplement",
                {
                    "fleet_id": "FLT-HTTP", "cutoff_ts": 200, "grade_id": old_id,
                    "supplement": {"fields": {
                        "dcir_raw": 90.0, "cell_temp_delta_c": 14.0,
                        "cell_imbalance_mv": 70.0,
                    }},
                },
            )
            self.assertEqual(st, 200, supp)
            new_grade = supp["decisions"][0]
            self.assertEqual(new_grade["grade_level"], "critical")
            self.assertEqual(supp["invalidated"][0]["grade_id"], old_id)

            st, recent = self._req(
                base, "GET", "/api/v1/ev/grading/decisions/recent?fleet_id=FLT-HTTP&limit=10"
            )
            self.assertEqual(st, 200)
            self.assertEqual(recent["count"], 2)

            st, active = self._req(
                base,
                "GET",
                "/api/v1/ev/grading/decisions/active?fleet_id=FLT-HTTP"
                f"&vehicle_id={new_grade['vehicle_id']}&cutoff_ts=200",
            )
            self.assertEqual(st, 200)
            self.assertEqual(active["decision"]["grade_id"], new_grade["grade_id"])

            st, missing = self._req(
                base, "POST", "/api/v1/ev/grading/supplement",
                {"grade_id": "GRADE-NOPE", "supplement": {"fields": {"soh_raw": 1}}},
            )
            self.assertEqual(st, 404)
            self.assertEqual(missing["error"], "grade_decision_not_found")

            st, bad = self._req(
                base, "POST", "/api/v1/ev/grading/evaluate",
                {"fleet_id": "FLT-HTTP", "cutoff_ts": "not-an-int", "messages": []},
            )
            self.assertEqual(st, 400)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)

    def test_feature_pack_response_includes_maint_grading_section(self) -> None:
        root = find_project_root()
        telemetry = load_json_file(root / "sample_data" / "ev_bms_telemetry.json")
        httpd, engine, _base, thread = self._server()
        try:
            pack = engine.pack_features(
                {
                    "fleet_id": "FLT-SZ-RIDE-01",
                    "cutoff_ts": telemetry["cutoff_ts"],
                    "telemetry_events": telemetry["telemetry_events"],
                    "alias_links": telemetry["alias_links"],
                    "work_orders": telemetry["work_orders"],
                    "fleet_profiles": telemetry["fleet_profiles"],
                }
            )
            self.assertIn("maint_grading", pack)
            grading = pack["maint_grading"]
            self.assertGreaterEqual(grading["decision_count"], 1)
            self.assertIn("summary", grading)
            for decision in grading["decisions"]:
                self.assertIn(decision["grade_level"], {
                    "normal", "watch", "warning", "critical", "pending_review"
                })
                self.assertTrue(decision["basis"]["rationale_zh"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)


class TestPackageAliases(unittest.TestCase):
    def test_shim_and_top_level_export_share_service(self) -> None:
        from ev_maint_feats import MaintGradingService as TopLevelService

        self.assertIs(ShimService, MaintGradingService)
        self.assertIs(TopLevelService, MaintGradingService)
        from ev_maint_feats.missing_field_grading import MaintGradingService as AliasPkgService

        self.assertIs(AliasPkgService, MaintGradingService)


if __name__ == "__main__":
    unittest.main()
