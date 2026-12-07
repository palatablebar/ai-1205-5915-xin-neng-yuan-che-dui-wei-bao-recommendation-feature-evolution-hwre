"""Service facade for M2 SOH schema adaptation and config_hash synchronization."""

from __future__ import annotations

from typing import Iterable

from ev_maint_feats.bms_event_normalizer.contracts import NormalizedBmsEvent
from ev_maint_feats.ev_view_version_db.contracts import (
    ViewVersionBinding,
    compute_view_config_hash,
)
from ev_maint_feats.soh_schema_adapter.contracts import (
    AdaptedSohBatch,
    AdaptedSohRecord,
    ConfigHashMismatchError,
)
from ev_maint_feats.soh_schema_adapter.soh_adapter import adapt_single_event


def _default_v1_binding() -> ViewVersionBinding:
    edges = (0.0, 0.7, 0.8, 0.9, 1.01)
    return ViewVersionBinding(
        view_name="ev_maint_soh_view",
        version_tag="v1",
        revision=1,
        config_hash=compute_view_config_hash(
            "ev_maint_soh_view",
            "v1",
            "fraction_v1",
            edges,
            "ohm",
            "percent_0_100",
        ),
        scale_mode="fraction_v1",
        soh_bin_edges=edges,
        dcir_unit="ohm",
        fast_charge_unit="percent_0_100",
        updated_at="1970-01-01T00:00:00Z",
    )


class SohSchemaAdapterService:
    """Adapts normalized BMS telemetry to active view version and enforces config_hash match."""

    observer_name = "soh_schema_adapter"

    def __init__(self, initial_binding: ViewVersionBinding | None = None) -> None:
        self._binding = initial_binding or _default_v1_binding()
        self._sync_history: list[tuple[str, str, str]] = []

    @property
    def active_binding(self) -> ViewVersionBinding:
        return self._binding

    @property
    def active_config_hash(self) -> str:
        return self._binding.config_hash

    @property
    def sync_history(self) -> tuple[tuple[str, str, str], ...]:
        return tuple(self._sync_history)

    def on_view_config_changed(self, binding: ViewVersionBinding, reason: str = "broadcast") -> None:
        """Observer hook invoked by ViewVersionService when active view changes."""
        self._binding = binding
        self._sync_history.append((binding.version_tag, binding.config_hash, reason))

    def adapt_events(
        self,
        events: Iterable[NormalizedBmsEvent],
        expected_config_hash: str | None = None,
    ) -> AdaptedSohBatch:
        """Adapt events to active view schema after validating expected_config_hash if given."""
        if expected_config_hash is not None and expected_config_hash != self._binding.config_hash:
            raise ConfigHashMismatchError(expected_config_hash, self._binding.config_hash)

        adapted: list[AdaptedSohRecord] = []
        rescaled_count = 0
        passthrough_count = 0
        warnings: list[str] = []

        for evt in events:
            rec = adapt_single_event(evt, self._binding)
            adapted.append(rec)
            if rec.rescaled_from_legacy:
                rescaled_count += 1
            else:
                passthrough_count += 1

        if not adapted:
            warnings.append("empty_adapted_batch")

        return AdaptedSohBatch(
            view_version=self._binding.version_tag,
            config_hash=self._binding.config_hash,
            scale_mode=self._binding.scale_mode,
            records=tuple(adapted),
            rescaled_count=rescaled_count,
            passthrough_count=passthrough_count,
            warnings=tuple(warnings),
        )
