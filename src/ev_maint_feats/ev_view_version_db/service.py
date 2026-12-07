"""Service facade for M6 optimistic-lock view evolution and config_hash broadcasting."""

from __future__ import annotations

from typing import Any, Iterable

from ev_maint_feats.core.ev_wal_db import EvWalDatabase
from ev_maint_feats.ev_view_version_db.contracts import (
    ViewConfigObserver,
    ViewEvolutionEvent,
    ViewVersionBinding,
)
from ev_maint_feats.ev_view_version_db.view_wal_store import ViewWalStore

V2_DEFAULT_EDGES = (0.0, 65.0, 75.0, 82.0, 88.0, 94.0, 100.1)


class ViewVersionService:
    """Manages view version lifecycle in SQLite WAL and propagates config_hash changes."""

    def __init__(
        self,
        db: EvWalDatabase,
        view_name: str = "ev_maint_soh_view",
        auto_bootstrap: bool = True,
    ) -> None:
        self.db = db
        self.view_name = view_name
        self.store = ViewWalStore(db)
        self._observers: list[ViewConfigObserver] = []
        if auto_bootstrap:
            self.store.ensure_default_view(view_name=view_name)

    def register_observer(self, observer: ViewConfigObserver) -> None:
        """Register a downstream service and sync it with the currently active binding."""
        if observer not in self._observers:
            self._observers.append(observer)
        binding = self.get_active_binding()
        observer.on_view_config_changed(binding, reason="observer_registered")

    def _broadcast(self, binding: ViewVersionBinding, reason: str) -> tuple[str, ...]:
        notified: list[str] = []
        for observer in self._observers:
            observer.on_view_config_changed(binding, reason=reason)
            notified.append(getattr(observer, "observer_name", observer.__class__.__name__))
        return tuple(notified)

    def get_active_binding(self) -> ViewVersionBinding:
        """Fetch current active ViewVersionBinding."""
        return self.store.get_active_binding(self.view_name)

    def evolve_view(
        self,
        version_tag: str,
        scale_mode: str,
        expected_revision: int,
        soh_bin_edges: Iterable[float] | None = None,
        dcir_unit: str | None = None,
        fast_charge_unit: str | None = None,
        actor: str = "operator",
        reason: str = "schema_evolution",
    ) -> ViewEvolutionEvent:
        """Evolve active view under BEGIN IMMEDIATE optimistic locking and notify observers."""
        normalized_mode = scale_mode.strip().lower()
        if soh_bin_edges is None:
            edges = V2_DEFAULT_EDGES if "v2" in normalized_mode else (0.0, 0.7, 0.8, 0.9, 1.01)
        else:
            edges = tuple(float(x) for x in soh_bin_edges)
        resolved_dcir = dcir_unit or ("mohm" if "v2" in normalized_mode else "ohm")
        resolved_fc = fast_charge_unit or ("ratio_0_1" if "v2" in normalized_mode else "percent_0_100")

        prev_binding, active_binding = self.store.evolve_with_lock(
            view_name=self.view_name,
            version_tag=version_tag,
            scale_mode=normalized_mode,
            soh_bin_edges=edges,
            dcir_unit=resolved_dcir,
            fast_charge_unit=resolved_fc,
            expected_revision=expected_revision,
            actor=actor,
            reason=reason,
        )
        notified = self._broadcast(active_binding, reason=f"evolve:{version_tag}")
        return ViewEvolutionEvent(
            action="evolve",
            previous_binding=prev_binding,
            active_binding=active_binding,
            notified_subscribers=notified,
            reason=reason,
        )

    def rollback_view(
        self,
        target_version_tag: str,
        expected_revision: int,
        actor: str = "operator",
        reason: str = "rollback",
    ) -> ViewEvolutionEvent:
        """Roll back active view under optimistic lock and invalidate downstream caches."""
        prev_binding, active_binding = self.store.rollback_with_lock(
            view_name=self.view_name,
            target_version_tag=target_version_tag,
            expected_revision=expected_revision,
            actor=actor,
            reason=reason,
        )
        notified = self._broadcast(active_binding, reason=f"rollback:{target_version_tag}")
        return ViewEvolutionEvent(
            action="rollback",
            previous_binding=prev_binding,
            active_binding=active_binding,
            notified_subscribers=notified,
            reason=reason,
        )

    def audit_history(self, limit: int = 20) -> list[dict[str, Any]]:
        """Query view evolution and rollback audit log."""
        return self.store.list_audit_history(self.view_name, limit=limit)
