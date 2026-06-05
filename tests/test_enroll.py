"""`logicd enroll` writes a working config from the server's response."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from logicd.enroll import EnrollmentLocalPreflightError, _write_enrolled_config, run_enroll


def test_write_enrolled_config_creates_v1_layout(tmp_path: Path):
    cfg_path = _write_enrolled_config(
        data_dir=tmp_path / "GhostLogic",
        agent_name="logicd",
        api_url="https://api.test.local",
        api_key="gl_agent_pretend_test_key",
        endpoint_id="ep-123",
    )
    import tomllib
    raw = tomllib.loads(cfg_path.read_text())
    assert raw["api"]["url"] == "https://api.test.local"
    assert raw["api"]["key"] == "gl_agent_pretend_test_key"
    assert raw["api"]["endpoint_id"] == "ep-123"
    assert raw["privacy"]["include_payload"] is False
    names = [w["name"] for w in raw["watch"]]
    # Hook-primary for Claude: the hook_spool watch ships plugin-captured events;
    # the claude_code file-tailer is commented out by default to avoid double-capture.
    assert "claude-code-hook" in names
    hook_watch = next(w for w in raw["watch"] if w["name"] == "claude-code-hook")
    assert hook_watch["adapter"] == "hook_spool"
    assert hook_watch["paths"][0].endswith("/hook-spool/*.json")  # F-WD-011 glob
    assert "codex-cli" in names
    assert "claude-code" not in names  # active file-tailer disabled by default
    assert raw["heartbeat_seconds"] == 60


def test_run_enroll_rejects_malformed_token(capsys):
    rc = run_enroll([
        "--token", "not_an_enroll_token",
        "--api-url", "http://test.invalid",
    ])
    assert rc == 2
    err = capsys.readouterr().err
    assert "gle_" in err


def test_run_enroll_accepts_gle_token(tmp_path: Path):
    """The server issues gle_ tokens; enroll must not reject them at the
    prefix check (regression: it required gl_enroll_ and rejected gle_,
    which broke the 2026-05-20 cutover)."""
    fake_response = {
        "api_key": "gl_agent_xxxxxxxxxxxxxxxxxxxxxxxxxxx",
        "key_prefix": "gl_agent_xxx",
        "endpoint_id": "ca32dd10-d8de-4624-8e19-115027310dba",
        "endpoint_name": "TestBox", "agent_id": "logicd",
        "allowed_event_types": ["tool_event", "heartbeat"],
        "api_url": "https://api.test.local",
    }
    with patch("logicd.enroll._http_post", side_effect=lambda *a, **k: (200, fake_response)), \
         patch("logicd.enroll.lock_acls", return_value=(True, "mocked")):
        rc = run_enroll([
            "--token", "gle_RzxLOLL-zjJqDQPXC6NBQk0loVS11WMZnpV3zHMBvPM",
            "--api-url", "https://api.test.local",
            "--data-dir", str(tmp_path),
            "--endpoint-name", "TestBox",
        ])
    assert rc == 0


def test_run_enroll_writes_config_on_success(tmp_path: Path, capsys):
    fake_response = {
        "api_key": "gl_agent_xxxxxxxxxxxxxxxxxxxxxxxxxxx",
        "key_id": "kid-1",
        "key_prefix": "gl_agent_xxx",
        "endpoint_id": "ep-1",
        "endpoint_name": "TestBox",
        "agent_id": "logicd",
        "allowed_event_types": ["tool_event", "heartbeat"],
        "api_url": "https://api.test.local",
    }

    def fake_post(url, body, **kwargs):
        assert url.endswith("/api/v1/enroll")
        assert body["enrollment_token"].startswith("gl_enroll_")
        assert "endpoint_id" not in body  # F-WD-020: client never asserts identity
        assert body["endpoint_name"] == "TestBox"
        assert body["agent_id"] == "logicd"
        assert "tool_event" in body["requested_event_types"]
        return 200, fake_response

    # keyring write succeeds -> NO key literal in the TOML (keyring-only).
    with patch("logicd.enroll._http_post", side_effect=fake_post), \
         patch("logicd.config.write_api_key", return_value=True), \
         patch("logicd.enroll.lock_acls",
               return_value=(True, "mocked: acl-lock-skipped-in-tests")):
        rc = run_enroll([
            "--token", "gl_enroll_pretend_long_string_for_test",
            "--api-url", "https://api.test.local",
            "--data-dir", str(tmp_path),
            "--endpoint-name", "TestBox",
        ])
    assert rc == 0

    cfg_path = tmp_path / "agents" / "logicd.toml"
    assert cfg_path.exists()
    import tomllib
    raw = tomllib.loads(cfg_path.read_text())
    assert raw["api"]["key"] == ""  # keyring-only; no plaintext fallback
    assert raw["api"]["endpoint_id"] == "ep-1"
    out = capsys.readouterr().out
    assert fake_response["api_key"] not in out


def test_run_enroll_keeps_toml_key_when_keyring_unavailable(tmp_path: Path):
    """If the keyring backend is unavailable, the TOML literal is the
    authoritative fallback and MUST be written."""
    fake_response = {
        "api_key": "gl_agent_fallback_key_xxxxxxxxxxxx",
        "key_prefix": "gl_agent_xxx", "endpoint_id": "ep-2",
        "endpoint_name": "TestBox", "agent_id": "logicd",
        "allowed_event_types": ["tool_event"], "api_url": "https://api.test.local",
    }
    with patch("logicd.enroll._http_post", side_effect=lambda *a, **k: (200, fake_response)), \
         patch("logicd.config.write_api_key", return_value=False), \
         patch("logicd.enroll.lock_acls", return_value=(True, "mocked")):
        rc = run_enroll([
            "--token", "gle_pretend_long_string_for_test_xx",
            "--api-url", "https://api.test.local",
            "--data-dir", str(tmp_path),
        ])
    assert rc == 0
    import tomllib
    raw = tomllib.loads((tmp_path / "agents" / "logicd.toml").read_text())
    assert raw["api"]["key"] == fake_response["api_key"]


def test_run_enroll_preflights_programdata_before_http(capsys):
    calls = []

    def fake_post(url, body, **kwargs):
        calls.append((url, body))
        return 200, {}

    with patch("logicd.enroll.sys.platform", "win32"), \
         patch("logicd.enroll.default_data_dir", return_value=Path(r"C:\ProgramData\GhostLogic")), \
         patch("logicd.enroll.is_windows_admin", return_value=True), \
         patch("logicd.enroll._preflight_config_write",
               side_effect=EnrollmentLocalPreflightError("access denied")), \
         patch("logicd.enroll._http_post", side_effect=fake_post):
        rc = run_enroll([
            "--token", "gl_enroll_pretend_long_string_for_test",
            "--api-url", "https://api.test.local",
            "--endpoint-name", "TestBox",
        ])

    assert rc == 5
    assert calls == []
    assert "Administrator PowerShell is required to enroll this machine" in capsys.readouterr().err


def test_run_enroll_non_admin_programdata_fails_before_preflight_or_http(capsys):
    calls = []

    with patch("logicd.enroll.sys.platform", "win32"), \
         patch("logicd.enroll.default_data_dir", return_value=Path(r"C:\ProgramData\GhostLogic")), \
         patch("logicd.enroll.is_windows_admin", return_value=False), \
         patch("logicd.enroll._preflight_config_write", side_effect=AssertionError("preflight")), \
         patch("logicd.enroll._http_post", side_effect=AssertionError("http")):
        rc = run_enroll([
            "--token", "gl_enroll_pretend_long_string_for_test",
            "--api-url", "https://api.test.local",
            "--endpoint-name", "TestBox",
        ])

    assert rc == 5
    assert calls == []
    assert "Administrator PowerShell is required to enroll this machine" in capsys.readouterr().err


def test_run_enroll_uses_server_endpoint_id_not_hostname(tmp_path: Path):
    """F-WD-020: client sends NO endpoint_id; the server-issued UUID is what
    lands in the TOML, verbatim."""
    server_uuid = "ca32dd10-d8de-4624-8e19-115027310dba"
    fake_response = {
        "api_key": "gl_agent_xxxxxxxxxxxxxxxxxxxxxxxxxxx",
        "key_prefix": "gl_agent_xxx",
        "endpoint_id": server_uuid,
        "endpoint_name": "TestBox",
        "agent_id": "logicd",
        "allowed_event_types": ["tool_event", "heartbeat"],
        "api_url": "https://api.test.local",
    }
    seen = {}

    def fake_post(url, body, **kwargs):
        seen.update(body)
        return 200, fake_response

    with patch("logicd.enroll._http_post", side_effect=fake_post), \
         patch("logicd.enroll.lock_acls",
               return_value=(True, "mocked: acl-lock-skipped-in-tests")):
        rc = run_enroll([
            "--token", "gl_enroll_pretend_long_string_for_test",
            "--api-url", "https://api.test.local",
            "--data-dir", str(tmp_path),
            "--endpoint-name", "TestBox",
        ])

    assert rc == 0
    assert "endpoint_id" not in seen  # client asserts no identity
    import tomllib
    raw = tomllib.loads((tmp_path / "agents" / "logicd.toml").read_text())
    assert raw["api"]["endpoint_id"] == server_uuid


def test_run_enroll_refuses_when_server_omits_endpoint_id(tmp_path: Path, capsys):
    """F-WD-020: no hostname fallback — refuse if the server returns none."""
    fake_response = {
        "api_key": "gl_agent_xxxxxxxxxxxxxxxxxxxxxxxxxxx",
        "key_prefix": "gl_agent_xxx",
        "endpoint_name": "TestBox", "agent_id": "logicd",
        "allowed_event_types": ["tool_event"], "api_url": "https://api.test.local",
    }
    with patch("logicd.enroll._http_post", side_effect=lambda *a, **k: (200, fake_response)):
        rc = run_enroll([
            "--token", "gl_enroll_pretend_long_string_for_test",
            "--api-url", "https://api.test.local",
            "--data-dir", str(tmp_path),
        ])
    assert rc == 3
    assert "F-WD-020" in capsys.readouterr().err


def test_run_enroll_returns_3_on_server_error(tmp_path: Path, capsys):
    def fake_post(url, body, **kwargs):
        return 401, {"detail": "token already used"}
    with patch("logicd.enroll._http_post", side_effect=fake_post):
        rc = run_enroll([
            "--token", "gl_enroll_some_used_token_xxxxxxx",
            "--api-url", "https://api.test.local",
            "--data-dir", str(tmp_path),
        ])
    assert rc == 3
    assert "token already used" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="chmod 600 is Unix-only")
def test_enrolled_config_is_acl_locked_unix(tmp_path: Path):
    fake_response = {
        "plaintext_key": "gl_agent_xxxxxxxxxxxxxxxxxxxxxxxxxxx",
        "key_id": "k", "key_prefix": "gl_agent_xxx",
        "endpoint_id": "ep", "endpoint_name": "X", "agent_id": "logicd",
        "allowed_event_types": ["tool_event"],
        "api_url": "http://test",
    }
    with patch("logicd.enroll._http_post",
               side_effect=lambda *a, **k: (201, fake_response)):
        run_enroll([
            "--token", "gl_enroll_test_test_test_xxxxxxx",
            "--api-url", "http://test",
            "--data-dir", str(tmp_path),
        ])
    cfg_path = tmp_path / "agents" / "logicd.toml"
    mode = cfg_path.stat().st_mode & 0o777
    assert mode == 0o600
