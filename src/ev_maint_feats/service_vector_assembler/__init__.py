"""M5: Deterministic 12-dim maintenance recommendation feature vector assembler."""

from ev_maint_feats.service_vector_assembler.contracts import (
    AssembledFeaturePack,
    AssembledFeatureVector,
    FEATURE_NAMES,
    VehicleFeatureInput,
)
from ev_maint_feats.service_vector_assembler.service import VectorAssemblerService

__all__ = [
    "AssembledFeaturePack",
    "AssembledFeatureVector",
    "FEATURE_NAMES",
    "VectorAssemblerService",
    "VehicleFeatureInput",
]
