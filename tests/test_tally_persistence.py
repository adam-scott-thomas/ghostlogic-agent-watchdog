# SPDX-License-Identifier: Apache-2.0
"""Persistence helpers (load_tally / persist_tally) + Forwarder wiring.

The tally survives daemon restarts (state file) and exposes a HUD-facing
snapshot file. A corrupt counter file must never take down ingestion.
"""
from __future__ import annotations
import json

from logicd.tally import EventTally, load_tally, persist_tally
from logicd.config import Config, PrivacyConfig
from logicd.watcher import Forwarder

H = 3600 * 10**9


def _cfg(tmp_path):
    return Config(
        api_url="https://test.invalid",
        api_key="gl_agent_test",
        state_dir=tmp_path / "state",
        audit_log=tmp_path / "audit.log",
        tick_seconds=600,
        window_days=7,
        max_concurrent_posts=1,
        watches=(),
        privacy=PrivacyConfig(),
        heartbeat_seconds=0,
    )


def test_load_tally_fresh_when_no_file(tmp_path):
    t = load_tally(tmp_path / "missing.json", labels={"logicd": "pip"})
    assert t.snapshot(100 * H)["total"]["lifetime"] == 0


def test_persist_then_load_round_trips(tmp_path):
    state, snap = tmp_path / "s.json", tmp_path / "hud.json"
    t = EventTally(labels={"logicd": "pip"})
    t.record("logicd", "e1", 100 * H)
    t.record("logicd", "e1", 100 * H)   # client-side dupe
    persist_tally(t, state, snap, now_ns=100 * H + 1)
    restored = load_tally(state)
    assert restored.snapshot(100 * H + 1) == t.snapshot(100 * H + 1)


def test_persist_writes_hud_snapshot_file(tmp_path):
    state, snap = tmp_path / "s.json", tmp_path / "hud.json"
    t = EventTally(labels={"logicd": "pip"})
    t.record("logicd", "e1", 100 * H)
    persist_tally(t, state, snap, now_ns=100 * H + 1)
    data = json.loads(snap.read_text(encoding="utf-8"))
    assert data["agents"]["logicd"]["label"] == "pip"
    assert data["agents"]["logicd"]["lifetime"] == 1
    assert data["total"]["lifetime"] == 1


def test_load_tally_survives_corrupt_state_file(tmp_path):
    state = tmp_path / "s.json"
    state.write_text("{ not valid json", encoding="utf-8")
    t = load_tally(state, labels={"logicd": "pip"})
    assert t.snapshot(100 * H)["total"]["lifetime"] == 0


def test_load_tally_applies_code_labels_over_persisted(tmp_path):
    state, snap = tmp_path / "s.json", tmp_path / "hud.json"
    t = EventTally()                       # persisted with no label
    t.record("logicd", "e1", 100 * H)
    persist_tally(t, state, snap, now_ns=100 * H + 1)
    restored = load_tally(state, labels={"logicd": "pip"})
    assert restored.snapshot(100 * H + 1)["agents"]["logicd"]["label"] == "pip"


def test_forwarder_creates_tally(tmp_path):
    fwd = Forwarder(_cfg(tmp_path))
    assert isinstance(fwd.tally, EventTally)
    assert fwd.tally.snapshot(100 * H)["total"]["lifetime"] == 0


def test_forwarder_persist_writes_snapshot(tmp_path):
    fwd = Forwarder(_cfg(tmp_path))
    fwd.tally.record("logicd", "e1", 100 * H)
    fwd._persist_tally()
    data = json.loads(fwd.hud_snapshot_path.read_text(encoding="utf-8"))
    assert data["agents"]["logicd"]["label"] == "pip"
    assert data["agents"]["logicd"]["lifetime"] == 1
