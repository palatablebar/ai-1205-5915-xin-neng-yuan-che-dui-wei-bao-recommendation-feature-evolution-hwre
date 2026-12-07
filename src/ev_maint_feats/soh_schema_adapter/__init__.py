"""M2: SOH, DCIR, and fast-charge cross-generation schema adapter bound to view config_hash."""

from ev_maint_feats.soh_schema_adapter.contracts import (
    AdaptedSohBatch,
    AdaptedSohRecord,
    ConfigHashMismatchError,
    UnsupportedSchemaVersionError,
)
from ev_maint_feats.soh_schema_adapter.service import SohSchemaAdapterService

__all__ = [
    "AdaptedSohBatch",
    "AdaptedSohRecord",
    "ConfigHashMismatchError",
    "SohSchemaAdapterService",
    "UnsupportedSchemaVersionError",
]
