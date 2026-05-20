"""F-WD-012: _flush_live slices the drained queue into capped POSTs and
commits offsets per shipped slice, requeuing only the unshipped tail on
failure."""
from __future__ import annotations
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from logicd.batch import MAX_EVENTS_PER_BATCH, MAX_BYTES_PER_BATCH
from logicd.config import Config, PrivacyConfig
from logicd.watcher import Forwarder


def _cfg(tmp_path: Path) -> Config:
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


def _evt(i: int) -> dict:
    return {
        "event_id": f"e{i:05d}",
        "file_path": "C:/x.jsonl",
        "line_number": i,
        "byte_offset": i * 100,
        "byte_end": (i + 1) * 100,
        "sha256": "0" * 64,
        "captured_at_ns": 0,
        "tick_index": 0,
        "source": "claude-code",
        "event_type": "tool_event",
        "payload": {"d": "x" * 20_000},  # ~20 KB
    }


@pytest.mark.asyncio
async def test_flush_live_slices_into_multiple_ships(tmp_path: Path):
    fwd = Forwarder(_cfg(tmp_path))
    for i in range(600):  # ~12 MiB total
        fwd.queue.push(_evt(i))

    client = AsyncMock()
    await fwd._flush_live(client)

    assert client.ship.await_count >= 2
    for call in client.ship.await_args_list:
        batch = call.args[0]
        assert len(batch) <= MAX_EVENTS_PER_BATCH
        bytes_sum = sum(len(__import__("json").dumps(e, separators=(",", ":")).encode()) for e in batch)
        assert bytes_sum <= MAX_BYTES_PER_BATCH
    assert fwd.queue.count == 0
    fwd.state.close()


@pytest.mark.asyncio
async def test_flush_live_requeues_only_unshipped_tail_on_failure(tmp_path: Path):
    fwd = Forwarder(_cfg(tmp_path))
    for i in range(600):
        fwd.queue.push(_evt(i))

    calls = {"n": 0}

    async def flaky_ship(batch, hostname):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")

    client = AsyncMock()
    client.ship.side_effect = flaky_ship

    await fwd._flush_live(client)

    # First slice shipped+committed; from the 2nd slice onward requeued.
    assert calls["n"] == 2
    assert fwd.queue.count > 0
    assert fwd.queue.count < 600  # the first slice is NOT requeued
    log = (tmp_path / "audit.log").read_text()
    assert "flush_failed" in log
    fwd.state.close()
