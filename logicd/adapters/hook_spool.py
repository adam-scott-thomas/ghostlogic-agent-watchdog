"""hook_spool adapter. Reads the Claude Code plugin's one-event-per-file spool.

Unlike the file-tailing adapters (claude_code, codex), the hook spool is NOT a
growing append log. The claude-agent-watchdog plugin's `gl-capture` hook already
builds a complete canonical event via `make_event` and writes it as one atomic
JSON file `<state_dir>/hook-spool/<ns>_<event_id>.json`. So this adapter does the
minimal thing: read the whole file and yield the event verbatim.

It MUST NOT call `make_event` again -- that would mint a new `event_id` and break
the sha256 / batch_id linkage the capture hook already established. The byte-offset
arguments are ignored: one file is one finished event, and the durability model is
delete-after-durable-ship (the file's presence is the not-yet-shipped token), not
offset advance. See the plugin's docs/CONTRACTS.md Section 4 and the Forwarder
`hook_spool` branches in watcher.py.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Iterator

from .base import Adapter


class HookSpoolAdapter(Adapter):
    name = "hook_spool"

    def tail_file(
        self,
        file_path: Path,
        start_offset: int,
        start_line_number: int,
        tick_seconds: int,
    ) -> Iterator[dict]:
        """Yield the single complete canonical event stored in this spool file.

        Read-only (Adapter contract): never mutates the source. A whitespace-only
        or unparseable file yields nothing rather than raising, so one corrupt
        spool entry never stalls the drain.
        """
        try:
            raw = file_path.read_bytes()
        except OSError:
            return
        if not raw.strip():
            return
        try:
            evt = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return
        if isinstance(evt, dict) and evt.get("event_id"):
            yield evt
