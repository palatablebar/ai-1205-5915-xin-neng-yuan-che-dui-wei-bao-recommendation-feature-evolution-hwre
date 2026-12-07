"""Tolerant per-field parser for partial BMS telemetry messages.

Unlike the M1 normalizer (which quarantines an entire event when any numeric
slot is unusable), the grading path must preserve every measured field that
did arrive: each metric slot is parsed independently and recorded as
``present`` / ``missing`` / ``invalid``. Missing slots never become zero and
never abort the message.
"""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Any, Iterable, Mapping

from ev_maint_feats.core.ev_wal_db import canonical_sha256
from ev_maint_feats.maint_grading.contracts import (
    OBS_INVALID,
    OBS_MISSING,
    OBS_PRESENT,
    GradingPolicy,
    MetricObservation,
    PartialTelemetryMessage,
)

PLATE_CLEAN_RE = re.compile(r"[\s\-_·.]+")
VIN_CLEAN_RE = re.compile(r"[^A-Z0-9]")
MISSING_TEXT_TOKENS = {"", "null", "none", "na", "n/a", "nan", "--", "-", "undefined"}

IDENTITY_KIND_PRIORITY = {"vin": 0, "pack": 1, "plate": 2, "obd": 3}


def canonicalize_identity_token(kind: str, raw_value: Any) -> str:
    """Normalize an identity token with the same rules as M1."""
    if raw_value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(raw_value)).strip().upper()
    if not text:
        return ""
    if kind == "vin":
        cleaned = VIN_CLEAN_RE.sub("", text)
        return f"vin:{cleaned}" if len(cleaned) >= 6 else ""
    if kind == "plate":
        cleaned = PLATE_CLEAN_RE.sub("", text)
        return f"plate:{cleaned}" if cleaned else ""
    if kind in ("pack", "obd"):
        cleaned = re.sub(r"\s+", "", text)
        return f"{kind}:{cleaned}" if cleaned else ""
    return f"{kind}:{text}"


def extract_identity_tokens(raw: Mapping[str, Any]) -> list[str]:
    """Extract all non-empty typed identity tokens from a raw message."""
    candidates = [
        canonicalize_identity_token("vin", raw.get("vin")),
        canonicalize_identity_token("pack", raw.get("pack_sn")),
        canonicalize_identity_token("plate", raw.get("plate")),
        canonicalize_identity_token("obd", raw.get("obd_device_id")),
    ]
    return [tok for tok in candidates if tok]


class GradingAliasIndex:
    """Small deterministic union-find over identity tokens for grading keys."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}
        self._members: dict[str, set[str]] = {}

    def add_node(self, token: str) -> None:
        if token and token not in self._parent:
            self._parent[token] = token
            self._members[token] = {token}

    def union(self, tokens: Iterable[str]) -> None:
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

    def find(self, token: str) -> str:
        root = token
        while self._parent.get(root, root) != root:
            root = self._parent[root]
        curr = token
        while self._parent.get(curr, curr) != root:
            nxt = self._parent[curr]
            self._parent[curr] = root
            curr = nxt
        return root

    @staticmethod
    def _rep_sort_key(token: str) -> tuple[int, str]:
        kind, _, _rest = token.partition(":")
        return (IDENTITY_KIND_PRIORITY.get(kind, 99), token)

    def resolve(self, tokens: Iterable[str]) -> tuple[str, int]:
        """Return (canonical representative, cluster size) for message tokens."""
        valid = [tok for tok in tokens if tok]
        if not valid:
            return "", 0
        for tok in valid:
            self.add_node(tok)
        root = self.find(valid[0])
        cluster = sorted(
            (tok for tok in self._parent if self.find(tok) == root),
            key=self._rep_sort_key,
        )
        representative = cluster[0] if cluster else valid[0]
        return representative, len(cluster)


def build_alias_index(
    alias_links: Iterable[Mapping[str, Any]] | None,
    messages: Iterable[Mapping[str, Any]] | None = None,
) -> GradingAliasIndex:
    """Build an alias index from explicit links plus every message identity."""
    index = GradingAliasIndex()
    for link in alias_links or []:
        if not isinstance(link, Mapping):
            continue
        index.union(
            [
                canonicalize_identity_token("vin", link.get("vin")),
                canonicalize_identity_token("pack", link.get("pack_sn")),
                canonicalize_identity_token("plate", link.get("plate")),
                canonicalize_identity_token("obd", link.get("obd_device_id")),
            ]
        )
    for raw in messages or []:
        if isinstance(raw, Mapping):
            index.union(extract_identity_tokens(raw))
    return index


def _is_missing_text(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in MISSING_TEXT_TOKENS
    return False


def _scale_canonical(metric: str, value: float, schema_version: str) -> float:
    """Convert vendor raw scale into canonical grading units (mirrors M2 rules)."""
    ver = (schema_version or "v2").strip().lower()
    if metric == "soh_pct":
        if ver == "v1":
            return value * 100.0 if value <= 1.5 else value
        return value * 100.0 if value <= 1.2 else value
    if metric == "dcir_mohm":
        if ver == "v1":
            return value * 1000.0 if value < 2.0 else value
        return value * 1000.0 if value < 1.0 else value
    if metric == "fast_charge_ratio":
        return value / 100.0 if value > 1.0 else value
    return value


def parse_metric_slot(
    raw: Mapping[str, Any],
    metric_policy: Any,
    schema_version: str,
) -> MetricObservation:
    """Parse one metric slot independently; never raise on bad/missing values."""
    found_field: str | None = None
    raw_value: Any = None
    for field_name in metric_policy.raw_fields:
        if field_name in raw:
            found_field = field_name
            raw_value = raw.get(field_name)
            break

    if found_field is None or _is_missing_text(raw_value):
        return MetricObservation(
            metric=metric_policy.metric,
            label_zh=metric_policy.label_zh,
            raw_field=found_field,
            status=OBS_MISSING,
            raw_value=raw_value if found_field is not None else None,
            value=None,
            unit=metric_policy.unit,
            reason="absent" if found_field is None else "null_or_blank",
        )

    if isinstance(raw_value, bool):
        return MetricObservation(
            metric=metric_policy.metric,
            label_zh=metric_policy.label_zh,
            raw_field=found_field,
            status=OBS_INVALID,
            raw_value=raw_value,
            value=None,
            unit=metric_policy.unit,
            reason="bool_value",
        )

    try:
        parsed = float(raw_value)
    except (TypeError, ValueError):
        return MetricObservation(
            metric=metric_policy.metric,
            label_zh=metric_policy.label_zh,
            raw_field=found_field,
            status=OBS_INVALID,
            raw_value=raw_value,
            value=None,
            unit=metric_policy.unit,
            reason="non_numeric",
        )

    if not math.isfinite(parsed):
        return MetricObservation(
            metric=metric_policy.metric,
            label_zh=metric_policy.label_zh,
            raw_field=found_field,
            status=OBS_INVALID,
            raw_value=raw_value,
            value=None,
            unit=metric_policy.unit,
            reason="non_finite",
        )

    canonical = _scale_canonical(metric_policy.metric, parsed, schema_version)
    if not (metric_policy.physical_low <= canonical <= metric_policy.physical_high):
        return MetricObservation(
            metric=metric_policy.metric,
            label_zh=metric_policy.label_zh,
            raw_field=found_field,
            status=OBS_INVALID,
            raw_value=raw_value,
            value=None,
            unit=metric_policy.unit,
            reason=(
                f"out_of_range:"
                f"[{metric_policy.physical_low},{metric_policy.physical_high}]"
            ),
        )

    return MetricObservation(
        metric=metric_policy.metric,
        label_zh=metric_policy.label_zh,
        raw_field=found_field,
        status=OBS_PRESENT,
        raw_value=raw_value,
        value=round(canonical, 6),
        unit=metric_policy.unit,
    )


def _coerce_event_ts(raw: Mapping[str, Any]) -> int:
    value = raw.get("event_ts", 0)
    if isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def parse_partial_message(
    raw: Mapping[str, Any],
    policy: GradingPolicy,
    alias_index: GradingAliasIndex | None = None,
    explicit_vehicle_id: str | None = None,
) -> PartialTelemetryMessage:
    """Parse a raw message into per-metric observations while keeping all data."""
    if not isinstance(raw, Mapping):
        raise ValueError("telemetry message must be a JSON object")

    seq_id = str(raw.get("seq_id") or "SEQ-MISSING").strip() or "SEQ-MISSING"
    fleet_id = str(raw.get("fleet_id") or "FLT-UNKNOWN").strip() or "FLT-UNKNOWN"
    event_ts = _coerce_event_ts(raw)
    schema_version = str(raw.get("schema_version") or "v2").strip().lower() or "v2"

    tokens = extract_identity_tokens(raw)
    cluster_size = 1
    if explicit_vehicle_id:
        vehicle_id = str(explicit_vehicle_id).strip()
    elif alias_index is not None and tokens:
        vehicle_id, cluster_size = alias_index.resolve(tokens)
        if not vehicle_id:
            vehicle_id = tokens[0]
    elif tokens:
        vehicle_id = tokens[0]
    else:
        # No identity at all: keep the message observable under a deterministic
        # per-seq key so the grading layer can still return pending review.
        vehicle_id = f"seq:{seq_id}"

    observations = tuple(
        parse_metric_slot(raw, metric_policy, schema_version)
        for metric_policy in policy.metrics
    )

    return PartialTelemetryMessage(
        seq_id=seq_id,
        fleet_id=fleet_id,
        vehicle_id=vehicle_id,
        event_ts=event_ts,
        schema_version=schema_version,
        observations=observations,
        identity_tokens=tuple(tokens),
        raw=dict(raw),
        alias_cluster_size=cluster_size,
    )


def merge_supplement(original: Mapping[str, Any], supplement: Mapping[str, Any]) -> dict[str, Any]:
    """Field-level merge of a completed/supplemented message onto the original.

    The supplement may be a full raw message or an envelope of the form
    ``{"fields": {<metric or raw field>: value}, "seq_id": ...}``. Provided
    non-null values win; explicit nulls never erase already measured data.
    """
    merged = dict(original)
    if not isinstance(supplement, Mapping):
        raise ValueError("supplement must be a JSON object")

    overrides: Mapping[str, Any] = supplement
    nested_fields = supplement.get("fields")
    if isinstance(nested_fields, Mapping):
        overrides = nested_fields
        for identity_key in ("seq_id", "fleet_id", "vin", "plate", "pack_sn", "obd_device_id",
                             "event_ts", "schema_version", "source_vendor"):
            if identity_key in supplement and supplement[identity_key] is not None:
                merged[identity_key] = supplement[identity_key]

    filled: list[str] = []
    for key, value in overrides.items():
        if key in ("fields", "completes_seq_id", "supplement_of", "note", "reason"):
            continue
        if value is None:
            continue
        if key not in merged or merged.get(key) in (None, ""):
            filled.append(str(key))
        merged[key] = value

    # Preserve provenance pointers without treating them as telemetry fields.
    completes = supplement.get("completes_seq_id") or supplement.get("supplement_of")
    if completes:
        merged["_completes_seq_id"] = str(completes)
    return merged


def supplement_filled_fields(original: Mapping[str, Any], supplement: Mapping[str, Any]) -> list[str]:
    """Return the list of metric/raw fields newly supplied by a supplement."""
    merged = merge_supplement(original, supplement)
    nested = supplement.get("fields") if isinstance(supplement, Mapping) else None
    overrides: Mapping[str, Any] = nested if isinstance(nested, Mapping) else supplement
    filled: list[str] = []
    for key, value in overrides.items():
        if key in ("fields", "completes_seq_id", "supplement_of", "note", "reason"):
            continue
        if value is None:
            continue
        if key not in original or original.get(key) in (None, ""):
            filled.append(str(key))
    return filled


def build_evidence_digest(
    message: PartialTelemetryMessage,
    baselines: Mapping[str, Any],
    policy: GradingPolicy,
) -> str:
    """Digest the grading evidence so补齐 changes the fingerprint."""
    evidence = {
        "seq_id": message.seq_id,
        "fleet_id": message.fleet_id,
        "vehicle_id": message.vehicle_id,
        "event_ts": message.event_ts,
        "schema_version": message.schema_version,
        "observations": [
            {
                "metric": o.metric,
                "status": o.status,
                "value": o.value,
                "reason": o.reason,
                "raw_value": o.raw_value if isinstance(o.raw_value, (int, float, str, bool)) or o.raw_value is None else str(o.raw_value),
            }
            for o in message.observations
        ],
        "baselines": {
            metric: {
                "count": base.count,
                "mean": base.mean,
                "stddev": base.stddev,
                "missing_count": base.missing_count,
                "invalid_count": base.invalid_count,
            }
            for metric, base in sorted(baselines.items())
        },
        "policy_hash": policy.policy_hash,
    }
    return canonical_sha256(evidence)
