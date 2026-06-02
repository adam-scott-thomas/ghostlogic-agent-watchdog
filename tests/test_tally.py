# SPDX-License-Identifier: Apache-2.0
"""Tests for the client-side event tally + the IngestClient body tap.

Time is always injected (ts_ns / now_ns) — the engine never reads a clock —
so windows are deterministic and the state is resume-safe.

Duplicates counted here are TRANSPORT-level: events this agent re-shipped
(retries / dead-letter replays). The server's `event_id UNIQUE` is the
canonical truth source; these are deliberately labelled `client_dupes_*` so
client- vs server-side duplication never gets conflated.
"""
from logicd.tally import EventTally, tap_batch

H = 3600 * 10**9  # one hour in nanoseconds


def test_recent_events_counted_in_every_window():
    t = EventTally()
    now = 100 * H
    for i in range(5):
        t.record("logicd", f"e{i}", now - 10)
    a = t.snapshot(now)["agents"]["logicd"]
    assert a["h24"] == 5
    assert a["h72"] == 5
    assert a["lifetime"] == 5


def test_events_between_24_and_72_hours_excluded_from_24h():
    t = EventTally()
    now = 100 * H
    t.record("logicd", "old", now - 30 * H)
    t.record("logicd", "new", now - 1 * H)
    a = t.snapshot(now)["agents"]["logicd"]
    assert a["h24"] == 1
    assert a["h72"] == 2
    assert a["lifetime"] == 2


def test_events_older_than_72h_only_in_lifetime():
    t = EventTally()
    now = 100 * H
    t.record("logicd", "ancient", now - 100 * H)
    t.record("logicd", "fresh", now - 1 * H)
    a = t.snapshot(now)["agents"]["logicd"]
    assert a["h24"] == 1
    assert a["h72"] == 1
    assert a["lifetime"] == 2


def test_duplicate_event_id_still_added_to_totals_and_flagged_as_client_dupe():
    t = EventTally()
    now = 100 * H
    t.record("logicd", "dup", now - 10)
    t.record("logicd", "dup", now - 5)   # replay/retry: same event_id
    a = t.snapshot(now)["agents"]["logicd"]
    assert a["lifetime"] == 2                 # total counts duplicates
    assert a["h24"] == 2
    assert a["client_dupes_lifetime"] == 1    # one transport-level duplicate
    assert a["client_dupes_h24"] == 1


def test_multiple_agents_breakdown_and_total():
    t = EventTally(labels={"logicd": "pip", "node-agent": "npm"})
    now = 100 * H
    t.record("logicd", "a1", now - 10)
    t.record("logicd", "a2", now - 10)
    t.record("node-agent", "b1", now - 10)
    snap = t.snapshot(now)
    assert snap["agents"]["logicd"]["label"] == "pip"
    assert snap["agents"]["logicd"]["h24"] == 2
    assert snap["agents"]["node-agent"]["label"] == "npm"
    assert snap["agents"]["node-agent"]["h24"] == 1
    assert snap["total"]["h24"] == 3
    assert snap["total"]["lifetime"] == 3


def test_total_includes_duplicates_added_up_across_agents():
    t = EventTally()
    now = 100 * H
    t.record("logicd", "x", now - 10)
    t.record("node-agent", "x", now - 10)
    snap = t.snapshot(now)
    assert snap["total"]["lifetime"] == 2
    assert snap["total"]["client_dupes_lifetime"] == 1


def test_unknown_agent_label_falls_back_to_agent_id():
    t = EventTally(labels={"logicd": "pip"})
    now = 100 * H
    t.record("html-collector", "h1", now - 10)
    assert t.snapshot(now)["agents"]["html-collector"]["label"] == "html-collector"


def test_persistence_round_trip():
    t = EventTally(labels={"logicd": "pip"})
    now = 100 * H
    t.record("logicd", "a", now - 1 * H)
    t.record("logicd", "a", now - 2 * H)
    t.record("node-agent", "b", now - 40 * H)
    restored = EventTally.from_dict(t.to_dict())
    assert restored.snapshot(now) == t.snapshot(now)


# ── the body tap ─────────────────────────────────────────────────────────────

def test_tap_batch_uses_captured_at_ns():
    t = EventTally()
    tap_batch(t, {"agent_id": "logicd",
                  "events": [{"event_id": "e1", "captured_at_ns": 100 * H}]})
    assert t.snapshot(100 * H + 1)["agents"]["logicd"]["lifetime"] == 1


def test_tap_batch_falls_back_to_ts_ns_when_no_captured_at():
    t = EventTally()
    tap_batch(t, {"agent_id": "logicd",
                  "events": [{"event_id": "e1", "ts_ns": 100 * H}]})
    assert t.snapshot(100 * H + 1)["agents"]["logicd"]["lifetime"] == 1


def test_tap_batch_records_each_event_under_the_batch_agent():
    t = EventTally(labels={"logicd": "pip"})
    tap_batch(t, {"agent_id": "logicd", "events": [
        {"event_id": "e1", "captured_at_ns": 100 * H},
        {"event_id": "e2", "captured_at_ns": 100 * H},
        {"event_id": "e3", "captured_at_ns": 100 * H},
    ]})
    a = t.snapshot(100 * H + 1)["agents"]["logicd"]
    assert a["label"] == "pip"
    assert a["lifetime"] == 3


# ── IngestClient wiring ──────────────────────────────────────────────────────

def _make_client(tmp_path, tally):
    from logicd.client import IngestClient
    from logicd.audit import AuditLog
    return IngestClient(
        api_url="http://example.invalid",
        api_key="k",
        audit=AuditLog(tmp_path / "audit.log"),
        dead_letter_dir=tmp_path / "dl",
        tally=tally,
    )


def test_ingest_client_records_delivered_events_into_tally(tmp_path):
    tally = EventTally(labels={"logicd": "pip"})
    client = _make_client(tmp_path, tally)
    body = {"agent_id": "logicd", "events": [
        {"event_id": "e1", "captured_at_ns": 100 * H},
        {"event_id": "e2", "captured_at_ns": 100 * H},
    ]}
    client._record_delivery(body)
    a = tally.snapshot(100 * H + 1)["agents"]["logicd"]
    assert a["lifetime"] == 2
    assert a["h24"] == 2


def test_ingest_client_replayed_delivery_counts_as_client_dupe(tmp_path):
    tally = EventTally()
    client = _make_client(tmp_path, tally)
    body = {"agent_id": "logicd", "events": [
        {"event_id": "e1", "captured_at_ns": 100 * H},
        {"event_id": "e2", "captured_at_ns": 100 * H},
    ]}
    client._record_delivery(body)
    client._record_delivery(body)   # dead-letter replay of the same batch
    a = tally.snapshot(100 * H + 1)["agents"]["logicd"]
    assert a["lifetime"] == 4                  # all deliveries counted
    assert a["client_dupes_lifetime"] == 2     # the replay's two events


def test_ingest_client_without_tally_is_a_noop(tmp_path):
    client = _make_client(tmp_path, None)
    # Must not raise when no tally is wired.
    client._record_delivery({"agent_id": "logicd", "events": [
        {"event_id": "e1", "captured_at_ns": 100 * H}]})
