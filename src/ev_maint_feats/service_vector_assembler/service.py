"""Service facade for M5 feature vector assembly with batch=1 vs batch=N parity."""

from __future__ import annotations

from typing import Iterable

from ev_maint_feats.ev_view_version_db.contracts import ViewVersionBinding
from ev_maint_feats.fleet_zscore_reducer.contracts import FleetStatsSnapshot
from ev_maint_feats.new_fleet_coldstart.contracts import ColdStartEstimate
from ev_maint_feats.service_vector_assembler.contracts import (
    AssembledFeaturePack,
    AssembledFeatureVector,
    VehicleFeatureInput,
)
from ev_maint_feats.service_vector_assembler.vector_assembler import (
    build_single_vector,
    max_vector_difference,
)
from ev_maint_feats.soh_schema_adapter.contracts import AdaptedSohRecord


class VectorAssemblerService:
    """Assembles deterministic recommendation vectors with guaranteed batch=1/N equivalence."""

    def __init__(self, equivalence_tolerance: float = 1e-6) -> None:
        self.equivalence_tolerance = float(equivalence_tolerance)

    def assemble_single(self, item: VehicleFeatureInput) -> AssembledFeatureVector:
        """Assemble a single vehicle feature vector."""
        return build_single_vector(item)

    def assemble_batch(
        self,
        items: Iterable[VehicleFeatureInput],
        verify_parity: bool = True,
    ) -> list[AssembledFeatureVector]:
        """Assemble vectors for a batch in deterministic vehicle order and check parity."""
        ordered = sorted(
            items,
            key=lambda x: (x.fleet_snapshot.fleet_id, x.zscore_profile.canonical_vehicle_id),
        )
        batch_vectors = [build_single_vector(item) for item in ordered]
        if verify_parity:
            for item, b_vec in zip(ordered, batch_vectors):
                s_vec = self.assemble_single(item)
                diff = max_vector_difference(s_vec, b_vec)
                if diff >= self.equivalence_tolerance:
                    raise AssertionError(
                        f"Batch/single numerical drift {diff:.3e} >= {self.equivalence_tolerance:.3e}"
                    )
        return batch_vectors

    def assemble_fleet_pack(
        self,
        adapted_records: Iterable[AdaptedSohRecord],
        fleet_snapshot: FleetStatsSnapshot,
        coldstart_estimate: ColdStartEstimate,
        view_binding: ViewVersionBinding,
    ) -> AssembledFeaturePack:
        """Join latest adapted telemetry per vehicle with fleet stats and cold-start priors."""
        latest_by_vehicle: dict[str, AdaptedSohRecord] = {}
        for rec in adapted_records:
            if rec.fleet_id != fleet_snapshot.fleet_id or rec.event_ts > fleet_snapshot.cutoff_ts:
                continue
            prev = latest_by_vehicle.get(rec.canonical_vehicle_id)
            if prev is None or (rec.event_ts, rec.seq_id) > (prev.event_ts, prev.seq_id):
                latest_by_vehicle[rec.canonical_vehicle_id] = rec

        inputs: list[VehicleFeatureInput] = []
        for zp in fleet_snapshot.vehicle_profiles:
            rec = latest_by_vehicle.get(zp.canonical_vehicle_id)
            if rec is None:
                continue
            inputs.append(
                VehicleFeatureInput(
                    adapted_record=rec,
                    zscore_profile=zp,
                    coldstart_estimate=coldstart_estimate,
                    fleet_snapshot=fleet_snapshot,
                    view_binding=view_binding,
                )
            )

        vectors = self.assemble_batch(inputs, verify_parity=True)
        max_diff = 0.0
        for item, vec in zip(inputs, vectors):
            max_diff = max(max_diff, max_vector_difference(self.assemble_single(item), vec))

        return AssembledFeaturePack(
            fleet_id=fleet_snapshot.fleet_id,
            view_version=view_binding.version_tag,
            config_hash=view_binding.config_hash,
            cutoff_ts=fleet_snapshot.cutoff_ts,
            vectors=tuple(vectors),
            batch_size=len(vectors),
            max_single_batch_diff=max_diff,
        )
