"""Equivalence-class union-find and vendor BMS telemetry parser."""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Any, Iterable

from ev_maint_feats.bms_event_normalizer.contracts import (
    AliasLink,
    NormalizedBmsEvent,
    QuarantinedEvent,
    RawBmsEvent,
)

PLATE_CLEAN_RE = re.compile(r"[\s\-_·.]+")
VIN_CLEAN_RE = re.compile(r"[^A-Z0-9]")

KIND_PRIORITY = {
    "vin": 0,
    "pack": 1,
    "plate": 2,
    "obd": 3,
}


def canonicalize_token(kind: str, raw_value: str) -> str:
    """Normalize a vehicle identifier token into a typed canonical key."""
    text = unicodedata.normalize("NFKC", raw_value or "").strip().upper()
    if not text:
        return ""
    if kind == "vin":
        cleaned = VIN_CLEAN_RE.sub("", text)
        return f"vin:{cleaned}" if len(cleaned) >= 6 else ""
    if kind == "plate":
        cleaned = PLATE_CLEAN_RE.sub("", text)
        return f"plate:{cleaned}" if cleaned else ""
    if kind == "pack":
        cleaned = re.sub(r"\s+", "", text)
        return f"pack:{cleaned}" if cleaned else ""
    if kind == "obd":
        cleaned = re.sub(r"\s+", "", text)
        return f"obd:{cleaned}" if cleaned else ""
    return f"{kind}:{text}"


def extract_event_tokens(event: RawBmsEvent) -> list[str]:
    """Extract all non-empty typed identity tokens from a raw telemetry event."""
    candidates = [
        canonicalize_token("vin", event.vin),
        canonicalize_token("pack", event.pack_sn),
        canonicalize_token("plate", event.plate),
        canonicalize_token("obd", event.obd_device_id),
    ]
    return [tok for tok in candidates if tok]


def extract_link_tokens(link: AliasLink) -> list[str]:
    """Extract all non-empty typed identity tokens from an alias link."""
    candidates = [
        canonicalize_token("vin", link.vin),
        canonicalize_token("pack", link.pack_sn),
        canonicalize_token("plate", link.plate),
        canonicalize_token("obd", link.obd_device_id),
    ]
    return [tok for tok in candidates if tok]


def parse_finite_float(value: Any, field_name: str) -> tuple[float | None, str | None]:
    """Safely parse a numeric field and reject NaN/Inf/non-numeric strings."""
    if value is None or isinstance(value, bool):
        return None, f"missing_or_bool:{field_name}"
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None, f"non_numeric:{field_name}"
    if not math.isfinite(parsed):
        return None, f"non_finite:{field_name}"
    return parsed, None


class DisjointAliasGraph:
    """Order-invariant Disjoint Set Union selecting deterministic canonical representatives."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}
        self._members: dict[str, set[str]] = {}

    def add_node(self, token: str) -> None:
        if token and token not in self._parent:
            self._parent[token] = token
            self._members[token] = {token}

    def find(self, token: str) -> str:
        root = token
        while self._parent[root] != root:
            root = self._parent[root]
        curr = token
        while curr != root:
            nxt = self._parent[curr]
            self._parent[curr] = root
            curr = nxt
        return root

    @staticmethod
    def _rep_sort_key(token: str) -> tuple[int, str]:
        kind, _, _rest = token.partition(":")
        return (KIND_PRIORITY.get(kind, 99), token)

    def union_tokens(self, tokens: Iterable[str]) -> None:
        clean = sorted({tok for tok in tokens if tok})
        if not clean:
            return
        for tok in clean:
            self.add_node(tok)
        anchor = clean[0]
        for tok in clean[1:]:
            r1 = self.find(anchor)
            r2 = self.find(tok)
            if r1 == r2:
                continue
            if len(self._members[r1]) < len(self._members[r2]):
                r1, r2 = r2, r1
            self._parent[r2] = r1
            self._members[r1].update(self._members.pop(r2))

    def build_representative_map(self) -> tuple[dict[str, str], dict[str, int]]:
        """Return token -> canonical representative and representative -> cluster size."""
        clusters: dict[str, list[str]] = {}
        for tok in sorted(self._parent):
            root = self.find(tok)
            clusters.setdefault(root, []).append(tok)
        rep_map: dict[str, str] = {}
        size_map: dict[str, int] = {}
        for members in clusters.values():
            ordered = sorted(members, key=self._rep_sort_key)
            representative = ordered[0]
            size_map[representative] = len(ordered)
            for tok in ordered:
                rep_map[tok] = representative
        return rep_map, size_map


def validate_and_parse_event(
    raw: RawBmsEvent,
    rep_map: dict[str, str],
    size_map: dict[str, int],
) -> tuple[NormalizedBmsEvent | None, QuarantinedEvent | None]:
    """Validate numeric invariants and map a raw event to its canonical entity."""
    tokens = extract_event_tokens(raw)
    if not tokens:
        return None, QuarantinedEvent(seq_id=raw.seq_id, fleet_id=raw.fleet_id, reason="missing_all_identifiers")
    if raw.event_ts <= 0:
        return None, QuarantinedEvent(seq_id=raw.seq_id, fleet_id=raw.fleet_id, reason="invalid_event_ts")

    numeric_specs = (
        ("soh_raw", raw.soh_raw),
        ("dcir_raw", raw.dcir_raw),
        ("fast_charge_raw", raw.fast_charge_raw),
        ("cell_temp_delta_c", raw.cell_temp_delta_c),
        ("cell_imbalance_mv", raw.cell_imbalance_mv),
        ("odometer_km", raw.odometer_km),
        ("daily_mileage_km", raw.daily_mileage_km),
        ("ambient_temp_c", raw.ambient_temp_c),
    )
    parsed_vals: dict[str, float] = {}
    for field_name, val in numeric_specs:
        parsed, err = parse_finite_float(val, field_name)
        if err is not None or parsed is None:
            return None, QuarantinedEvent(seq_id=raw.seq_id, fleet_id=raw.fleet_id, reason=err or "invalid_float")
        parsed_vals[field_name] = parsed

    if parsed_vals["odometer_km"] < 0.0 or parsed_vals["daily_mileage_km"] < 0.0:
        return None, QuarantinedEvent(seq_id=raw.seq_id, fleet_id=raw.fleet_id, reason="negative_mileage")
    if parsed_vals["dcir_raw"] <= 0.0:
        return None, QuarantinedEvent(seq_id=raw.seq_id, fleet_id=raw.fleet_id, reason="non_positive_dcir")

    canonical_id = rep_map[tokens[0]]
    cluster_size = size_map.get(canonical_id, 1)
    vendor = unicodedata.normalize("NFKC", raw.source_vendor).strip().upper() or "UNKNOWN"
    schema_ver = raw.schema_version.strip().lower() or "v2"
    return (
        NormalizedBmsEvent(
            seq_id=raw.seq_id,
            canonical_vehicle_id=canonical_id,
            fleet_id=raw.fleet_id.strip() or "FLT-UNKNOWN",
            source_vendor=vendor,
            event_ts=raw.event_ts,
            schema_version=schema_ver,
            soh_raw=parsed_vals["soh_raw"],
            dcir_raw=parsed_vals["dcir_raw"],
            fast_charge_raw=parsed_vals["fast_charge_raw"],
            cell_temp_delta_c=parsed_vals["cell_temp_delta_c"],
            cell_imbalance_mv=parsed_vals["cell_imbalance_mv"],
            odometer_km=parsed_vals["odometer_km"],
            daily_mileage_km=parsed_vals["daily_mileage_km"],
            ambient_temp_c=parsed_vals["ambient_temp_c"],
            alias_cluster_size=cluster_size,
            matched_identifiers=tuple(sorted(tokens)),
        ),
        None,
    )
