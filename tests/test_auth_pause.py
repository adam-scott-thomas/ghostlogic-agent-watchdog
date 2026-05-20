"""F-WD-010: 401/403 hard-pauses the daemon instead of looping forever.

On auth-fatal, _flush_live must: requeue the unshipped tail, emit a
structured `key_revoked` audit event (status, key last4, response
excerpt), write a pause sentinel, set the paused flag, and propagate.
Once paused, no further flushes are attempted. `logicd status` surfaces
the paused state; the next `logicd run` refuses to start until re-enroll."""
from __future__ import annotations
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from logicd.client import KeyRevokedOrUnauthorized
from logicd.config import Config, PrivacyConfig
from logicd.watcher import Forwarder
from logicd.__main__ import _status, _run, EXIT_AUTH_FATAL, EXIT_OK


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
        "byte_offset": i * 10,
        "byte_end": (i + 1) * 10,
        "sha256": "0" * 64,
        "captured_at_ns": 0,
        "tick_index": 0,
        "source": "claude-code",
        "event_type": "tool_event",
        "payload": {"k": "v"},
    }


@pytest.mark.asyncio
async def test_flush_live_pauses_on_401(tmp_path: Path):
    fwd = Forwarder(_cfg(tmp_path))
    for i in range(10):
        fwd.queue.push(_evt(i))

    client = AsyncMock()
    client.ship.side_effect = KeyRevokedOrUnauthorized(401, "Invalid or missing API key")

    with pytest.raises(KeyRevokedOrUnauthorized):
        await fwd._flush_live(client)

    assert fwd._paused is True
    assert fwd._pause_file.exists()
    data = json.loads(fwd._pause_file.read_text(encoding="utf-8"))
    assert data["status"] == 401
    assert data["key_last4"] == "test"  # gl_agent_test -> last4
    assert data["reason"] == "key_revoked"

    log = (tmp_path / "audit.log").read_text()
    assert "key_revoked" in log

    # events requeued, not silently dropped
    assert fwd.queue.count == 10
    fwd.state.close()


@pytest.mark.asyncio
async def test_paused_daemon_attempts_no_flushes(tmp_path: Path):
    fwd = Forwarder(_cfg(tmp_path))
    fwd._paused = True
    for i in range(5):
        fwd.queue.push(_evt(i))

    client = AsyncMock()
    await fwd._flush(client)

    client.ship.assert_not_awaited()
    client.ship_prepared.assert_not_awaited()
    fwd.state.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_pause_via_presealed_replay(tmp_path: Path, status: int):
    fwd = Forwarder(_cfg(tmp_path))
    fwd._presealed = [({"batch_id": "b1", "events": [_evt(1)]}, tmp_path / "dl1.json")]

    client = AsyncMock()
    client.ship_prepared.side_effect = KeyRevokedOrUnauthorized(status, "nope")

    with pytest.raises(KeyRevokedOrUnauthorized):
        await fwd._flush_presealed(client)

    assert fwd._paused is True
    # the DL entry is preserved for replay after re-enrollment
    assert len(fwd._presealed) == 1
    fwd.state.close()


def _write_min_toml(tmp_path: Path, *, https: bool = True) -> Path:
    state = tmp_path / "state"
    url = "https://api.ghostlogic.tech" if https else "http://x"
    body = f"""
state_dir = {str(state).replace(chr(92), '/')!r}
audit_log = {str(tmp_path / 'audit.log').replace(chr(92), '/')!r}
heartbeat_seconds = 0

[api]
url = "{url}"
key = "gl_agent_test"

[tick]
seconds = 600
window_days = 7
""".strip() + "\n"
    p = tmp_path / "logicd.toml"
    p.write_text(body, encoding="utf-8")
    return p


def test_status_reports_not_paused(tmp_path: Path, capsys):
    cfg_path = _write_min_toml(tmp_path)
    rc = _status(cfg_path)
    assert rc == EXIT_OK
    assert "not paused" in capsys.readouterr().out


def test_status_reports_paused(tmp_path: Path, capsys):
    cfg_path = _write_min_toml(tmp_path)
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "paused.json").write_text(json.dumps({
        "reason": "key_revoked", "status": 401, "key_last4": "test",
        "endpoint_id": "HP_ENVY", "ts": "2026-05-20T00:00:00Z",
    }), encoding="utf-8")
    rc = _status(cfg_path)
    assert rc == EXIT_AUTH_FATAL
    out = capsys.readouterr().out
    assert "PAUSED" in out
    assert "key_last4:   test" in out


def test_run_refuses_to_start_when_paused(tmp_path: Path, capsys):
    cfg_path = _write_min_toml(tmp_path)
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "paused.json").write_text("{}", encoding="utf-8")
    rc = _run(cfg_path)
    assert rc == EXIT_AUTH_FATAL
    assert "PAUSED" in capsys.readouterr().err
