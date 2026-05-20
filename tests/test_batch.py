"""Batch determinism + cadence rules + size/count slicing (F-WD-012)."""
import json

from logicd.batch import (
    BatchQueue,
    batch_id,
    slice_events,
    MAX_EVENTS_PER_BATCH,
    MAX_BYTES_PER_BATCH,
)


def _ev(i: int) -> dict:
    return {"event_id": f"e{i:04d}", "payload": {"k": "v"}}


def _bytes(events) -> int:
    return sum(len(json.dumps(e, separators=(",", ":")).encode("utf-8")) for e in events)


def test_batch_id_is_order_independent():
    a = [_ev(3), _ev(1), _ev(2)]
    b = [_ev(1), _ev(2), _ev(3)]
    assert batch_id(a) == batch_id(b)


def test_queue_thresholds():
    q = BatchQueue()
    assert not q.is_loaded
    for i in range(200):
        q.push(_ev(i))
    assert q.is_loaded
    drained = q.drain()
    assert len(drained) == 200
    assert q.count == 0
    assert not q.is_loaded


# ------------------------------------------------------------------
# F-WD-012: batch slicing
# ------------------------------------------------------------------

def test_slice_10mib_queue_produces_multiple_capped_batches():
    """10+ MiB synthetic queue -> >=2 batches, each under 5 MiB and 1000 events."""
    blob = "x" * 20_000  # ~20 KB per event
    events = [{"event_id": f"e{i:05d}", "payload": {"d": blob}} for i in range(600)]
    assert _bytes(events) > 10 * 1024 * 1024  # genuinely >10 MiB

    batches = slice_events(events)

    assert len(batches) >= 2
    for b in batches:
        assert len(b) <= MAX_EVENTS_PER_BATCH
        assert _bytes(b) <= MAX_BYTES_PER_BATCH
    # nothing dropped, order preserved
    flat = [e for b in batches for e in b]
    assert flat == events


def test_slice_caps_on_event_count():
    events = [_ev(i) for i in range(2500)]
    batches = slice_events(events)
    assert len(batches) >= 3
    assert all(len(b) <= MAX_EVENTS_PER_BATCH for b in batches)
    assert sum(len(b) for b in batches) == 2500


def test_slice_oversize_single_event_ships_alone():
    """A single event bigger than the byte cap can't be split — its own batch."""
    huge = {"event_id": "big", "payload": {"d": "y" * (MAX_BYTES_PER_BATCH + 1000)}}
    small = _ev(1)
    batches = slice_events([huge, small])
    assert [e["event_id"] for b in batches for e in b] == ["big", "e0001"]
    assert any(len(b) == 1 and b[0]["event_id"] == "big" for b in batches)


def test_slice_empty():
    assert slice_events([]) == []


def test_slice_batch_ids_differ_per_slice():
    events = [_ev(i) for i in range(2500)]
    batches = slice_events(events)
    ids = [batch_id(b) for b in batches]
    assert len(set(ids)) == len(ids)  # each slice gets a distinct deterministic id
