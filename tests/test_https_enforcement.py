"""F-WD-019 (2026-05-19): config-load refuses non-HTTPS api.url.

A non-HTTPS endpoint sends the bearer token + every event payload in
cleartext. Config.load must fail loudly unless allow_insecure_url=true
(dev/staging escape hatch, which logs a WARN at every startup)."""
from __future__ import annotations
import logging
from pathlib import Path

import pytest

from logicd.config import Config, InsecureApiUrlError


def _write_config(tmp_path: Path, *, url: str, allow_insecure: bool | None = None) -> Path:
    state = tmp_path / "state"
    insecure_line = ""
    if allow_insecure is not None:
        insecure_line = f"allow_insecure_url = {'true' if allow_insecure else 'false'}\n"
    body = f"""
state_dir = {str(state).replace(chr(92), '/')!r}
audit_log = {str(tmp_path / 'audit.log').replace(chr(92), '/')!r}
heartbeat_seconds = 0

[api]
url = "{url}"
key = "gl_agent_testkey0001"
{insecure_line}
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


def test_http_url_refuses_to_start(tmp_path: Path):
    cfg_path = _write_config(tmp_path, url="http://api.ghostlogic.tech")
    with pytest.raises(InsecureApiUrlError) as excinfo:
        Config.load(cfg_path)
    assert "F-WD-019" in str(excinfo.value)


def test_http_url_with_optin_starts_with_warning(tmp_path: Path, caplog):
    cfg_path = _write_config(tmp_path, url="http://localhost:8000", allow_insecure=True)
    with caplog.at_level(logging.WARNING):
        cfg = Config.load(cfg_path)
    assert cfg.allow_insecure_url is True
    assert cfg.api_url == "http://localhost:8000"
    assert any("F-WD-019" in r.message for r in caplog.records), \
        "expected a WARN naming F-WD-019 when allow_insecure_url=true"


def test_https_url_starts_clean(tmp_path: Path, caplog):
    cfg_path = _write_config(tmp_path, url="https://api.ghostlogic.tech")
    with caplog.at_level(logging.WARNING):
        cfg = Config.load(cfg_path)
    assert cfg.api_url == "https://api.ghostlogic.tech"
    assert cfg.allow_insecure_url is False
    assert not any("F-WD-019" in r.message for r in caplog.records)
