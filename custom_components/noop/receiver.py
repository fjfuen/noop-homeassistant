"""NOOP self-hosted push protocol 1.0 receiver (docs/PUSH_PROTOCOL.md in the NOOP repository).

Pure Python with no Home Assistant imports, so it can be tested directly. It accepts the three mutable
``replace_window`` streams NOOP's iOS client sends (``dailyMetric``, ``sleepSession``, ``workout``) and
keeps the receiver-side guarantees the protocol requires:

* every batch is remembered under ``(sourceId, deviceId, batchId)``; a retry with byte-identical decoded
  entity bytes returns the same acknowledgement, a reused id with different bytes is a ``409`` conflict;
* replace-window parts are staged until the whole replacement is present, then applied atomically:
  upsert every record, delete rows inside the window that the replacement no longer contains;
* a newer replacement generation for a scope supersedes an incomplete older one, whose late parts are
  rejected with ``409``.

State is a JSON-serialisable dict so the integration can persist it with Home Assistant's ``Store``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from typing import Any

PROTOCOL_VERSION = "1.0"
MAX_RECORDS = 5_000
MAX_DECODED_BYTES = 4_194_304
MAX_REMEMBERED_BATCHES = 5_000
MAX_SUPERSEDED_PER_SCOPE = 64

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Column types: "int", "num" (finite number), "str", "bool", "day".
_INT, _NUM, _STR, _BOOL, _DAY = "int", "num", "str", "bool", "day"


@dataclass(frozen=True)
class StreamSpec:
    """One replace-window stream of the v1 registry."""

    name: str
    selector: str  # "day" or "startTs"
    keys: tuple[tuple[str, str], ...]
    data: tuple[tuple[str, str], ...]
    required: frozenset[str]


STREAMS: dict[str, StreamSpec] = {
    "dailyMetric": StreamSpec(
        "dailyMetric",
        "day",
        (("day", _DAY),),
        tuple(
            (n, t)
            for n, t in (
                ("totalSleepMin", _NUM), ("efficiency", _NUM), ("deepMin", _NUM), ("remMin", _NUM),
                ("lightMin", _NUM), ("disturbances", _INT), ("restingHr", _INT), ("avgHrv", _NUM),
                ("recovery", _NUM), ("strain", _NUM), ("exerciseCount", _INT), ("spo2Pct", _NUM),
                ("skinTempDevC", _NUM), ("respRateBpm", _NUM), ("steps", _INT), ("activeKcalEst", _NUM),
                ("spo2Red", _INT), ("spo2Ir", _INT),
            )
        ),
        frozenset(),
    ),
    "sleepSession": StreamSpec(
        "sleepSession",
        "startTs",
        (("startTs", _INT),),
        (
            ("endTs", _INT), ("efficiency", _NUM), ("restingHr", _INT), ("avgHrv", _NUM),
            ("stagesJSON", _STR), ("userEdited", _BOOL), ("startTsAdjusted", _INT), ("motionJSON", _STR),
            ("sleepStateJSON", _STR), ("stagingSparse", _INT),
        ),
        frozenset({"endTs", "userEdited"}),
    ),
    "workout": StreamSpec(
        "workout",
        "startTs",
        (("startTs", _INT), ("sport", _STR)),
        (
            ("endTs", _INT), ("source", _STR), ("durationS", _NUM), ("energyKcal", _NUM), ("avgHr", _INT),
            ("maxHr", _INT), ("strain", _NUM), ("distanceM", _NUM), ("zonesJSON", _STR), ("notes", _STR),
            ("routePolyline", _STR), ("steps", _INT),
        ),
        frozenset({"endTs", "source"}),
    ),
}

# The full v1 registry, so an append-stream batch gets "unsupported" rather than "unknown".
V1_REGISTRY = frozenset(
    {"hrSample", "rrInterval", "event", "battery", "spo2Sample", "skinTempSample", "respSample",
     "gravitySample", "dailyMetric", "sleepSession", "workout", "journal"}
)


class ProtocolError(Exception):
    """A rejected request. ``status`` is the HTTP status, ``code`` the machine-readable error code."""

    def __init__(self, status: int, code: str, detail: str = "") -> None:
        super().__init__(f"{status} {code}: {detail}" if detail else f"{status} {code}")
        self.status = status
        self.code = code
        self.detail = detail

    def body(self) -> dict[str, Any]:
        return {"type": "error", "protocolVersion": PROTOCOL_VERSION, "code": self.code}


def scope_key(source_id: str, device_id: str, stream: str) -> str:
    return json.dumps([source_id, device_id, stream], separators=(",", ":"))


def parse_scope_key(key: str) -> tuple[str, str, str]:
    source_id, device_id, stream = json.loads(key)
    return source_id, device_id, stream


def _canonical_key(spec: StreamSpec, key: dict[str, Any]) -> str:
    return json.dumps([key[name] for name, _ in spec.keys], separators=(",", ":"), ensure_ascii=False)


def new_state() -> dict[str, Any]:
    return {
        "version": 1,
        "receiverStateId": str(uuid.uuid4()),
        # scope key -> {canonical natural key -> {"key": {...}, "data": {...}}}
        "rows": {},
        # "sourceId|deviceId|batchId" -> {"sha256": ..., "ack": {...}}
        "batches": {},
        "batchOrder": [],
        # scope key -> {"replacementId", "window", "parts": {"<n>": {"batchId", "records"}}}
        "staging": {},
        # scope key -> [replacementId, ...] (completed or superseded generations, most recent last)
        "closed": {},
    }


def _type_ok(kind: str, value: Any) -> bool:
    if kind == _BOOL:
        return isinstance(value, bool)
    if isinstance(value, bool):
        return False
    if kind == _INT:
        return isinstance(value, int) or (isinstance(value, float) and value.is_integer())
    if kind == _NUM:
        return isinstance(value, (int, float)) and value == value and value not in (float("inf"), float("-inf"))
    if kind == _STR:
        return isinstance(value, str)
    if kind == _DAY:
        return isinstance(value, str) and bool(_DAY_RE.match(value))
    return False


class Receiver:
    """Protocol state machine. Callers persist ``state`` after every successful ``handle_batch``."""

    def __init__(self, state: dict[str, Any] | None = None) -> None:
        self.state = state if state is not None else new_state()
        for k, v in new_state().items():
            self.state.setdefault(k, v)

    # ---- capabilities -------------------------------------------------------------------------

    def capabilities(self, accept_version_header: str | None) -> dict[str, Any]:
        offered = [v.strip() for v in (accept_version_header or "").split(",") if v.strip()]
        if PROTOCOL_VERSION not in offered:
            raise ProtocolError(406, "unsupported_version")
        return {
            "type": "capabilities",
            "protocolVersion": PROTOCOL_VERSION,
            "receiverStateId": self.state["receiverStateId"],
            "streams": sorted(STREAMS),
        }

    # ---- batches ------------------------------------------------------------------------------

    def handle_batch(self, body: bytes) -> tuple[dict[str, Any], set[str]]:
        """Validate and apply one decoded NDJSON entity.

        Returns the acknowledgement and the scope keys whose rows changed. On error raises
        ``ProtocolError`` and leaves ``state`` untouched.
        """
        if len(body) > MAX_DECODED_BYTES:
            raise ProtocolError(413, "body_too_large")
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError as err:
            raise ProtocolError(400, "malformed_ndjson", "not UTF-8") from err
        if text.startswith("﻿") or not text.endswith("\n"):
            raise ProtocolError(400, "malformed_ndjson", "BOM or missing final LF")
        lines = text[:-1].split("\n")
        try:
            objs = [json.loads(line) for line in lines]
        except ValueError as err:
            raise ProtocolError(400, "malformed_ndjson", "a line is not JSON") from err
        if not all(isinstance(o, dict) for o in objs):
            raise ProtocolError(400, "malformed_ndjson", "a line is not a JSON object")
        header, records = objs[0], objs[1:]
        spec, window = self._validate_header(header, len(records))
        source_id, device_id, batch_id = header["sourceId"], header["deviceId"], header["batchId"]
        digest = hashlib.sha256(body).hexdigest()

        batch_key = f"{source_id}|{device_id}|{batch_id}"
        seen = self.state["batches"].get(batch_key)
        if seen is not None:
            if seen["sha256"] == digest:
                return copy.deepcopy(seen["ack"]), set()
            raise ProtocolError(409, "batch_id_conflict")

        parsed = self._validate_records(spec, window, records)
        ack = {
            "protocolVersion": PROTOCOL_VERSION,
            "batchId": batch_id,
            "stream": spec.name,
            "deviceId": device_id,
            "endCursor": None,
            "acceptedRows": len(records),
            "status": "accepted",
        }

        work = copy.deepcopy(self.state)
        changed = self._stage_and_maybe_apply(work, spec, source_id, device_id, batch_id, window, parsed)
        work["batches"][batch_key] = {"sha256": digest, "ack": ack}
        work["batchOrder"].append(batch_key)
        while len(work["batchOrder"]) > MAX_REMEMBERED_BATCHES:
            work["batches"].pop(work["batchOrder"].pop(0), None)
        self.state.clear()
        self.state.update(work)
        return copy.deepcopy(ack), changed

    def _validate_header(self, h: dict[str, Any], line_count: int) -> tuple[StreamSpec, dict[str, Any]]:
        if h.get("type") != "batch":
            raise ProtocolError(400, "malformed_header", "first line is not a batch header")
        if h.get("protocolVersion") != PROTOCOL_VERSION:
            raise ProtocolError(422, "unsupported_version")
        for member in ("batchId", "sourceId"):
            if not isinstance(h.get(member), str) or not _UUID_RE.match(h[member]):
                raise ProtocolError(400, "malformed_header", f"{member} is not a lowercase UUID")
        if not isinstance(h.get("deviceId"), str) or not h["deviceId"]:
            raise ProtocolError(400, "malformed_header", "deviceId")
        stream = h.get("stream")
        if stream not in V1_REGISTRY:
            raise ProtocolError(422, "unknown_stream")
        if stream not in STREAMS:
            raise ProtocolError(422, "unsupported_stream")
        spec = STREAMS[stream]
        if h.get("delivery") != "replace_window":
            raise ProtocolError(422, "registry_mismatch", "delivery")
        count = h.get("recordCount")
        if not isinstance(count, int) or isinstance(count, bool) or not 0 <= count <= MAX_RECORDS:
            raise ProtocolError(400, "malformed_header", "recordCount")
        if count != line_count:
            raise ProtocolError(400, "record_count_mismatch")
        if "startCursor" not in h or "endCursor" not in h or h["startCursor"] is not None or h["endCursor"] is not None:
            raise ProtocolError(400, "malformed_header", "cursors must be null for replace_window")
        w = h.get("window")
        if not isinstance(w, dict):
            raise ProtocolError(400, "malformed_header", "window")
        if not isinstance(w.get("replacementId"), str) or not _UUID_RE.match(w["replacementId"]):
            raise ProtocolError(400, "malformed_header", "window.replacementId")
        if w.get("selector") != spec.selector:
            raise ProtocolError(422, "registry_mismatch", "window.selector")
        start, end = w.get("startInclusive"), w.get("endExclusive")
        bound_kind = _DAY if spec.selector == "day" else _INT
        if not (_type_ok(bound_kind, start) and _type_ok(bound_kind, end)) or not start < end:
            raise ProtocolError(400, "malformed_header", "window bounds")
        parts, part = w.get("parts"), w.get("part")
        for v in (parts, part):
            if not isinstance(v, int) or isinstance(v, bool):
                raise ProtocolError(400, "malformed_header", "window.part/parts")
        if not 1 <= part <= parts:
            raise ProtocolError(400, "malformed_header", "window.part out of range")
        if parts > 1 and count == 0:
            raise ProtocolError(400, "malformed_header", "an empty window is one zero-record part")
        window = {"replacementId": w["replacementId"], "selector": spec.selector, "startInclusive": start,
                  "endExclusive": end, "part": part, "parts": parts}
        return spec, window

    def _validate_records(self, spec: StreamSpec, window: dict[str, Any],
                          records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        key_names = {n for n, _ in spec.keys}
        data_types = dict(spec.data)
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for r in records:
            if r.get("type") != "record" or not isinstance(r.get("key"), dict) or not isinstance(r.get("data"), dict):
                raise ProtocolError(400, "malformed_record")
            key, data = r["key"], r["data"]
            if set(key) != key_names:
                raise ProtocolError(422, "invalid_record", "key members")
            for name, kind in spec.keys:
                if not _type_ok(kind, key[name]):
                    raise ProtocolError(422, "invalid_record", f"key {name}")
            key = {n: (int(v) if kind == _INT else v) for (n, kind), v in ((s, key[s[0]]) for s in spec.keys)}
            selector_value = key[spec.keys[0][0]]
            if not window["startInclusive"] <= selector_value < window["endExclusive"]:
                raise ProtocolError(422, "invalid_record", "outside the declared window")
            clean: dict[str, Any] = {}
            for name, value in data.items():
                kind = data_types.get(name)
                if kind is None:
                    clean[name] = value  # unknown member: preserved, no semantics
                    continue
                if value is None:
                    if name in spec.required:
                        raise ProtocolError(422, "invalid_record", f"{name} is required")
                    clean[name] = None
                    continue
                if not _type_ok(kind, value):
                    raise ProtocolError(422, "invalid_record", f"{name} type")
                clean[name] = int(value) if kind == _INT else value
            for name in spec.required:
                if clean.get(name) is None:
                    raise ProtocolError(422, "invalid_record", f"{name} is required")
            ck = _canonical_key(spec, key)
            if ck in seen:
                raise ProtocolError(422, "duplicate_key")
            seen.add(ck)
            out.append({"key": key, "data": clean})
        return out

    @staticmethod
    def _stage_and_maybe_apply(work: dict[str, Any], spec: StreamSpec, source_id: str, device_id: str,
                               batch_id: str, window: dict[str, Any], records: list[dict[str, Any]]) -> set[str]:
        scope = scope_key(source_id, device_id, spec.name)
        rid = window["replacementId"]
        closed = work["closed"].setdefault(scope, [])
        if rid in closed:
            raise ProtocolError(409, "superseded_replacement")
        geometry = {k: window[k] for k in ("startInclusive", "endExclusive", "parts")}
        staged = work["staging"].get(scope)
        if staged is not None and staged["replacementId"] != rid:
            # A newer generation supersedes the incomplete older one.
            closed.append(staged["replacementId"])
            staged = None
        if staged is None:
            staged = {"replacementId": rid, "window": geometry, "parts": {}}
            work["staging"][scope] = staged
        elif staged["window"] != geometry:
            raise ProtocolError(409, "replacement_conflict", "window or parts changed within a generation")
        part_key = str(window["part"])
        existing = staged["parts"].get(part_key)
        if existing is not None and existing["batchId"] != batch_id:
            raise ProtocolError(409, "replacement_conflict", "part already staged by another batch")
        staged["parts"][part_key] = {"batchId": batch_id, "records": records}

        if len(staged["parts"]) < geometry["parts"]:
            del closed[:-MAX_SUPERSEDED_PER_SCOPE]
            return set()

        # Every part present: apply atomically.
        replacement: dict[str, dict[str, Any]] = {}
        for n in range(1, geometry["parts"] + 1):
            for rec in staged["parts"][str(n)]["records"]:
                ck = _canonical_key(spec, rec["key"])
                if ck in replacement:
                    raise ProtocolError(422, "duplicate_key", "across parts")
                replacement[ck] = rec
        rows = work["rows"].setdefault(scope, {})
        lo, hi = geometry["startInclusive"], geometry["endExclusive"]
        selector = spec.keys[0][0]
        for ck in [ck for ck, rec in rows.items() if lo <= rec["key"][selector] < hi and ck not in replacement]:
            del rows[ck]
        rows.update(replacement)
        del work["staging"][scope]
        closed.append(rid)
        del closed[:-MAX_SUPERSEDED_PER_SCOPE]
        return {scope}


def decode_entity(raw: bytes, content_encoding: str | None) -> bytes:
    """Undo the request's content coding with a hard bound on the decoded size."""
    enc = (content_encoding or "identity").strip().lower()
    if enc in ("", "identity"):
        if len(raw) > MAX_DECODED_BYTES:
            raise ProtocolError(413, "body_too_large")
        return raw
    if enc != "gzip":
        raise ProtocolError(415, "unsupported_content_encoding")
    import zlib

    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(raw, MAX_DECODED_BYTES + 1)
    except zlib.error as err:
        raise ProtocolError(400, "malformed_gzip") from err
    if len(out) > MAX_DECODED_BYTES or d.unconsumed_tail:
        raise ProtocolError(413, "body_too_large")
    if not d.eof:
        raise ProtocolError(400, "malformed_gzip", "truncated")
    return out
