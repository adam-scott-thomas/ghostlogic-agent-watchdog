"""Filesystem watcher + orchestrator. Wires adapters → queue → batcher → client.

Delivery invariant: an event's byte range in the source file is never marked
consumed (via set_offset) until the batch it belongs to has been durably
handled — either shipped to the server or written to the dead-letter queue.
If flush raises, events go back into the queue for retry and offsets do not
advance. This costs bandwidth on retry (server dedupes by deterministic
batch_id) but never loses data."""
from __future__ import annotations
import asyncio
import glob
import gzip
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from watchdog.events import FileSystemEventHandler, FileModifiedEvent, FileCreatedEvent
from watchdog.observers import Observer

from fnmatch import fnmatch

from .adapters import ADAPTERS, Adapter
from .adapters.base import HOSTNAME
from .audit import AuditLog
from .batch import BatchQueue, batch_id, next_flush_delay, slice_events
from .client import IngestClient, KeyRevokedOrUnauthorized
from .config import Config, WatchEntry
from .redact import Redactor
from .state import StateDB


def pause_file_path(state_dir: Path) -> Path:
    """Location of the auth-fatal pause sentinel (F-WD-010). Single source
    of truth so `logicd run`, `logicd status`, and `logicd enroll` agree."""
    return Path(state_dir) / "paused.json"


def _read_dead_letter(path: Path) -> bytes:
    """Read a dead-letter file, transparently decompressing gzip. Detection is
    by magic bytes (0x1f 0x8b), not extension, so both legacy raw `.json` and
    new `.json.gz` files replay correctly even if a name is misleading."""
    raw = path.read_bytes()
    if raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw)
    return raw


class _FileEventHandler(FileSystemEventHandler):
    def __init__(self, loop: asyncio.AbstractEventLoop, notify):
        self._loop = loop
        self._notify = notify

    def _kick(self, path: str) -> None:
        self._loop.call_soon_threadsafe(self._notify, path)

    def on_modified(self, event):
        if isinstance(event, FileModifiedEvent) and not event.is_directory:
            self._kick(event.src_path)

    def on_created(self, event):
        if isinstance(event, FileCreatedEvent) and not event.is_directory:
            self._kick(event.src_path)


class Forwarder:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.state = StateDB(cfg.state_dir / "offsets.db")
        self.audit = AuditLog(cfg.audit_log)
        self.queue = BatchQueue()
        self._pending_files: set[str] = set()
        self._stop = asyncio.Event()
        self._adapters: dict[str, Adapter] = {}
        self._redactor = Redactor(cfg.privacy.effective_redact_patterns)
        # hook_spool durability: event_id -> source spool file. For the
        # one-event-per-file hook spool the file's presence (not a byte offset)
        # is the not-yet-shipped token, so _commit_offsets consumes the file by
        # this map after a durable ship instead of advancing an offset.
        self._spool_paths: dict[str, Path] = {}
        # Pre-sealed dead-letter bodies awaiting re-ship. Each entry is
        # (body_dict, source_dl_file). Original batch_id is preserved so
        # server-side dedup works on replay.
        self._presealed: list[tuple[dict, Path]] = []
        # F-WD-010: auth-fatal pause state. When the server returns 401/403
        # the daemon must stop attempting flushes (not loop forever on a
        # dead key). The sentinel file persists the paused state across
        # restarts; only re-enrollment clears it.
        self._paused = False
        self._pause_file = pause_file_path(cfg.state_dir)

    def _adapter_for(self, watch: WatchEntry) -> Adapter:
        a = self._adapters.get(watch.adapter)
        if a is None:
            a = ADAPTERS[watch.adapter]()
            self._adapters[watch.adapter] = a
        return a

    def _expand(self, pattern: str) -> list[Path]:
        return [Path(p) for p in glob.glob(str(Path(pattern).expanduser()), recursive=True)]

    def _all_watched_paths(self) -> list[tuple[Path, WatchEntry]]:
        results: list[tuple[Path, WatchEntry]] = []
        for w in self.cfg.watches:
            for pat in w.paths:
                for p in self._expand(pat):
                    if p.is_file():
                        results.append((p, w))
        return results

    async def run(self) -> None:
        # F-WD-010: refuse to start if a prior run paused on a revoked key.
        # Resuming requires re-enrollment (which clears the sentinel).
        if self._pause_file.exists():
            self._paused = True
            self.audit.emit("startup_blocked_paused", {"sentinel": str(self._pause_file)})
            raise KeyRevokedOrUnauthorized(
                0, f"paused sentinel present ({self._pause_file}); re-enroll to resume"
            )
        self.audit.emit("startup", {
            "hostname": HOSTNAME, "api_url": self.cfg.api_url,
            "tick_seconds": self.cfg.tick_seconds, "window_days": self.cfg.window_days,
            "watch_count": len(self.cfg.watches),
        })

        loop = asyncio.get_running_loop()
        observer = Observer()
        handler = _FileEventHandler(loop, self._on_file_event)

        for watch in self.cfg.watches:
            for pat in watch.paths:
                root = Path(pat).expanduser()
                # Schedule observer on the first existing ancestor of the pattern
                while not root.exists() and root.parent != root:
                    root = root.parent
                if root.is_dir():
                    observer.schedule(handler, str(root), recursive=True)
        observer.start()

        dead_letter = self.cfg.state_dir / "dead_letter"
        try:
            async with IngestClient(
                api_url=self.cfg.api_url,
                api_key=self.cfg.api_key,
                audit=self.audit,
                dead_letter_dir=dead_letter,
                max_concurrent=self.cfg.max_concurrent_posts,
                endpoint_id=self.cfg.endpoint_id,
                compress=self.cfg.compress_uploads,
            ) as client:
                self._replay_dead_letter(dead_letter)
                # Prime: pick up anything already on disk past the saved offset
                for p, w in self._all_watched_paths():
                    self._pending_files.add(str(p))
                try:
                    await self._orchestrate(client)
                except KeyRevokedOrUnauthorized as exc:
                    # Hard pause. The bearer is wrong, revoked, or doesn't
                    # match the body's identity. Silently dead-lettering
                    # would let the queue grow forever; instead, audit-emit
                    # and propagate so __main__.main returns a non-zero exit
                    # code and the service runtime surfaces the failure.
                    self.audit.emit("daemon_paused_revoked_key", {
                        "status": exc.status, "reason": str(exc),
                    })
                    raise
        finally:
            observer.stop()
            observer.join(timeout=5.0)
            self.state.close()
            self.audit.emit("shutdown", {})

    def _on_file_event(self, path: str) -> None:
        self._pending_files.add(path)

    async def _orchestrate(self, client: IngestClient) -> None:
        # Heartbeat at startup so the dashboard sees the device immediately.
        # heartbeat_seconds=0 disables heartbeats entirely (tests, debugging).
        if self.cfg.heartbeat_seconds > 0:
            self._enqueue_heartbeat("startup")
        last_heartbeat = time.time()
        while not self._stop.is_set():
            self._drain_pending_files()
            if (
                self.cfg.heartbeat_seconds > 0
                and time.time() - last_heartbeat >= self.cfg.heartbeat_seconds
            ):
                self._enqueue_heartbeat("periodic")
                last_heartbeat = time.time()
            if self.queue.should_flush_now:
                await self._flush(client)
            delay = next_flush_delay(self.queue)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            # Always attempt a flush on each tick. Both phases (presealed and
            # live) are no-ops when their respective work queues are empty, so
            # this is cheap. Gating on self.queue.count would strand presealed
            # dead-letter bodies indefinitely when no fresh events are arriving.
            await self._flush(client)

    def _enqueue_heartbeat(self, kind: str) -> None:
        """Synthesize a `heartbeat` event so the dashboard sees liveness even
        when no transcripts are being written."""
        from . import CAPTURED_BY, CAPTURE_VERSION, EVENT_SCHEMA_VERSION
        from .adapters.base import OS_USER
        from .tick import tick_for_event_ns
        import uuid as _uuid
        now_ns = time.time_ns()
        evt = {
            "event_schema_version": EVENT_SCHEMA_VERSION,
            "event_type": "heartbeat",
            "event_id": str(_uuid.uuid4()),
            "subtype": kind,
            "tool_name": None,
            "tick_index": tick_for_event_ns(now_ns, self.cfg.tick_seconds),
            "captured_at_ns": now_ns,
            "captured_by": CAPTURED_BY,
            "capture_version": CAPTURE_VERSION,
            "hostname": HOSTNAME,
            "os_user": OS_USER,
            "source": "logicd",
            "source_version": CAPTURE_VERSION,
            "session_id": None,
            "file_path": "<heartbeat>",
            "line_number": 0,
            "byte_offset": 0,
            "byte_end": 0,
            "byte_length": 0,
            "hash_algorithm": "sha256",
            "sha256": "0" * 64,
            "ts_ns": now_ns,
            "payload": None,
        }
        self.queue.push(evt)

    def _drain_pending_files(self) -> None:
        """Tail each changed file and enqueue new events.

        Does NOT advance byte offsets here. Offsets move forward only after the
        events carrying those bytes have been durably handled by _flush()."""
        if not self._pending_files:
            return
        snapshot = list(self._pending_files)
        self._pending_files.clear()

        for raw_path in snapshot:
            p = Path(raw_path)
            if not p.exists() or not p.is_file():
                continue
            watch = self._watch_for_path(p, self.cfg.watches)
            if watch is None:
                continue
            if self._is_excluded(str(p)):
                continue
            adapter = self._adapter_for(watch)
            if watch.adapter == "hook_spool":
                # One-event-per-file spool. Skip already-archived files so a
                # moved-to-shipped/ entry never re-ingests. No byte-offset
                # tailing: load the finished event and record its source file
                # so _commit_offsets can consume it after a durable ship.
                if p.parent.name == "shipped":
                    continue
                for evt in adapter.tail_file(p, 0, 0, self.cfg.tick_seconds):
                    self._spool_paths[evt["event_id"]] = p
                    self._apply_privacy(evt)
                    self.queue.push(evt)
                continue
            byte_offset, line_number = self.state.get_offset(str(p))
            for evt in adapter.tail_file(p, byte_offset, line_number, self.cfg.tick_seconds):
                self._apply_privacy(evt)
                self.queue.push(evt)

    def _is_excluded(self, path: str) -> bool:
        norm = path.replace("\\", "/")
        for pat in self.cfg.privacy.exclude_paths:
            if fnmatch(norm, pat):
                return True
        return False

    def _apply_privacy(self, evt: dict) -> None:
        """Strip or redact payload in place per the privacy config.

        Hashes / offsets / line numbers stay — they're proof-of-existence.
        Payload is the only field that can carry secrets."""
        if not self.cfg.privacy.include_payload:
            evt["payload"] = None
            evt["_payload_stripped"] = True
            return
        payload = evt.get("payload")
        if payload is not None:
            evt["payload"] = self._redactor.redact_payload(payload)

    @staticmethod
    def _watch_for_path(p: Path, watches: Iterable[WatchEntry]) -> WatchEntry | None:
        s = str(p).replace("\\", "/")
        name = Path(s).name
        for w in watches:
            for pat in w.paths:
                expanded = str(Path(pat).expanduser()).replace("\\", "/")
                # cheap prefix match on the directory root...
                root = expanded.split("*")[0]
                # ...AND the filename must match the pattern's final segment.
                # F-WD-011 (2026-05-19): the prefix-only check let everything
                # under ~/.claude/projects/ through — MEMORY.md, tool-results/
                # *.txt, sessions-index.json. 76% of the May 9 buffer (1.16M
                # events) was non-jsonl noise. fnmatch on the tail restores the
                # `*.jsonl` gate without re-globbing the filesystem.
                tail = expanded.rsplit("/", 1)[-1]
                if s.startswith(root) and fnmatch(name, tail):
                    return w
        return None

    async def _flush(self, client: IngestClient) -> None:
        """Two-phase flush:

        Phase 1 — replay any pre-sealed dead-letter bodies, ONE POST per body,
          preserving the original batch_id. Successful re-ship archives the DL
          source file to dead_letter/replayed/ (never deleted — Blackbeard).
          Failures leave the file in place for the next flush attempt.

        Phase 2 — ship fresh live events. Unchanged from prior behavior:
          offsets commit on success; exceptions re-queue events intact."""
        # F-WD-010: once paused, attempt no further flushes of either kind.
        if self._paused:
            return
        await self._flush_presealed(client)
        await self._flush_live(client)

    def _enter_paused(self, exc: KeyRevokedOrUnauthorized) -> None:
        """F-WD-010: record auth-fatal pause. Emits a structured `key_revoked`
        audit event (status, last4 of the key, response excerpt) and writes a
        sentinel so `logicd status` can surface it and the next `logicd run`
        refuses to start until re-enrollment."""
        self._paused = True
        key_last4 = (self.cfg.api_key or "")[-4:]
        self.audit.emit("key_revoked", {
            "status": exc.status,
            "key_last4": key_last4,
            "endpoint_id": self.cfg.endpoint_id,
            "response_excerpt": str(exc)[:500],
        })
        try:
            self._pause_file.parent.mkdir(parents=True, exist_ok=True)
            self._pause_file.write_text(json.dumps({
                "reason": "key_revoked",
                "status": exc.status,
                "key_last4": key_last4,
                "endpoint_id": self.cfg.endpoint_id,
                "response_excerpt": str(exc)[:500],
                "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }, indent=2), encoding="utf-8")
        except Exception as e:
            self.audit.emit("pause_sentinel_write_failed", {
                "error": f"{type(e).__name__}: {e}",
            })

    async def _flush_presealed(self, client: IngestClient) -> None:
        if not self._presealed:
            return
        remaining: list[tuple[dict, Path]] = []
        items = self._presealed
        for i, (body, src_path) in enumerate(items):
            bid = body.get("batch_id", "")
            try:
                await client.ship_prepared(body)
            except KeyRevokedOrUnauthorized as exc:
                # F-WD-010: auth-fatal on the replay path. Keep this DL entry
                # and every one not yet processed, enter paused, propagate.
                self._presealed = remaining + items[i:]
                self._enter_paused(exc)
                raise
            except Exception as e:
                self.audit.emit("dead_letter_reship_failed", {
                    "batch_id": bid,
                    "source_file": str(src_path),
                    "error": f"{type(e).__name__}: {e}",
                })
                remaining.append((body, src_path))
                continue
            # Ship succeeded. Now try to archive. If the archive fails, we
            # KEEP the slot so the next flush can retry the archive. The
            # re-ship itself will be a server-side no-op on the same batch_id
            # (idempotent via deterministic id) — so retrying archive costs
            # one extra dedup hit per flush until it succeeds, no data dup.
            if not self._archive_replayed(src_path, bid):
                remaining.append((body, src_path))
        self._presealed = remaining

    def _archive_replayed(self, src_path: Path, bid: str) -> bool:
        """Move a successfully re-shipped DL file to dead_letter/replayed/.

        Returns True on success, False if archive failed. Caller keeps the
        in-memory slot on False so the next flush retries."""
        replayed_dir = src_path.parent / "replayed"
        try:
            replayed_dir.mkdir(exist_ok=True)
            dest = replayed_dir / src_path.name
            src_path.replace(dest)
            self.audit.emit("dead_letter_reshipped", {
                "batch_id": bid, "archived_to": str(dest),
            })
            return True
        except Exception as e:
            self.audit.emit("dead_letter_archive_failed", {
                "batch_id": bid, "source_file": str(src_path),
                "error": f"{type(e).__name__}: {e}",
            })
            return False

    async def _flush_live(self, client: IngestClient) -> None:
        events = self.queue.drain()
        if not events:
            return
        # F-WD-012: slice into batches no larger than the event-count and
        # byte-size caps. Each slice ships as its own POST with its own
        # deterministic batch_id; offsets commit per shipped slice so a
        # mid-run failure still persists everything that landed.
        batches = slice_events(events)
        shipped = 0
        try:
            for batch in batches:
                await client.ship(batch, hostname=HOSTNAME)
                self._commit_offsets(batch)
                shipped += 1
        except KeyRevokedOrUnauthorized as exc:
            # F-WD-010: auth-fatal. Requeue the unshipped tail, enter the
            # paused state (sentinel + structured audit), and propagate so
            # the daemon exits non-zero instead of looping on a dead key.
            unshipped = [ev for b in batches[shipped:] for ev in b]
            self.queue.events = unshipped + self.queue.events
            for ev in unshipped:
                self.queue.bytes_accumulated += len(json.dumps(ev, separators=(",", ":")))
            self._enter_paused(exc)
            raise
        except Exception as e:
            # Only the unshipped tail is non-durable. Shipped slices already
            # advanced their offsets. Re-queue the remainder in order so
            # line_number / offset invariants hold.
            unshipped = [ev for b in batches[shipped:] for ev in b]
            self.audit.emit("flush_failed", {
                "error": f"{type(e).__name__}: {e}",
                "event_count": len(unshipped),
                "shipped_batches": shipped,
                "total_batches": len(batches),
            })
            self.queue.events = unshipped + self.queue.events
            for ev in unshipped:
                self.queue.bytes_accumulated += len(json.dumps(ev, separators=(",", ":")))

    def _commit_offsets(self, events: list[dict]) -> None:
        """Advance per-file offset + line_number to the highest durable event.

        hook_spool events have no byte offset to advance: the spool file's
        presence is the not-yet-shipped token (F-WD durability), so a hook event
        is consumed by archiving its source file to hook-spool/shipped/ after the
        batch durably ships. Everything else (file-tailer events, heartbeats)
        advances a StateDB offset as before."""
        per_file: dict[str, tuple[int, int, str]] = {}
        for ev in events:
            eid = ev.get("event_id")
            if eid in self._spool_paths:
                self._consume_spool_file(eid)
                continue
            path = ev["file_path"]
            be = ev["byte_end"]
            ln = ev["line_number"]
            sha = ev["sha256"]
            current = per_file.get(path)
            if current is None or be > current[0]:
                per_file[path] = (be, ln, sha)
        now = time.time_ns()
        for path, (be, ln, sha) in per_file.items():
            self.state.set_offset(path, be, ln, sha, now)

    def _consume_spool_file(self, event_id: str) -> None:
        """Archive a durably-shipped hook spool file to hook-spool/shipped/.

        Blackbeard: archive, never delete (mirrors _archive_replayed). Removal
        happens only here, after the batch shipped, so a crash before this point
        leaves the file in place to be re-read and re-shipped on restart (the same
        event_id yields the same batch_id, which the server dedups). An archive
        failure is non-fatal: the file stays in the spool and re-ships next run."""
        p = self._spool_paths.pop(event_id, None)
        if p is None:
            return
        try:
            if not p.exists():
                return
            shipped = p.parent / "shipped"
            shipped.mkdir(exist_ok=True)
            p.replace(shipped / p.name)
            self.audit.emit("hook_spool_shipped", {
                "event_id": event_id, "archived_to": str(shipped / p.name),
            })
        except OSError as e:
            self.audit.emit("hook_spool_archive_failed", {
                "event_id": event_id, "source_file": str(p),
                "error": f"{type(e).__name__}: {e}",
            })

    def _explode_oversized_dead_letters(self, dead_letter_dir: Path) -> None:
        """Split any parked dead-letter body that exceeds the per-batch caps
        into several smaller dead-letter files, so replay can actually drain it.

        A body larger than the server's request limit 413s on every replay
        forever — the May 9/19 doom loop. The live path already slices via
        slice_events (F-WD-012), but bodies parked *before* that fix, or any
        single oversized batch, still need splitting here on the replay path.

        Each sub-batch gets a fresh deterministic batch_id (sha256 of its own
        event_ids). Safe precisely because an oversized body never ingested
        server-side (it only ever 413'd), so there is no partial dedup state to
        preserve. The original file is archived to replayed/, never deleted
        (Blackbeard). Audit ref: F-WD-014."""
        files = sorted(
            [*dead_letter_dir.glob("*.json"), *dead_letter_dir.glob("*.json.gz")],
            key=lambda p: p.name,
        )
        for f in files:
            if f.parent.name == "replayed":
                continue
            try:
                data = json.loads(_read_dead_letter(f))
            except Exception:
                continue  # malformed; the main load loop logs it
            body = data.get("body", {})
            events = body.get("events")
            if not isinstance(events, list) or len(events) <= 1:
                continue
            sub_batches = slice_events(events)
            if len(sub_batches) <= 1:
                continue  # already within caps
            reason = f"{data.get('reason', 'retries_exhausted')}+resplit"
            for sb in sub_batches:
                sub_body = dict(body)
                sub_body["events"] = sb
                sub_body["batch_id"] = batch_id(sb)
                dest = dead_letter_dir / f"{int(time.time_ns())}_{sub_body['batch_id'][:12]}.json.gz"
                raw = json.dumps({"reason": reason, "body": sub_body}).encode()
                with gzip.open(dest, "wb") as fh:
                    fh.write(raw)
            self._archive_replayed(f, body.get("batch_id", ""))
            self.audit.emit("dead_letter_resplit", {
                "source_file": str(f),
                "original_batch_id": body.get("batch_id", ""),
                "sub_batch_count": len(sub_batches),
                "event_count": len(events),
            })

    def _replay_dead_letter(self, dead_letter_dir: Path) -> None:
        """On startup, load dead-lettered batches as pre-sealed bodies.

        Each DL file becomes exactly ONE pre-sealed (body, source_path) entry.
        The original batch_id is preserved; no merging with live events; no
        re-hashing. Server-side dedup works because the batch_id we POST on
        replay is the same one the server may have already partially seen.

        Files already moved to dead_letter/replayed/ by a prior successful
        re-ship are NOT picked up again (they're in a sibling directory that
        this glob doesn't touch)."""
        if not dead_letter_dir.exists():
            return
        # Pre-pass: split any oversized parked body so it can actually drain
        # (F-WD-014). Must run before the load loop below.
        self._explode_oversized_dead_letters(dead_letter_dir)
        loaded = 0
        # Match both legacy raw `.json` and gzipped `.json.gz` files. The two
        # globs don't overlap (`*.json` won't match a `.json.gz` name); sorting
        # by name preserves the `{ns}_` chronological ordering across both.
        files = sorted(
            [*dead_letter_dir.glob("*.json"), *dead_letter_dir.glob("*.json.gz")],
            key=lambda p: p.name,
        )
        for f in files:
            if f.parent.name == "replayed":
                continue  # defensive; glob above shouldn't hit it
            try:
                data = json.loads(_read_dead_letter(f))
                body = data.get("body", {})
                if not isinstance(body.get("events"), list) or not body.get("batch_id"):
                    self.audit.emit("dead_letter_replay_error", {
                        "file": str(f), "error": "malformed body (missing events or batch_id)",
                    })
                    continue
                self._presealed.append((body, f))
                loaded += 1
            except Exception as e:
                self.audit.emit("dead_letter_replay_error", {
                    "file": str(f), "error": f"{type(e).__name__}: {e}",
                })
        if loaded:
            self.audit.emit("dead_letter_loaded_for_replay", {
                "file_count": loaded,
                "total_events": sum(len(b.get("events", [])) for b, _ in self._presealed),
            })

    def request_stop(self) -> None:
        self._stop.set()
