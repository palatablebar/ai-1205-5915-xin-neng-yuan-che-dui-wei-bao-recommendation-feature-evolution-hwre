"""Unit tests for M6 ev_view_version_db."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ev_maint_feats.core import EvWalDatabase
from ev_maint_feats.ev_view_version_db import (
    OptimisticLockConflictError,
    ViewNotFoundError,
    ViewVersionBinding,
    ViewVersionService,
)


class _DummyObserver:
    def __init__(self, name: str) -> None:
        self.observer_name = name
        self.events: list[tuple[str, str, str]] = []

    def on_view_config_changed(self, binding: ViewVersionBinding, reason: str) -> None:
        self.events.append((binding.version_tag, binding.config_hash, reason))


class TestEvViewVersionDb(unittest.TestCase):
    """Independent tests for SQLite WAL optimistic-lock view versioning."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "view_test.db"
        self.db = EvWalDatabase(self.db_path)
        self.svc = ViewVersionService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wal_journal_mode_enabled_and_seeded(self) -> None:
        """Database operates in SQLite WAL mode with initial v1 revision=1 seeded."""
        self.assertEqual(self.db.journal_mode().lower(), "wal")
        active = self.svc.get_active_binding()
        self.assertEqual(active.version_tag, "v1")
        self.assertEqual(active.revision, 1)

    def test_optimistic_lock_rejects_stale_revision(self) -> None:
        """Concurrent writer using stale revision raises OptimisticLockConflictError."""
        rev1 = self.svc.get_active_binding().revision
        self.assertEqual(rev1, 1)
        evt = self.svc.evolve_view("v2", "percentage_v2", expected_revision=1)
        self.assertEqual(evt.active_binding.revision, 2)

        with self.assertRaises(OptimisticLockConflictError) as ctx:
            self.svc.evolve_view("v3", "percentage_v2", expected_revision=1)
        self.assertEqual(ctx.exception.expected_revision, 1)
        self.assertEqual(ctx.exception.actual_revision, 2)

    def test_evolve_and_rollback_broadcast_config_hash(self) -> None:
        """Evolve and rollback notify all observers with updated config_hash."""
        obs_adapter = _DummyObserver("soh_schema_adapter")
        obs_coldstart = _DummyObserver("new_fleet_coldstart")
        obs_receipt = _DummyObserver("ev_feature_receipt")
        for obs in (obs_adapter, obs_coldstart, obs_receipt):
            self.svc.register_observer(obs)

        evt_evolve = self.svc.evolve_view("v2", "percentage_v2", expected_revision=1)
        self.assertEqual(len(evt_evolve.notified_subscribers), 3)
        h_v2 = evt_evolve.active_binding.config_hash
        self.assertEqual(obs_adapter.events[-1][1], h_v2)
        self.assertEqual(obs_coldstart.events[-1][1], h_v2)
        self.assertEqual(obs_receipt.events[-1][1], h_v2)

        evt_rb = self.svc.rollback_view("v1", expected_revision=2)
        h_v1 = evt_rb.active_binding.config_hash
        self.assertNotEqual(h_v1, h_v2)
        self.assertEqual(evt_rb.active_binding.revision, 3)
        self.assertEqual(obs_coldstart.events[-1][0], "v1")
        self.assertEqual(obs_coldstart.events[-1][1], h_v1)

    def test_rollback_conflict_and_missing_target(self) -> None:
        """Rollback guards both missing version tags and stale expected revisions."""
        with self.assertRaises(ViewNotFoundError):
            self.svc.rollback_view("v99", expected_revision=1)

        self.svc.evolve_view("v2", "percentage_v2", expected_revision=1)
        with self.assertRaises(OptimisticLockConflictError):
            self.svc.rollback_view("v1", expected_revision=1)

    def test_audit_history_records_bootstrap_evolve_rollback(self) -> None:
        """Audit trail preserves bootstrap, evolve, and rollback transitions in order."""
        self.svc.evolve_view("v2", "percentage_v2", expected_revision=1, reason="upgrade_v2")
        self.svc.rollback_view("v1", expected_revision=2, reason="revert_v1")
        history = self.svc.audit_history(limit=10)
        actions = [row["action"] for row in history]
        self.assertEqual(actions, ["rollback", "evolve", "bootstrap"])

    def test_persistence_across_service_restart(self) -> None:
        """Reopening EvWalDatabase & ViewVersionService preserves evolved revision and hash."""
        evt = self.svc.evolve_view("v2", "percentage_v2", expected_revision=1)
        reopened = ViewVersionService(EvWalDatabase(self.db_path))
        active = reopened.get_active_binding()
        self.assertEqual(active.version_tag, "v2")
        self.assertEqual(active.revision, 2)
        self.assertEqual(active.config_hash, evt.active_binding.config_hash)


if __name__ == "__main__":
    unittest.main()
