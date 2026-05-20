"""P2a (2026-05-20): event-builder produces correct event_type, source,
subtype, and tool_name from real transcript line shapes, and preserves
every forensic anchor."""
from __future__ import annotations
import json
from pathlib import Path

from logicd import EVENT_SCHEMA_VERSION
from logicd.adapters.claude_code import ClaudeCodeAdapter
from logicd.adapters.codex import CodexAdapter


ANCHORS = {
    "byte_offset", "byte_end", "byte_length", "line_number",
    "sha256", "file_path", "session_id",
}


def _write(path: Path, lines: list[dict | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for ln in lines:
            f.write((ln if isinstance(ln, str) else json.dumps(ln)) + "\n")


# ------------------------------------------------------------------
# Claude Code
# ------------------------------------------------------------------

SESSION = "0e917620-63fd-4b21-b6dd-52dd3d7284e8"


def _claude_events(tmp_path: Path) -> list[dict]:
    p = tmp_path / "D--lost-marbles" / f"{SESSION}.jsonl"
    _write(p, [
        {"type": "user", "message": {"role": "user", "content": "hi"},
         "timestamp": "2026-05-20T00:00:00Z", "uuid": "u1"},
        {"type": "assistant", "message": {"role": "assistant",
            "content": [{"type": "text", "text": "hello"}]},
         "timestamp": "2026-05-20T00:00:01Z", "uuid": "a1"},
        {"type": "assistant", "message": {"role": "assistant",
            "content": [{"type": "tool_use", "name": "Edit", "id": "t1",
                         "input": {"file_path": "x"}}]},
         "timestamp": "2026-05-20T00:00:02Z", "uuid": "a2"},
        {"type": "assistant", "message": {"role": "assistant",
            "content": [{"type": "tool_use", "name": "Bash", "id": "t2",
                         "input": {"command": "ls"}}]},
         "timestamp": "2026-05-20T00:00:03Z", "uuid": "a3"},
        {"type": "user", "message": {"role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
         "timestamp": "2026-05-20T00:00:04Z", "uuid": "u2"},
        {"type": "summary", "summary": "did things", "leafUuid": "z"},
        {"type": "progress", "data": {"x": 1}, "timestamp": "2026-05-20T00:00:05Z"},
        "this is not json {",
    ])
    return list(ClaudeCodeAdapter().tail_file(p, 0, 0, 600))


def test_claude_event_type_and_source(tmp_path: Path):
    evts = _claude_events(tmp_path)
    assert len(evts) == 8
    for e in evts:
        assert e["event_type"] == "tool_event"
        assert e["source"] == "claude-code"
        assert e["event_schema_version"] == EVENT_SCHEMA_VERSION == "1.1"


def test_claude_subtype_is_raw_line_type(tmp_path: Path):
    evts = _claude_events(tmp_path)
    subtypes = [e["subtype"] for e in evts]
    assert subtypes == [
        "user", "assistant", "assistant", "assistant",
        "user", "summary", "progress", "parse_error",
    ]


def test_claude_tool_name_extracted_for_tool_use(tmp_path: Path):
    evts = _claude_events(tmp_path)
    tool_names = [e["tool_name"] for e in evts]
    assert tool_names == [None, None, "Edit", "Bash", None, None, None, None]


def test_claude_forensic_anchors_and_scoping(tmp_path: Path):
    evts = _claude_events(tmp_path)
    for e in evts:
        assert ANCHORS <= set(e.keys())
        assert e["project_slug"] == "D--lost-marbles"
        assert e["session_id"] == SESSION
        assert isinstance(e["sha256"], str) and len(e["sha256"]) == 64
    # byte offsets strictly advance
    assert evts[0]["byte_offset"] == 0
    assert all(e["byte_end"] > e["byte_offset"] for e in evts)


# ------------------------------------------------------------------
# Codex sessions (rollout)
# ------------------------------------------------------------------

def test_codex_rollout_subtypes_and_source(tmp_path: Path):
    name = "rollout-2026-05-20T00-00-00-12345678-1234-1234-1234-123456789abc.jsonl"
    p = tmp_path / "sessions" / "2026" / "05" / "20" / name
    _write(p, [
        {"timestamp": "2026-05-20T00:00:00Z", "type": "session_meta",
         "payload": {"cli_version": "1.2.3", "id": "sess-abc"}},
        {"timestamp": "2026-05-20T00:00:01Z", "type": "function_call",
         "payload": {"name": "shell"}},
        {"timestamp": "2026-05-20T00:00:02Z", "type": "function_call_output",
         "payload": {"output": "..."}},
        {"timestamp": "2026-05-20T00:00:03Z", "type": "message",
         "payload": {"role": "assistant"}},
    ])
    evts = list(CodexAdapter().tail_file(p, 0, 0, 600))
    assert [e["subtype"] for e in evts] == [
        "session_meta", "function_call", "function_call_output", "message",
    ]
    assert all(e["source"] == "codex-cli" for e in evts)
    assert all(e["event_type"] == "tool_event" for e in evts)
    assert evts[0]["source_version"] == "codex-tui/1.2.3"


def test_codex_history_subtype_is_command_history(tmp_path: Path):
    p = tmp_path / "history.jsonl"
    _write(p, [
        {"session_id": "s1", "ts": 1779000000, "text": "ls -la"},
        {"session_id": "s1", "ts": 1779000001, "text": "git status"},
    ])
    evts = list(CodexAdapter().tail_file(p, 0, 0, 600))
    assert len(evts) == 2
    assert all(e["subtype"] == "command_history" for e in evts)
    assert all(e["source"] == "codex-cli" for e in evts)


# ------------------------------------------------------------------
# Privacy: subtype + tool_name survive private mode
# ------------------------------------------------------------------

def test_subtype_and_tool_name_ship_in_private_mode(tmp_path: Path):
    from logicd.config import Config, PrivacyConfig
    from logicd.watcher import Forwarder

    cfg = Config(
        api_url="https://test.invalid", api_key="gl_agent_test",
        state_dir=tmp_path / "state", audit_log=tmp_path / "audit.log",
        tick_seconds=600, window_days=7, max_concurrent_posts=1,
        watches=(), privacy=PrivacyConfig(include_payload=False),
        heartbeat_seconds=0,
    )
    fwd = Forwarder(cfg)
    e = {"event_id": "e1", "subtype": "assistant", "tool_name": "Edit",
         "payload": {"role": "assistant", "content": "secret"}}
    fwd._apply_privacy(e)
    assert e["payload"] is None            # content stripped
    assert e["subtype"] == "assistant"     # category survives
    assert e["tool_name"] == "Edit"        # tool survives
    fwd.state.close()
