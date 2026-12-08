"""Equivalence-class band alias resolution, null sentinel cleaning, and idempotent stream ingestion."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable

from .contracts import (
    NULL_SENTINELS,
    DeltaIngestResult,
    NormalizedChamberDelta,
    QuarantinedDelta,
    SlotWindowSpec,
)

STANDARD_BAND_CODES: tuple[str, ...] = (
    "B01_HF_26_80M",
    "B02_VHF_80_200M",
    "B03_UHF_200_400M",
    "B04_L_400_1000M",
    "B05_S_1G_2G",
    "B06_S_2G_3G",
    "B07_C_3G_6G",
    "B08_X_6G_12G",
    "B09_KU_12G_18G",
    "B10_K_18G_26G5",
    "B11_KA_26G5_33G",
    "B12_Q_33G_40G",
)

DEFAULT_BAND_ALIASES: dict[str, str] = {
    "26-80MHZ": "B01_HF_26_80M",
    "CISPR25-HF": "B01_HF_26_80M",
    "80-200MHZ": "B02_VHF_80_200M",
    "ISO11452-VHF": "B02_VHF_80_200M",
    "200-400MHZ": "B03_UHF_200_400M",
    "400-1000MHZ": "B04_L_400_1000M",
    "R10-UHF": "B04_L_400_1000M",
    "1-2GHZ": "B05_S_1G_2G",
    "1000-2000MHZ": "B05_S_1G_2G",
    "2-3GHZ": "B06_S_2G_3G",
    "3-6GHZ": "B07_C_3G_6G",
    "V2X-C": "B07_C_3G_6G",
    "6-12GHZ": "B08_X_6G_12G",
    "12-18GHZ": "B09_KU_12G_18G",
    "ISO11452-KU": "B09_KU_12G_18G",
    "18-26.5GHZ": "B10_K_18G_26G5",
    "26.5-33GHZ": "B11_KA_26G5_33G",
    "33-40GHZ": "B12_Q_33G_40G",
    "MMWAVE-Q": "B12_Q_33G_40G",
}

_WHITESPACE_RE = re.compile(r"\s+")


def _normalize_token(raw: str) -> str:
    cleaned = _WHITESPACE_RE.sub("", raw.strip().upper())
    return cleaned


def clean_sentinel(value: Any) -> Any:
    """Convert null-sentinel strings into None while preserving valid values."""
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.upper() in NULL_SENTINELS or stripped in NULL_SENTINELS:
            return None
        return stripped
    return value


def parse_optional_float(value: Any, field_name: str) -> tuple[float | None, str | None]:
    cleaned = clean_sentinel(value)
    if cleaned is None:
        return None, None
    try:
        num = float(cleaned)
    except (TypeError, ValueError):
        return None, f"INVALID_FLOAT_{field_name.upper()}"
    if num != num:
        return None, f"NAN_VALUE_{field_name.upper()}"
    return num, None


class BandAliasResolver:
    """Disjoint-set equivalence class resolver for order-invariant band canonicalization."""

    def __init__(
        self,
        standard_codes: Iterable[str] = STANDARD_BAND_CODES,
        base_aliases: dict[str, str] | None = None,
    ) -> None:
        self._standard_rank: dict[str, int] = {
            _normalize_token(code): idx for idx, code in enumerate(standard_codes)
        }
        self._parent: dict[str, str] = {}
        for code in self._standard_rank:
            self._parent[code] = code
        merged = dict(DEFAULT_BAND_ALIASES)
        if base_aliases:
            merged.update(base_aliases)
        for alias, target in sorted(merged.items()):
            self.union(alias, target)

    def _ensure(self, token: str) -> str:
        norm = _normalize_token(token)
        if norm not in self._parent:
            self._parent[norm] = norm
        return norm

    def find(self, token: str) -> str:
        norm = self._ensure(token)
        root = norm
        while self._parent[root] != root:
            root = self._parent[root]
        cur = norm
        while cur != root:
            nxt = self._parent[cur]
            self._parent[cur] = root
            cur = nxt
        return root

    def _choose_representative(self, rep_a: str, rep_b: str) -> str:
        rank_a = self._standard_rank.get(rep_a)
        rank_b = self._standard_rank.get(rep_b)
        if rank_a is not None and rank_b is not None:
            return rep_a if rank_a <= rank_b else rep_b
        if rank_a is not None:
            return rep_a
        if rank_b is not None:
            return rep_b
        return rep_a if rep_a <= rep_b else rep_b

    def union(self, alias_a: str, alias_b: str) -> str:
        cleaned_a = clean_sentinel(alias_a)
        cleaned_b = clean_sentinel(alias_b)
        if cleaned_a is None or cleaned_b is None:
            raise ValueError("Alias pair contains null sentinel")
        root_a = self.find(str(cleaned_a))
        root_b = self.find(str(cleaned_b))
        if root_a == root_b:
            return root_a
        chosen = self._choose_representative(root_a, root_b)
        other = root_b if chosen == root_a else root_a
        self._parent[other] = chosen
        return chosen

    def register_pairs(self, pairs: Iterable[tuple[str, str] | list[str]]) -> None:
        for pair in pairs:
            if len(pair) != 2:
                continue
            left, right = clean_sentinel(pair[0]), clean_sentinel(pair[1])
            if left is not None and right is not None:
                self.union(str(left), str(right))

    def resolve(self, band_token: str) -> str | None:
        cleaned = clean_sentinel(band_token)
        if cleaned is None:
            return None
        return self.find(str(cleaned))

    def snapshot_map(self) -> dict[str, str]:
        return {key: self.find(key) for key in sorted(self._parent)}


class EmcDeltaStreamService:
    """Parses EMC schedule delta streams with idempotent deduplication and conflict isolation.

    Dedup state is kept in-process (``_seen_digests``) and optionally backed by a durable
    store exposing ``get_dedup_digest(event_id) -> str | None`` and
    ``put_dedup_event(event_id, digest, chamber_id) -> str`` (the SQLite WAL store satisfies
    this protocol). With a durable store, retrying the same increment after a process restart
    is recognised as a replay (applied once), while the same ``event_id`` carrying different
    payload content is quarantined as ``CONFLICTING_PAYLOAD`` and never applied.
    """

    def __init__(self, resolver: BandAliasResolver | None = None, dedup_store: Any = None) -> None:
        self.resolver = resolver or BandAliasResolver()
        self.dedup_store = dedup_store
        self._seen_digests: dict[str, str] = {}

    def reset_dedup_state(self) -> None:
        self._seen_digests.clear()

    def _lookup_prior_digest(self, event_id_str: str) -> str | None:
        prior = self._seen_digests.get(event_id_str)
        if prior is not None:
            return prior
        if self.dedup_store is not None:
            try:
                persisted = self.dedup_store.get_dedup_digest(event_id_str)
            except Exception:
                persisted = None
            if persisted is not None:
                self._seen_digests[event_id_str] = persisted
                return persisted
        return None

    def _remember_digest(self, event_id_str: str, digest: str, chamber_id_str: str) -> str:
        self._seen_digests[event_id_str] = digest
        if self.dedup_store is not None:
            try:
                return self.dedup_store.put_dedup_event(
                    event_id_str, digest, chamber_id_str
                ) or digest
            except Exception:
                return digest
        return digest

    def _compute_payload_digest(
        self,
        chamber_id: str,
        op: str,
        canonical_bands: tuple[str, ...],
        max_load_kg: float | None,
        quiet_zone_m: float | None,
        shield_db: float | None,
        max_field_vm: float | None,
        vswr: float | None,
        slots: tuple[SlotWindowSpec, ...],
    ) -> str:
        canonical_obj = {
            "chamber_id": chamber_id,
            "op": op,
            "bands": list(canonical_bands),
            "max_load_kg": max_load_kg,
            "quiet_zone_m": quiet_zone_m,
            "shield_db": shield_db,
            "max_field_vm": max_field_vm,
            "vswr": vswr,
            "slots": [s.to_list() for s in slots],
        }
        encoded = json.dumps(canonical_obj, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _parse_slots(self, raw_slots: Any) -> tuple[tuple[SlotWindowSpec, ...], str | None]:
        if raw_slots is None:
            return (), None
        if not isinstance(raw_slots, list):
            return (), "INVALID_SLOTS_FORMAT"
        parsed: list[SlotWindowSpec] = []
        for entry in raw_slots:
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                return (), "INVALID_SLOT_ENTRY"
            try:
                start_min = int(entry[0])
                end_min = int(entry[1])
            except (TypeError, ValueError):
                return (), "INVALID_SLOT_TIMESTAMP"
            if start_min >= end_min:
                return (), "INVALID_WINDOW"
            parsed.append(SlotWindowSpec(start_min=start_min, end_min=end_min))
        unique_sorted = sorted(set(parsed), key=lambda s: (s.start_min, s.end_min))
        return tuple(unique_sorted), None

    def ingest_batch(
        self,
        raw_events: Iterable[dict[str, Any]],
        alias_pairs: Iterable[tuple[str, str] | list[str]] = (),
    ) -> DeltaIngestResult:
        self.resolver.register_pairs(alias_pairs)
        accepted: list[NormalizedChamberDelta] = []
        quarantined: list[QuarantinedDelta] = []
        dedup_count = 0

        for idx, raw in enumerate(raw_events):
            if not isinstance(raw, dict):
                quarantined.append(
                    QuarantinedDelta(
                        event_id=f"ROW-{idx}",
                        chamber_id=None,
                        reason_code="MALFORMED_RECORD",
                        detail="event entry is not a JSON object",
                        raw_record={},
                    )
                )
                continue

            event_id = clean_sentinel(raw.get("event_id"))
            if event_id is None:
                quarantined.append(
                    QuarantinedDelta(
                        event_id=f"ROW-{idx}",
                        chamber_id=clean_sentinel(raw.get("chamber_id")),
                        reason_code="MISSING_EVENT_ID",
                        detail="event_id is empty or null sentinel",
                        raw_record=dict(raw),
                    )
                )
                continue
            event_id_str = str(event_id)

            chamber_id = clean_sentinel(raw.get("chamber_id"))
            if chamber_id is None:
                quarantined.append(
                    QuarantinedDelta(
                        event_id=event_id_str,
                        chamber_id=None,
                        reason_code="MISSING_CHAMBER_ID",
                        detail="chamber_id is empty or null sentinel",
                        raw_record=dict(raw),
                    )
                )
                continue
            chamber_id_str = str(chamber_id).upper()

            op_raw = clean_sentinel(raw.get("op")) or "UPSERT"
            op = str(op_raw).upper()
            if op not in {"UPSERT", "DELETE", "PATCH"}:
                quarantined.append(
                    QuarantinedDelta(
                        event_id=event_id_str,
                        chamber_id=chamber_id_str,
                        reason_code="UNSUPPORTED_OPERATION",
                        detail=f"unsupported op {op}",
                        raw_record=dict(raw),
                    )
                )
                continue

            raw_bands = raw.get("bands") or []
            canonical_band_set: set[str] = set()
            for token in raw_bands:
                resolved = self.resolver.resolve(str(token)) if clean_sentinel(token) is not None else None
                if resolved is not None:
                    canonical_band_set.add(resolved)
            canonical_bands = tuple(sorted(canonical_band_set))

            max_load_kg, err_load = parse_optional_float(raw.get("max_load_kg"), "max_load_kg")
            quiet_zone_m, err_qz = parse_optional_float(raw.get("quiet_zone_m"), "quiet_zone_m")
            shield_db, err_shield = parse_optional_float(raw.get("shield_db"), "shield_db")
            max_field_vm, err_field = parse_optional_float(raw.get("max_field_vm"), "max_field_vm")
            vswr, err_vswr = parse_optional_float(raw.get("vswr"), "vswr")
            propensity, err_prop = parse_optional_float(raw.get("propensity"), "propensity")
            slots, err_slots = self._parse_slots(raw.get("slots"))

            first_err = next(
                (e for e in (err_load, err_qz, err_shield, err_field, err_vswr, err_prop, err_slots) if e),
                None,
            )
            if first_err is not None:
                quarantined.append(
                    QuarantinedDelta(
                        event_id=event_id_str,
                        chamber_id=chamber_id_str,
                        reason_code=first_err,
                        detail=f"validation failure: {first_err}",
                        raw_record=dict(raw),
                    )
                )
                continue

            digest = self._compute_payload_digest(
                chamber_id=chamber_id_str,
                op=op,
                canonical_bands=canonical_bands,
                max_load_kg=max_load_kg,
                quiet_zone_m=quiet_zone_m,
                shield_db=shield_db,
                max_field_vm=max_field_vm,
                vswr=vswr,
                slots=slots,
            )

            prior_digest = self._lookup_prior_digest(event_id_str)
            if prior_digest is not None:
                if prior_digest == digest:
                    dedup_count += 1
                else:
                    quarantined.append(
                        QuarantinedDelta(
                            event_id=event_id_str,
                            chamber_id=chamber_id_str,
                            reason_code="CONFLICTING_PAYLOAD",
                            detail="duplicate event_id with differing payload digest (durable dedup log)",
                            raw_record=dict(raw),
                        )
                    )
                continue

            stored_digest = self._remember_digest(event_id_str, digest, chamber_id_str)
            if stored_digest != digest:
                # Another writer (or a pre-restart record) owns this event id with different
                # content: isolate the new payload instead of applying same-id/different-content.
                self._seen_digests[event_id_str] = stored_digest
                quarantined.append(
                    QuarantinedDelta(
                        event_id=event_id_str,
                        chamber_id=chamber_id_str,
                        reason_code="CONFLICTING_PAYLOAD",
                        detail="event_id already recorded with a different payload digest",
                        raw_record=dict(raw),
                    )
                )
                continue

            raw_amps = raw.get("amp_units") or []
            amp_units = tuple(
                sorted(str(a).upper() for a in raw_amps if clean_sentinel(a) is not None)
            )
            name_val = clean_sentinel(raw.get("name"))
            accepted.append(
                NormalizedChamberDelta(
                    event_id=event_id_str,
                    chamber_id=chamber_id_str,
                    op=op,
                    canonical_bands=canonical_bands,
                    max_load_kg=max_load_kg,
                    quiet_zone_m=quiet_zone_m,
                    shield_db=shield_db,
                    max_field_vm=max_field_vm,
                    vswr=vswr,
                    slots=slots,
                    payload_digest=digest,
                    amp_units=amp_units,
                    propensity=propensity,
                    name=str(name_val) if name_val is not None else None,
                )
            )

        accepted_sorted = tuple(sorted(accepted, key=lambda item: (item.event_id, item.chamber_id)))
        batch_hash_input = json.dumps(
            [item.payload_digest for item in accepted_sorted],
            ensure_ascii=False,
        ).encode("utf-8")
        batch_digest = hashlib.sha256(batch_hash_input).hexdigest()

        return DeltaIngestResult(
            accepted_events=accepted_sorted,
            quarantined_records=tuple(quarantined),
            deduplicated_count=dedup_count,
            alias_map=self.resolver.snapshot_map(),
            batch_digest=batch_digest,
        )
