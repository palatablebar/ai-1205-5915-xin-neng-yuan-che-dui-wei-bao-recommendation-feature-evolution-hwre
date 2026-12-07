"""Public contracts and exceptions for M6 EV maintenance view version store."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


class OptimisticLockConflictError(RuntimeError):
    """Raised when BEGIN IMMEDIATE optimistic revision check detects a stale writer."""

    def __init__(self, view_name: str, expected_revision: int, actual_revision: int) -> None:
        self.view_name = view_name
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        super().__init__(
            f"Optimistic lock conflict on view '{view_name}': "
            f"expected revision {expected_revision}, actual {actual_revision}"
        )


class ViewNotFoundError(KeyError):
    """Raised when a requested view or target version tag does not exist."""


def compute_view_config_hash(
    view_name: str,
    version_tag: str,
    scale_mode: str,
    soh_bin_edges: tuple[float, ...],
    dcir_unit: str,
    fast_charge_unit: str,
) -> str:
    """Compute canonical SHA-256 config_hash for a maintenance feature view definition."""
    payload = {
        "view_name": view_name,
        "version_tag": version_tag,
        "scale_mode": scale_mode,
        "soh_bin_edges": [round(float(edge), 6) for edge in soh_bin_edges],
        "dcir_unit": dcir_unit,
        "fast_charge_unit": fast_charge_unit,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class ViewVersionBinding:
    """Active view schema metadata propagated to downstream adapters and ledgers."""

    view_name: str
    version_tag: str
    revision: int
    config_hash: str
    scale_mode: str
    soh_bin_edges: tuple[float, ...]
    dcir_unit: str
    fast_charge_unit: str
    updated_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "view_name": self.view_name,
            "version_tag": self.version_tag,
            "revision": self.revision,
            "config_hash": self.config_hash,
            "scale_mode": self.scale_mode,
            "soh_bin_edges": list(self.soh_bin_edges),
            "dcir_unit": self.dcir_unit,
            "fast_charge_unit": self.fast_charge_unit,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class ViewEvolutionEvent:
    """Broadcast payload emitted after view evolution or rollback commits."""

    action: str
    previous_binding: ViewVersionBinding | None
    active_binding: ViewVersionBinding
    notified_subscribers: tuple[str, ...]
    reason: str


@runtime_checkable
class ViewConfigObserver(Protocol):
    """Subscriber interface notified whenever active view config_hash changes."""

    observer_name: str

    def on_view_config_changed(self, binding: ViewVersionBinding, reason: str) -> None:
        """Apply updated ViewVersionBinding and invalidate stale derived caches."""
