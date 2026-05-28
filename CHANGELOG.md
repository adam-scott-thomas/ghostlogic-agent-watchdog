# Changelog

## 0.4.0 — 2026-05-28

### ⚠ BREAKING: batch_id format changes (server-side dedup discontinuity)

- **`logicd/batch.py` now derives `batch_id` via `ghostseal.compute_batch_id`**
  (spec §3.3, §8.3). The previous in-tree implementation appended `\n` after
  every id (N newlines for N ids); the spec form is `"\n".join(...)` with
  N-1 separators. **The same input set produces a different digest in
  0.3.x vs 0.4.0** — pin test: `sha256("a\nb\n") != sha256("a\nb")`.
- **Operational impact:** for a brief window during the 0.3 → 0.4 cutover,
  any in-flight retry that was queued by a 0.3 agent and replays under a
  0.4 agent will be treated as a *new* batch by the server. Dedup state
  from before the cutover does not carry over. New batches minted on
  0.4 dedup correctly going forward. Plan the cutover during a quiet
  window or accept a one-time burst of "duplicate" deliveries.
- **Wire format unchanged.** The 23-field event + envelope, headers, and
  endpoint contract are identical to 0.3.x. The only delta is the
  derived `batch_id` and the corresponding `Idempotency-Key`.
- Bumps dependency: `ghostseal>=1.0,<2.0`. logicd no longer re-derives
  canonical hashing in-tree.

### Input validation (inherited from ghostseal 1.0.0a1)

`compute_batch_id` now rejects empty-string event ids and event ids
containing any control character in U+0000-U+001F. Every shipping caller
uses UUIDs, so this is a strict no-op in practice — but the validation
closes a silent-corruption hole where a malformed id could collapse or
break the join boundary and let two distinct batches collide.

## Unreleased

### Durability
- **Oversized parked batches are split on replay** (`F-WD-014`). The live flush
  path already slices to the per-batch caps (F-WD-012), but a body parked
  *before* that fix — or any single oversized batch — would 413 on every replay
  forever (the May 9/19 doom loop). Replay now explodes any over-cap dead-letter
  body into ≤5 MB sub-batches with fresh deterministic batch_ids (safe: a 413'd
  body never ingested, so there's no dedup state to preserve) and archives the
  original to `replayed/` (never deleted, Blackbeard). This lets a stuck queue
  actually drain.
- **Optional gzip request compression** (`F-WD-015`, `[api] compress_uploads`,
  **default false**). When enabled, batches ship with `Content-Encoding: gzip`.
  Leave it OFF until the ingest server is deployed with gzip-request support —
  a gzipped POST to a server without it 422s every batch. Flip to true only
  after that deploy lands.
- **Dead-letter files are now gzipped at rest** (`.json.gz`). JSON batch bodies
  compress heavily, which matters when the queue backs up into the tens of
  thousands (see the 2026-05-19 backlog). Replay detects gzip by magic bytes,
  not extension, so **pre-existing raw `.json` files parked by older daemons
  still replay** — no migration needed and nothing in the existing queue is
  stranded. Audit ref: **F-WD-013**. NOTE: this is at-rest only; on-the-wire
  `Content-Encoding: gzip` is intentionally NOT enabled (the ingest server does
  not yet decode gzipped request bodies — that is the actual fix for the 413s
  and is tracked separately).

### Installer (productized)
- **Canonical scheduled task is now `\logicd`, run as the enrolling user** (logon
  trigger). One name, ever — never `\GitWitness`, `\logicd-watchdog`, or
  `\ghostlogic-agent`. (Run-as-user, not SYSTEM: a SYSTEM task cannot read the
  user's per-user keyring or `~/.claude` / `~/.codex` sessions — see F-WD-022.)
- **Dual-launcher detection (fail-closed).** The installer enumerates every
  scheduled task referencing the daemon (across all folders, elevated). If any
  non-canonical launcher exists, or more than one task references the daemon, it
  **refuses** with `DUAL_LAUNCHER_DETECTED`. The dual-launcher state that caused
  the incidents on **2026-05-09** and **2026-05-19** (a hand-rolled `\GitWitness`
  task running alongside the canonical `\logicd` task) is now actively
  detected and refused. See **F-WD-021**
  (`audits/AUDIT_2026-05-20_F-WD-021_dual_launcher.md`).
- **Migration:** existing installs with `\GitWitness` or any other task name must
  run the installer **once** with `--force-remove-existing` to migrate. The stray
  launcher is disabled, deleted, and audit-logged; only `\logicd` remains.
- **Idempotent.** Re-running on a healthy enrolled install upgrades the package,
  preserves `endpoint_id` + keyring key (no re-enroll unless `--reenroll`),
  re-validates the config, verifies/updates the task in place, and bounces the
  service. Never creates a second task.
- **Fail-closed config gates** (with rollback): refuse `http://` api.url
  (`ENROLL_RETURNED_HTTP_URL`), refuse non-UUID `endpoint_id`
  (`ENROLL_RETURNED_NON_UUID`, F-WD-020), and require the key in the OS keyring
  (TOML literal migrated out).
- **`logicd-installer` console script** (`logicd-installer install|uninstall`),
  plus `install.ps1 -Uninstall`. Uninstall preserves the keyring entry and
  `audit.log` (forensic record — Blackbeard).
- **Pre-install checks** (elevation, Python ≥3.11, API `/health` reachability,
  dual-launcher, token format) and a **30-second post-install health check**
  (single PID, working set < 500 MB, events flowing, no 401/403/413, not paused),
  both with structured exit codes. `--dry-run` prints intended actions and
  changes nothing.

### Daemon (P1a / P2a, prior PRs)
- F-WD-019: refuse non-HTTPS `api.url` at config load (`allow_insecure_url` dev
  escape hatch).
- F-WD-012: slice flush batches under 1000 events / 5 MiB.
- F-WD-011: restrict watch matching to the `*.jsonl` glob.
- F-WD-010: hard-pause on 401/403 (`logicd status`, pause sentinel, re-enroll to
  resume).
- F-WD-013: disclose exactly what private mode transmits.
- P2a: event-builder emits real `subtype` + `tool_name` (event schema 1.1).
- F-WD-020 (pending): client never asserts endpoint identity; reject non-UUID
  `endpoint_id` at config load.
