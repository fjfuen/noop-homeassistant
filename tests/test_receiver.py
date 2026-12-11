"""Protocol tests for the pure receiver (no Home Assistant needed)."""

from __future__ import annotations

import gzip
import json
import uuid

import pytest

from custom_components.noop.receiver import (
    MAX_DECODED_BYTES,
    ProtocolError,
    Receiver,
    decode_entity,
    parse_scope_key,
    scope_key,
)

SRC = "3a3486dd-5030-4e17-a00d-a781399890f9"
DEV = "whoop-4C0810001-noop"


def uid() -> str:
    return str(uuid.uuid4())


def body(stream: str, records: list[dict], *, start, end, selector=None, rid=None, part=1, parts=1,
         batch_id=None, source=SRC, device=DEV, count=None, **over) -> bytes:
    selector = selector or ("day" if stream == "dailyMetric" else "startTs")
    header = {
        "type": "batch", "protocolVersion": "1.0", "batchId": batch_id or uid(), "sourceId": source,
        "deviceId": device, "stream": stream, "delivery": "replace_window",
        "recordCount": len(records) if count is None else count, "startCursor": None, "endCursor": None,
        "window": {"replacementId": rid or uid(), "selector": selector, "startInclusive": start,
                   "endExclusive": end, "part": part, "parts": parts},
    }
    header.update(over)
    lines = [header] + [{"type": "record", "key": r["key"], "data": r["data"]} for r in records]
    return ("\n".join(json.dumps(o, separators=(",", ":")) for o in lines) + "\n").encode()


def daily(day: str, **data) -> dict:
    return {"key": {"day": day}, "data": data}


def sleep(start: int, end: int, **data) -> dict:
    return {"key": {"startTs": start}, "data": {"endTs": end, "userEdited": False, **data}}


def rows(rx: Receiver, stream: str, device=DEV) -> dict:
    return {json.loads(k)[0]: v["data"] for k, v in rx.state["rows"].get(scope_key(SRC, device, stream), {}).items()}


def test_capabilities_negotiates_1_0_only():
    rx = Receiver()
    caps = rx.capabilities("1.0")
    assert caps["type"] == "capabilities"
    assert caps["protocolVersion"] == "1.0"
    assert caps["streams"] == ["dailyMetric", "sleepSession", "workout"]
    assert caps == rx.capabilities("2.0, 1.0")
    with pytest.raises(ProtocolError) as e:
        rx.capabilities("2.0")
    assert e.value.status == 406


def test_ack_shape_matches_request_exactly():
    rx = Receiver()
    b = body("dailyMetric", [daily("2026-12-09", recovery=61.5, restingHr=52)],
             start="2026-12-09", end="2026-12-10", batch_id="e835f32f-60e7-4c93-90a0-51eb6830119a")
    ack, changed = rx.handle_batch(b)
    assert ack == {"protocolVersion": "1.0", "batchId": "e835f32f-60e7-4c93-90a0-51eb6830119a",
                   "stream": "dailyMetric", "deviceId": DEV, "endCursor": None, "acceptedRows": 1,
                   "status": "accepted"}
    assert changed == {scope_key(SRC, DEV, "dailyMetric")}
    assert rows(rx, "dailyMetric") == {"2026-12-09": {"recovery": 61.5, "restingHr": 52}}


def test_retry_is_idempotent_and_reuse_with_different_bytes_conflicts():
    rx = Receiver()
    bid = uid()
    rid = uid()
    b = body("dailyMetric", [daily("2026-12-09", recovery=50)], start="2026-12-09", end="2026-12-10",
             batch_id=bid, rid=rid)
    ack1, _ = rx.handle_batch(b)
    ack2, changed = rx.handle_batch(b)
    assert ack1 == ack2 and changed == set()
    other = body("dailyMetric", [daily("2026-12-09", recovery=51)], start="2026-12-09", end="2026-12-10",
                 batch_id=bid, rid=rid)
    with pytest.raises(ProtocolError) as e:
        rx.handle_batch(other)
    assert e.value.status == 409
    assert rows(rx, "dailyMetric") == {"2026-12-09": {"recovery": 50}}


def test_replace_window_deletes_absent_rows_inside_window_only():
    rx = Receiver()
    rx.handle_batch(body("dailyMetric", [daily("2026-12-01", recovery=1), daily("2026-12-05", recovery=5),
                                         daily("2026-12-09", recovery=9)], start="2026-12-01", end="2026-12-10"))
    # Replace 12-04..12-09 with only 12-09: 12-05 is deleted, 12-01 (outside) untouched.
    rx.handle_batch(body("dailyMetric", [daily("2026-12-09", recovery=90)], start="2026-12-04", end="2026-12-10"))
    assert rows(rx, "dailyMetric") == {"2026-12-01": {"recovery": 1}, "2026-12-09": {"recovery": 90}}
    # An empty window is authoritative too.
    rx.handle_batch(body("dailyMetric", [], start="2026-12-09", end="2026-12-10"))
    assert rows(rx, "dailyMetric") == {"2026-12-01": {"recovery": 1}}


def test_multi_part_applies_only_when_complete_and_out_of_order():
    rx = Receiver()
    rid = uid()
    p2 = body("sleepSession", [sleep(200, 300)], start=0, end=1000, rid=rid, part=2, parts=2)
    p1 = body("sleepSession", [sleep(100, 150)], start=0, end=1000, rid=rid, part=1, parts=2)
    _, changed = rx.handle_batch(p2)
    assert changed == set() and rows(rx, "sleepSession") == {}
    _, changed = rx.handle_batch(p1)
    assert changed == {scope_key(SRC, DEV, "sleepSession")}
    assert set(rows(rx, "sleepSession")) == {100, 200}


def test_newer_generation_supersedes_incomplete_older_one():
    rx = Receiver()
    old, new = uid(), uid()
    rx.handle_batch(body("sleepSession", [sleep(100, 150)], start=0, end=1000, rid=old, part=1, parts=2))
    rx.handle_batch(body("sleepSession", [sleep(500, 600)], start=0, end=1000, rid=new))
    assert set(rows(rx, "sleepSession")) == {500}
    with pytest.raises(ProtocolError) as e:
        rx.handle_batch(body("sleepSession", [sleep(200, 300)], start=0, end=1000, rid=old, part=2, parts=2))
    assert e.value.status == 409


def test_conflicting_part_geometry_is_rejected():
    rx = Receiver()
    rid = uid()
    rx.handle_batch(body("sleepSession", [sleep(100, 150)], start=0, end=1000, rid=rid, part=1, parts=2))
    with pytest.raises(ProtocolError) as e:
        rx.handle_batch(body("sleepSession", [sleep(200, 300)], start=0, end=2000, rid=rid, part=2, parts=2))
    assert e.value.status == 409


@pytest.mark.parametrize(
    "make, status",
    [
        (lambda: body("hrSample", [], start=0, end=1), 422),
        (lambda: body("bogus", [], start=0, end=1), 422),
        (lambda: body("dailyMetric", [], start="2026-12-02", end="2026-12-01"), 400),
        (lambda: body("dailyMetric", [daily("2026-11-01")], start="2026-12-01", end="2026-12-02"), 422),
        (lambda: body("dailyMetric", [daily("2026-12-01")], start="2026-12-01", end="2026-12-02", count=2), 400),
        (lambda: body("dailyMetric", [daily("2026-12-01"), daily("2026-12-01")], start="2026-12-01",
                      end="2026-12-02"), 422),
        (lambda: body("sleepSession", [{"key": {"startTs": 5}, "data": {"endTs": None, "userEdited": False}}],
                      start=0, end=10), 422),
        (lambda: body("sleepSession", [{"key": {"startTs": 5}, "data": {"endTs": 9, "userEdited": 0}}],
                      start=0, end=10), 422),
        (lambda: body("dailyMetric", [], start=0, end=1), 400),
        (lambda: body("dailyMetric", [], start="2026-12-01", end="2026-12-02", protocolVersion="2.0"), 422),
        (lambda: body("dailyMetric", [], start="2026-12-01", end="2026-12-02", batchId="NOT-A-UUID"), 400),
        (lambda: body("dailyMetric", [], start="2026-12-01", end="2026-12-02", startCursor={"rowId": 1}), 400),
        (lambda: b'{"type":"batch"}', 400),
        (lambda: b"not json\n", 400),
    ],
)
def test_invalid_requests_are_rejected_without_side_effects(make, status):
    rx = Receiver()
    before = json.dumps(rx.state, sort_keys=True)
    with pytest.raises(ProtocolError) as e:
        rx.handle_batch(make())
    assert e.value.status == status
    assert json.dumps(rx.state, sort_keys=True) == before


def test_unknown_data_members_are_preserved_and_workout_two_part_key():
    rx = Receiver()
    rec = {"key": {"startTs": 10, "sport": "run"},
           "data": {"endTs": 20, "source": "noop", "routePolyline": None, "futureField": 3}}
    rx.handle_batch(body("workout", [rec], start=0, end=100))
    stored = next(iter(rx.state["rows"][scope_key(SRC, DEV, "workout")].values()))
    assert stored["key"] == {"startTs": 10, "sport": "run"}
    assert stored["data"]["futureField"] == 3


def test_scopes_are_isolated_by_source_and_device():
    rx = Receiver()
    other_src = uid()
    rx.handle_batch(body("dailyMetric", [daily("2026-12-09", recovery=1)], start="2026-12-09", end="2026-12-10"))
    rx.handle_batch(body("dailyMetric", [], start="2026-12-09", end="2026-12-10", source=other_src))
    assert rows(rx, "dailyMetric") == {"2026-12-09": {"recovery": 1}}
    assert parse_scope_key(scope_key(other_src, DEV, "dailyMetric")) == (other_src, DEV, "dailyMetric")


def test_state_round_trips_through_json():
    rx = Receiver()
    rx.handle_batch(body("dailyMetric", [daily("2026-12-09", recovery=1)], start="2026-12-09", end="2026-12-10"))
    clone = Receiver(json.loads(json.dumps(rx.state)))
    assert clone.state == rx.state


def test_gzip_and_size_limits():
    raw = body("dailyMetric", [], start="2026-12-09", end="2026-12-10")
    assert decode_entity(gzip.compress(raw), "gzip") == raw
    assert decode_entity(raw, None) == raw
    with pytest.raises(ProtocolError) as e:
        decode_entity(raw, "br")
    assert e.value.status == 415
    with pytest.raises(ProtocolError) as e:
        decode_entity(gzip.compress(b"x" * (MAX_DECODED_BYTES + 10)), "gzip")
    assert e.value.status == 413
