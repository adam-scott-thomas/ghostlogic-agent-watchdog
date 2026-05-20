"""F-WD-020 (2026-05-20): config-load refuses a non-UUID endpoint_id.

A hostname-as-endpoint_id (e.g. "HP_ENVY") means enrollment didn't persist
the server-issued identity. Unlike F-WD-019 there is no override flag — it
is always a bug. Empty endpoint_id stays allowed (legacy hostname-on-wire)."""
from __future__ import annotations
from pathlib import Path

import pytest

from logicd.config import Config, InvalidEndpointIdError


def _write_config(tmp_path: Path, *, endpoint_id: str | None) -> Path:
    state = tmp_path / "state"
    eid_line = f'endpoint_id = "{endpoint_id}"\n' if endpoint_id is not None else ""
    body = f"""
state_dir = {str(state).replace(chr(92), '/')!r}
audit_log = {str(tmp_path / 'audit.log').replace(chr(92), '/')!r}
heartbeat_seconds = 0

[api]
url = "https://api.ghostlogic.tech"
key = "gl_agent_testkey0001"
{eid_line}
[tick]
seconds = 600
window_days = 7

[[watch]]
name = "claude-code"
adapter = "claude_code"
paths = ["~/.claude/projects/*/*.jsonl"]
""".strip() + "\n"
    p = tmp_path / "logicd.toml"
    p.write_text(body, encoding="utf-8")
    return p


def test_uuid_endpoint_id_loads_clean(tmp_path: Path):
    cfg = Config.load(_write_config(tmp_path, endpoint_id="ca32dd10-d8de-4624-8e19-115027310dba"))
    assert cfg.endpoint_id == "ca32dd10-d8de-4624-8e19-115027310dba"


def test_hostname_endpoint_id_refused(tmp_path: Path):
    with pytest.raises(InvalidEndpointIdError) as excinfo:
        Config.load(_write_config(tmp_path, endpoint_id="HP_ENVY"))
    assert "F-WD-020" in str(excinfo.value)


def test_hostname_with_slash_suffix_refused(tmp_path: Path):
    with pytest.raises(InvalidEndpointIdError):
        Config.load(_write_config(tmp_path, endpoint_id="HP_Envy/logicd"))


def test_empty_endpoint_id_allowed_legacy(tmp_path: Path):
    cfg = Config.load(_write_config(tmp_path, endpoint_id=""))
    assert cfg.endpoint_id == ""


def test_absent_endpoint_id_allowed(tmp_path: Path):
    cfg = Config.load(_write_config(tmp_path, endpoint_id=None))
    assert cfg.endpoint_id == ""
