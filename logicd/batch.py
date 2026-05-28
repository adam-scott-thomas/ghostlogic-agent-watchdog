"""Batching + flushing. Tick-boundary-triggered OR size/count-triggered.

A batch ships all events accumulated in a tick window as one POST. The batch_id
is `ghostseal.compute_batch_id(event_ids)` so retries are idempotent server-side
and the digest matches Blackbox V3 verification byte-equally (spec §3.3, §8.3).

BREAKING in 0.4.0: the old in-tree implementation appended `\\n` after every id
(N newlines for N ids). Spec §3.3 uses `"\\n".join(...)` (N-1 separators). The
new derivation produces a DIFFERENT digest for the same input set. Server-side
dedup will see a one-time discontinuity at the 0.3 → 0.4 cutover."""
from __future__ import annotations
import json
import random
from dataclasses import dataclass, field

from ghostseal import compute_batch_id

MAX_EVENTS_PER_BATCH = 1000   # well under server's 10k limit
MAX_BYTES_PER_BATCH = 5 * 1024 * 1024
IDLE_FLUSH_SECONDS = 5.0
LOADED_FLUSH_SECONDS = 1.0
LOADED_JITTER_SECONDS = 0.05
LOADED_THRESHOLD_EVENTS = 200
LOADED_THRESHOLD_BYTES = 1 * 1024 * 1024


def batch_id(events: list[dict]) -> str:
    """Derive the deterministic batch_id for a list of events.

    Thin wrapper over `ghostseal.compute_batch_id` that extracts the
    `event_id` field per event and delegates. ghostseal validates each id
    (non-empty string, no control chars in U+0000-U+001F) and computes
    sha256_hex of the sorted ids joined by `\\n`.
    """
    return compute_batch_id(e["event_id"] for e in events)


def _event_bytes(event: dict) -> int:
    return len(json.dumps(event, separators=(",", ":")).encode("utf-8"))


def slice_events(
    events: list[dict],
    *,
    max_events: int = MAX_EVENTS_PER_BATCH,
    max_bytes: int = MAX_BYTES_PER_BATCH,
) -> list[list[dict]]:
    """Greedily split events so no batch exceeds max_events OR max_bytes
    (sum of serialized-JSON event sizes), whichever hits first.

    A single event larger than max_bytes still ships alone — it cannot be
    split further, so it gets its own batch rather than being dropped.

    Audit ref: F-WD-012 (2026-05-19). `_flush_live` previously shipped
    whatever `drain()` returned; a busy file or a startup priming pass
    could produce a multi-hundred-MB POST that nginx 413s on every replay,
    which is exactly what drove the May 9/19 dead-letter doom loop."""
    batches: list[list[dict]] = []
    cur: list[dict] = []
    cur_bytes = 0
    for e in events:
        sz = _event_bytes(e)
        if cur and (len(cur) >= max_events or cur_bytes + sz > max_bytes):
            batches.append(cur)
            cur = []
            cur_bytes = 0
        cur.append(e)
        cur_bytes += sz
    if cur:
        batches.append(cur)
    return batches


@dataclass
class BatchQueue:
    events: list[dict] = field(default_factory=list)
    bytes_accumulated: int = 0

    def push(self, event: dict) -> None:
        self.events.append(event)
        self.bytes_accumulated += len(json.dumps(event, separators=(",", ":")))

    def drain(self) -> list[dict]:
        out, self.events = self.events, []
        self.bytes_accumulated = 0
        return out

    @property
    def count(self) -> int:
        return len(self.events)

    @property
    def is_loaded(self) -> bool:
        return (
            self.count >= LOADED_THRESHOLD_EVENTS
            or self.bytes_accumulated >= LOADED_THRESHOLD_BYTES
        )

    @property
    def should_flush_now(self) -> bool:
        return (
            self.count >= MAX_EVENTS_PER_BATCH
            or self.bytes_accumulated >= MAX_BYTES_PER_BATCH
        )


def next_flush_delay(queue: BatchQueue) -> float:
    """Adaptive flush cadence: 5s idle, 1s ± 50ms jitter under load."""
    if queue.is_loaded:
        return LOADED_FLUSH_SECONDS + random.uniform(-LOADED_JITTER_SECONDS, LOADED_JITTER_SECONDS)
    return IDLE_FLUSH_SECONDS
