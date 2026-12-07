"""Service facade for M1 multi-vendor BMS normalization and alias equivalence merging."""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from ev_maint_feats.bms_event_normalizer.bms_parser import (
    DisjointAliasGraph,
    canonicalize_token,
    extract_event_tokens,
    extract_link_tokens,
    validate_and_parse_event,
)
from ev_maint_feats.bms_event_normalizer.contracts import (
    AliasLink,
    NormalizedBmsBatch,
    NormalizedBmsEvent,
    QuarantinedEvent,
    RawBmsEvent,
)


class BmsNormalizerService:
    """Normalizes multi-vendor BMS telemetry and merges VIN/plate/pack aliases."""

    def __init__(self, allowed_vendors: Iterable[str] | None = None) -> None:
        self.allowed_vendors = {v.strip().upper() for v in (allowed_vendors or ()) if v.strip()}

    @staticmethod
    def _coerce_links(alias_links: Iterable[AliasLink | Mapping[str, Any]] | None) -> list[AliasLink]:
        result: list[AliasLink] = []
        for item in alias_links or ():
            if isinstance(item, AliasLink):
                result.append(item)
            else:
                result.append(AliasLink.from_mapping(item))
        return result

    @staticmethod
    def _coerce_events(events: Iterable[RawBmsEvent | Mapping[str, Any]] | None) -> list[RawBmsEvent]:
        result: list[RawBmsEvent] = []
        for item in events or ():
            if isinstance(item, RawBmsEvent):
                result.append(item)
            else:
                result.append(RawBmsEvent.from_mapping(item))
        return result

    def resolve_identifier(
        self,
        raw_identifier: str,
        kind: str = "vin",
        alias_links: Iterable[AliasLink | Mapping[str, Any]] | None = None,
    ) -> str:
        """Resolve a single identifier to its canonical equivalence-class representative."""
        token = canonicalize_token(kind, raw_identifier)
        if not token:
            return ""
        graph = DisjointAliasGraph()
        graph.add_node(token)
        for link in self._coerce_links(alias_links):
            graph.union_tokens(extract_link_tokens(link))
        rep_map, _ = graph.build_representative_map()
        return rep_map.get(token, token)

    def normalize_batch(
        self,
        raw_events: Iterable[RawBmsEvent | Mapping[str, Any]] | None,
        alias_links: Iterable[AliasLink | Mapping[str, Any]] | None = None,
    ) -> NormalizedBmsBatch:
        """Merge alias clusters and normalize telemetry deterministically regardless of input order."""
        events = self._coerce_events(raw_events)
        links = self._coerce_links(alias_links)

        if not events:
            return NormalizedBmsBatch(
                status="empty",
                valid_events=(),
                quarantined_events=(),
                canonical_alias_map={},
                cluster_count=0,
                diagnostic_reasons=("empty_telemetry_batch",),
            )

        graph = DisjointAliasGraph()
        for link in links:
            graph.union_tokens(extract_link_tokens(link))
        for evt in events:
            graph.union_tokens(extract_event_tokens(evt))

        rep_map, size_map = graph.build_representative_map()
        valid: list[NormalizedBmsEvent] = []
        quarantined: list[QuarantinedEvent] = []

        for evt in events:
            norm_evt, q_evt = validate_and_parse_event(evt, rep_map, size_map)
            if q_evt is not None:
                quarantined.append(q_evt)
                continue
            assert norm_evt is not None
            if self.allowed_vendors and norm_evt.source_vendor not in self.allowed_vendors:
                quarantined.append(
                    QuarantinedEvent(
                        seq_id=norm_evt.seq_id,
                        fleet_id=norm_evt.fleet_id,
                        reason=f"unsupported_vendor:{norm_evt.source_vendor}",
                    )
                )
                continue
            valid.append(norm_evt)

        valid.sort(
            key=lambda item: (
                item.fleet_id,
                item.canonical_vehicle_id,
                item.event_ts,
                item.source_vendor,
                item.seq_id,
            )
        )
        quarantined.sort(key=lambda item: (item.fleet_id, item.seq_id, item.reason))

        reasons: list[str] = []
        if not valid:
            status = "degraded"
            reasons.append("all_events_quarantined")
        elif quarantined:
            status = "partial"
            reasons.append(f"quarantined_count:{len(quarantined)}")
        else:
            status = "ok"

        return NormalizedBmsBatch(
            status=status,
            valid_events=tuple(valid),
            quarantined_events=tuple(quarantined),
            canonical_alias_map=rep_map,
            cluster_count=len(size_map),
            diagnostic_reasons=tuple(reasons),
        )
