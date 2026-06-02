# SPDX-License-Identifier: Apache-2.0
"""Client-side event tally for the Transparency HUD.

A windowed, per-agent event counter fed by the body tap on logicd's outbound
batches (see `tap_batch` + IngestClient). Pure and deterministic: time is always
injected (ts_ns on record, now_ns on snapshot) — the engine never reads a clock —
so windows are reproducible and the state is resume-safe.

Counting rules (per spec):
- 72 hourly buckets held in memory; 24h total = the most recent 24 buckets.
- A monotonic lifetime total per agent (never rolls off).
- Multiple agents are kept separate and labelled (e.g. pip / npm / html);
  the grand total sums every agent.
- The total counts ALL events, duplicates included. Duplicates are ALSO
  surfaced separately so they are visible, not hidden.

IMPORTANT — which dedupe layer this is. GhostLogic has THREE distinct layers
(GhostLogic Dedupe design spec, §2) that must never be conflated:
  - INGEST IDEMPOTENCY layer  (wire R4/R7): don't persist the same wire event
    twice. event_id is the dedup_key (UNIQUE); batch replay short-circuits.
  - IDENTITY PRIMITIVE layer   (ghostseal): content/byte identity of a sealed
    object — pure, deterministic, cross-language.
  - SEMANTIC EQUIVALENCE layer (ghostresolve): whether two *different* objects
    are the *same thing*. Paid, probabilistic, offline. NOT this file.

What this counter measures lives in the INGEST IDEMPOTENCY layer, observed from
the client: the same event_id this agent re-shipped (HTTP retries, dead-letter
replays). It is named `client_dupes_*` because it is the client's view; the
server's `event_id UNIQUE` (R4) is the authoritative idempotency enforcement,
and a future `server_dupes_*` lane reconciles the two — never conflates them.
Detection is window-bounded (a repeat of an event_id last seen inside the
retained window); real replays recur within minutes, well inside 72h.
"""
from __future__ import annotations

import json
from pathlib import Path

HOUR_NS = 3600 * 10**9  # one hour in nanoseconds
_METRICS = (
    "h24", "h72", "lifetime",
    "client_dupes_h24", "client_dupes_h72", "client_dupes_lifetime",
)


class EventTally:
    def __init__(self, labels: dict | None = None, window_hours: int = 72):
        self._labels = dict(labels or {})
        self._window = window_hours
        self._buckets: dict[str, dict[int, int]] = {}       # agent -> {hour: events}
        self._dupe_buckets: dict[str, dict[int, int]] = {}  # agent -> {hour: client dupes}
        self._lifetime: dict[str, int] = {}                 # agent -> total events
        self._dupe_lifetime: dict[str, int] = {}            # agent -> total client dupes
        self._seen: dict[str, int] = {}                     # event_id -> hour (window-bounded)
        self._max_hour: int | None = None

    def record(self, agent_id: str, event_id: str, ts_ns: int) -> None:
        hour = ts_ns // HOUR_NS
        if self._max_hour is None or hour > self._max_hour:
            self._max_hour = hour
            self._prune_seen()

        is_dup = event_id in self._seen
        self._seen[event_id] = max(self._seen.get(event_id, hour), hour)

        # Raw count always increments — the total includes duplicates.
        self._bump(self._buckets, agent_id, hour)
        self._lifetime[agent_id] = self._lifetime.get(agent_id, 0) + 1

        if is_dup:
            self._bump(self._dupe_buckets, agent_id, hour)
            self._dupe_lifetime[agent_id] = self._dupe_lifetime.get(agent_id, 0) + 1

    @staticmethod
    def _bump(store: dict, agent_id: str, hour: int) -> None:
        store.setdefault(agent_id, {})
        store[agent_id][hour] = store[agent_id].get(hour, 0) + 1

    def _prune_seen(self) -> None:
        if self._max_hour is None:
            return
        cutoff = self._max_hour - self._window + 1
        self._seen = {e: h for e, h in self._seen.items() if h >= cutoff}

    @staticmethod
    def _window_sum(buckets: dict[int, int], cur_hour: int, hours: int) -> int:
        lo = cur_hour - hours + 1
        return sum(c for h, c in buckets.items() if lo <= h <= cur_hour)

    def _agent_view(self, agent_id: str, cur_hour: int) -> dict:
        eb = self._buckets.get(agent_id, {})
        db = self._dupe_buckets.get(agent_id, {})
        return {
            "label": self._labels.get(agent_id, agent_id),
            "h24": self._window_sum(eb, cur_hour, 24),
            "h72": self._window_sum(eb, cur_hour, self._window),
            "lifetime": self._lifetime.get(agent_id, 0),
            "client_dupes_h24": self._window_sum(db, cur_hour, 24),
            "client_dupes_h72": self._window_sum(db, cur_hour, self._window),
            "client_dupes_lifetime": self._dupe_lifetime.get(agent_id, 0),
        }

    def snapshot(self, now_ns: int) -> dict:
        cur_hour = now_ns // HOUR_NS
        agents = {a: self._agent_view(a, cur_hour) for a in sorted(self._buckets)}
        total = {k: 0 for k in _METRICS}
        for view in agents.values():
            for k in _METRICS:
                total[k] += view[k]
        return {"now_ns": now_ns, "agents": agents, "total": total}

    def to_dict(self) -> dict:
        def _strkeys(store):
            return {a: {str(h): c for h, c in b.items()} for a, b in store.items()}
        return {
            "labels": self._labels,
            "window": self._window,
            "buckets": _strkeys(self._buckets),
            "dupe_buckets": _strkeys(self._dupe_buckets),
            "lifetime": self._lifetime,
            "dupe_lifetime": self._dupe_lifetime,
            "seen": self._seen,
            "max_hour": self._max_hour,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "EventTally":
        def _intkeys(store):
            return {a: {int(h): c for h, c in b.items()} for a, b in store.items()}
        t = cls(labels=d.get("labels"), window_hours=d.get("window", 72))
        t._buckets = _intkeys(d.get("buckets", {}))
        t._dupe_buckets = _intkeys(d.get("dupe_buckets", {}))
        t._lifetime = dict(d.get("lifetime", {}))
        t._dupe_lifetime = dict(d.get("dupe_lifetime", {}))
        t._seen = dict(d.get("seen", {}))
        t._max_hour = d.get("max_hour")
        return t


def _atomic_write(path: Path, text: str) -> None:
    """Write via a temp file + atomic replace so a reader (the HUD) polling the
    file never sees a half-written snapshot."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def load_tally(state_path, labels: dict | None = None) -> EventTally:
    """Restore a tally from its on-disk state, or return a fresh one.

    A corrupt or unreadable state file yields a fresh tally rather than raising
    — a counter must never take down the daemon. Code-side `labels` are applied
    over the persisted ones so label changes take effect on restart.
    """
    p = Path(state_path)
    t: EventTally
    if p.exists():
        try:
            t = EventTally.from_dict(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            t = EventTally()
    else:
        t = EventTally()
    if labels:
        t._labels.update(labels)
    return t


def persist_tally(tally: EventTally, state_path, snapshot_path, now_ns: int) -> None:
    """Persist the tally's full state (for restart) and a rendered HUD snapshot
    (for the Transparency HUD to read). Both writes are atomic."""
    state_p, snap_p = Path(state_path), Path(snapshot_path)
    state_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(state_p, json.dumps(tally.to_dict()))
    _atomic_write(snap_p, json.dumps(tally.snapshot(now_ns), indent=2))


def tap_batch(tally: EventTally, body: dict) -> None:
    """Feed one outbound batch envelope into the tally — the body tap.

    Records every event individually (per-event, not aggregate counts) so true
    per-event replay detection works. Uses `captured_at_ns` (the canonical wire
    capture time, R5), falling back to `ts_ns` (source time) when absent.
    """
    agent_id = body.get("agent_id", "")
    for e in body.get("events", []):
        ts_ns = e.get("captured_at_ns") or e.get("ts_ns") or 0
        tally.record(agent_id, e["event_id"], ts_ns)
