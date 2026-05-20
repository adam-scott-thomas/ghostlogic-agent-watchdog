"""F-WD-011: _watch_for_path must match the filename glob (*.jsonl), not
just the directory prefix. Non-jsonl files in a watched tree are ignored."""
from __future__ import annotations
from pathlib import Path

from logicd.config import WatchEntry
from logicd.watcher import Forwarder


WATCHES = (
    WatchEntry(
        name="claude-code",
        adapter="claude_code",
        paths=("~/.claude/projects/*/*.jsonl",),
    ),
    WatchEntry(
        name="codex-cli",
        adapter="codex",
        paths=("~/.codex/sessions/**/*.jsonl", "~/.codex/history.jsonl"),
    ),
)


def _claude(rel: str) -> Path:
    return (Path("~/.claude/projects").expanduser() / rel)


def _codex(rel: str) -> Path:
    return (Path("~/.codex").expanduser() / rel)


def test_jsonl_under_claude_projects_is_matched():
    p = _claude("D--lost-marbles/0e917620.jsonl")
    w = Forwarder._watch_for_path(p, WATCHES)
    assert w is not None and w.name == "claude-code"


def test_memory_md_is_not_matched():
    p = _claude("D--lost-marbles/memory/MEMORY.md")
    assert Forwarder._watch_for_path(p, WATCHES) is None


def test_tool_results_txt_is_not_matched():
    p = _claude("D--lost-marbles/tool-results/abc123.txt")
    assert Forwarder._watch_for_path(p, WATCHES) is None


def test_sessions_index_json_is_not_matched():
    p = _claude("D--lost-marbles/sessions-index.json")
    assert Forwarder._watch_for_path(p, WATCHES) is None


def test_codex_rollout_jsonl_is_matched():
    p = _codex("sessions/2026/05/20/rollout-x-uuid.jsonl")
    w = Forwarder._watch_for_path(p, WATCHES)
    assert w is not None and w.name == "codex-cli"


def test_codex_history_jsonl_exact_match():
    p = _codex("history.jsonl")
    w = Forwarder._watch_for_path(p, WATCHES)
    assert w is not None and w.name == "codex-cli"


def test_codex_non_jsonl_under_sessions_is_not_matched():
    p = _codex("sessions/2026/05/20/notes.txt")
    assert Forwarder._watch_for_path(p, WATCHES) is None
