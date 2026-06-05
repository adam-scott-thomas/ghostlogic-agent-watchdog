"""hook_spool adapter + Forwarder drain branch (M2).

Covers:
  - HookSpoolAdapter.tail_file yields the stored event verbatim (no re-mint),
    and yields nothing for empty / unparseable spool files.
  - ADAPTERS registry resolves "hook_spool".
  - F-WD-011: _watch_for_path admits <ns>_<uuid>.json under the spool glob and
    rejects non-.json siblings (counter files, temp files).
  - _drain_pending_files queues the finished event, records the source spool
    file in _spool_paths, and does NOT advance a byte offset for it.
  - Files already archived under hook-spool/shipped/ are not re-ingested.
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from logicd.adapters import ADAPTERS
from logicd.adapters.base import make_event
from logicd.adapters.hook_spool import HookSpoolAdapter
from logicd.client import KeyRevokedOrUnauthorized
from logicd.config import Config, WatchEntry
from logicd.watcher import Forwarder


def _make_spool_event(session_id: str = "s1", tool_name: str = "Bash") -> dict:
    payload = {"tool_input": {"command": "ls"}, "tool_output": {"stdout": "x"}}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return make_event(
        source="claude-code-hook",
        source_version=None,
        session_id=session_id,
        file_path="/tmp/t.jsonl",
        line_number=1,
        byte_offset=0,
        byte_end=len(raw),
        raw_line_bytes=raw,
        event_ns=1_700_000_000_000_000_000,
        tick_seconds=600,
        payload=payload,
        subtype="post_tool_use",
        tool_name=tool_name,
    )


def _write_spool(spool: Path, event: dict, ns: int = 1_700_000_000_000_000_000) -> Path:
    spool.mkdir(parents=True, exist_ok=True)
    f = spool / f"{ns}_{event['event_id']}.json"
    f.write_bytes(json.dumps(event, separators=(",", ":")).encode())
    return f


def _cfg(tmp_path: Path, watches: tuple[WatchEntry, ...]) -> Config:
    return Config(
        api_url="https://test.invalid",
        api_key="gl_agent_test",
        state_dir=tmp_path / "state",
        audit_log=tmp_path / "audit.log",
        tick_seconds=600,
        window_days=7,
        max_concurrent_posts=1,
        watches=watches,
        heartbeat_seconds=0,
    )


# ---- adapter ----

def test_registry_resolves_hook_spool():
    assert ADAPTERS["hook_spool"] is HookSpoolAdapter
    assert HookSpoolAdapter().name == "hook_spool"


def test_adapter_yields_event_verbatim_no_remint(tmp_path: Path):
    evt = _make_spool_event()
    f = _write_spool(tmp_path / "hook-spool", evt)
    out = list(HookSpoolAdapter().tail_file(f, 0, 0, 600))
    assert len(out) == 1
    assert out[0]["event_id"] == evt["event_id"]  # NOT re-minted
    assert out[0] == evt


def test_adapter_empty_or_bad_json_yields_nothing(tmp_path: Path):
    spool = tmp_path / "hook-spool"
    spool.mkdir(parents=True)
    empty = spool / "1_empty.json"
    empty.write_bytes(b"   \n")
    bad = spool / "2_bad.json"
    bad.write_bytes(b"{not json")
    assert list(HookSpoolAdapter().tail_file(empty, 0, 0, 600)) == []
    assert list(HookSpoolAdapter().tail_file(bad, 0, 0, 600)) == []


# ---- F-WD-011 watch matching ----

def test_watch_for_path_admits_spool_json_rejects_others(tmp_path: Path):
    spool = tmp_path / "state" / "logicd" / "hook-spool"
    watches = (
        WatchEntry(name="claude-code-hook", adapter="hook_spool",
                   paths=(str(spool / "*.json"),)),
    )
    good = spool / f"1700_{uuid.uuid4()}.json"
    assert Forwarder._watch_for_path(good, watches) is not None
    # counter + temp siblings must NOT match the *.json tail (F-WD-011)
    assert Forwarder._watch_for_path(spool / ".counters" / "s1.count", watches) is None
    assert Forwarder._watch_for_path(spool / ".1700_x.json.tmp", watches) is None


# ---- drain branch ----

def test_drain_queues_event_records_path_no_offset(tmp_path: Path):
    spool = tmp_path / "state" / "logicd" / "hook-spool"
    watches = (
        WatchEntry(name="claude-code-hook", adapter="hook_spool",
                   paths=(str(spool / "*.json"),)),
    )
    cfg = _cfg(tmp_path, watches)
    fwd = Forwarder(cfg)

    evt = _make_spool_event()
    f = _write_spool(spool, evt)

    fwd._pending_files.add(str(f))
    fwd._drain_pending_files()

    assert fwd.queue.count == 1
    queued = fwd.queue.events[0]
    assert queued["event_id"] == evt["event_id"]
    assert queued["source"] == "claude-code-hook"
    # source spool file recorded for M4 consumption
    assert fwd._spool_paths[evt["event_id"]] == f
    # no byte offset advanced for the spool file (durability is file-presence)
    assert fwd.state.get_offset(str(f)) == (0, 0)


def test_drain_skips_shipped_subdir(tmp_path: Path):
    spool = tmp_path / "state" / "logicd" / "hook-spool"
    watches = (
        WatchEntry(name="claude-code-hook", adapter="hook_spool",
                   paths=(str(spool / "*.json"),)),
    )
    cfg = _cfg(tmp_path, watches)
    fwd = Forwarder(cfg)

    evt = _make_spool_event()
    shipped = spool / "shipped"
    f = _write_spool(shipped, evt)

    fwd._pending_files.add(str(f))
    fwd._drain_pending_files()
    assert fwd.queue.count == 0  # archived files are not re-ingested


# ---- M4 durability ----

def test_commit_archives_spool_file_after_ship(tmp_path: Path):
    spool = tmp_path / "state" / "logicd" / "hook-spool"
    watches = (WatchEntry(name="h", adapter="hook_spool", paths=(str(spool / "*.json"),)),)
    fwd = Forwarder(_cfg(tmp_path, watches))

    evt = _make_spool_event()
    f = _write_spool(spool, evt)
    fwd._pending_files.add(str(f))
    fwd._drain_pending_files()
    queued = fwd.queue.drain()

    # Simulate a durable ship: _commit_offsets runs after client.ship succeeds.
    fwd._commit_offsets(queued)

    assert not f.exists()  # original consumed
    assert (spool / "shipped" / f.name).exists()  # archived, not deleted (Blackbeard)
    assert evt["event_id"] not in fwd._spool_paths  # map cleared


def test_crash_before_commit_leaves_spool_file(tmp_path: Path):
    """Durability: a file is consumed ONLY by _commit_offsets. If the ship
    raises before commit, the file stays in the spool and re-ships on restart."""
    spool = tmp_path / "state" / "logicd" / "hook-spool"
    watches = (WatchEntry(name="h", adapter="hook_spool", paths=(str(spool / "*.json"),)),)
    fwd = Forwarder(_cfg(tmp_path, watches))

    evt = _make_spool_event()
    f = _write_spool(spool, evt)
    fwd._pending_files.add(str(f))
    fwd._drain_pending_files()
    # No _commit_offsets call (crash before durable ship).
    assert f.exists()  # still on disk
    assert fwd._spool_paths[evt["event_id"]] == f  # still tracked for retry


# ---- M5: dead-letter / backpressure / 401-403 pause don't regress on spool ----

@pytest.mark.asyncio
async def test_auth_fatal_leaves_spool_file_and_pauses(tmp_path: Path):
    """F-WD-010 on the hook path: a 401/403 during ship must NOT consume the
    spool file (it ships next run) and must enter the paused state."""
    spool = tmp_path / "state" / "logicd" / "hook-spool"
    watches = (WatchEntry(name="h", adapter="hook_spool", paths=(str(spool / "*.json"),)),)
    fwd = Forwarder(_cfg(tmp_path, watches))

    evt = _make_spool_event()
    f = _write_spool(spool, evt)
    fwd._pending_files.add(str(f))
    fwd._drain_pending_files()

    client = AsyncMock()
    client.ship = AsyncMock(side_effect=KeyRevokedOrUnauthorized(403, "revoked"))

    with pytest.raises(KeyRevokedOrUnauthorized):
        await fwd._flush_live(client)

    assert f.exists()                       # spool file NOT consumed
    assert fwd._spool_paths[evt["event_id"]] == f
    assert fwd._paused is True              # F-WD-010 pause entered
    assert fwd._pause_file.exists()         # sentinel written; next run refuses to start


@pytest.mark.asyncio
async def test_batch_archives_all_hook_files_after_ship(tmp_path: Path):
    """A burst of hook events ships and every source spool file is archived."""
    spool = tmp_path / "state" / "logicd" / "hook-spool"
    watches = (WatchEntry(name="h", adapter="hook_spool", paths=(str(spool / "*.json"),)),)
    fwd = Forwarder(_cfg(tmp_path, watches))

    files = []
    for i in range(5):
        e = _make_spool_event(session_id=f"s{i}")
        files.append(_write_spool(spool, e, ns=1_700_000_000_000_000_000 + i))
    for p in files:
        fwd._pending_files.add(str(p))
    fwd._drain_pending_files()
    assert fwd.queue.count == 5

    client = AsyncMock()
    client.ship = AsyncMock(return_value=None)
    await fwd._flush_live(client)

    assert client.ship.await_count >= 1            # shipped (one batch under caps)
    assert not list(spool.glob("*.json"))          # all consumed
    assert len(list((spool / "shipped").glob("*.json"))) == 5  # all archived
    assert fwd._spool_paths == {}                  # map fully cleared
