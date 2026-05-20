# GhostLogic Agent Watchdog

GhostLogic Agent Watchdog is the product surface for the `logicd` collection daemon. It monitors local AI-agent coding sessions, including Codex CLI and Claude Code, seals them in rolling 10-minute ticks, and ships tamper-evident work receipts to GhostLogic Blackbox over HTTPS.

`logicd` remains the internal package, module, CLI, and service-runtime name. User-facing docs and plugin metadata should refer to GhostLogic Agent Watchdog.

Repository: `ghostlogic-agent-watchdog`. Plugin manifest name: `ghostlogic-agent-watchdog`. The daemon command remains `logicd`.

## Scope

- **Sources:** Claude Code (`~/.claude/projects/**/*.jsonl`), Codex CLI (`~/.codex/sessions/**/*.jsonl`, `~/.codex/history.jsonl`).
- **Capture model:** tick-based. 10-minute ticks. Every event carries its `tick_index`; the server-side aggregator applies a 7-day rolling window as retention policy. The client does not enforce retention.
- **Transport:** `POST https://api.ghostlogic.tech/api/v1/ingest` with `Authorization: Bearer <key>`.
- **Runtime:** foreground Python process or a persistent platform launcher. On Windows, `logicd install` registers an ONSTART scheduled task named `logicd` that runs as SYSTEM. macOS/Linux still print platform service instructions. Read-only on source files. ACL-locked config.
- **Platforms:** Windows, macOS, Linux (all three).
- **Forensic posture:**
  - SHA-256 on every source line.
  - Deterministic `batch_id` (`sha256` of sorted event_ids) for idempotent retries and server dedupe.
  - Append-only hash-chained audit log (`audit.log`) of every forwarder activity.
  - Byte offsets advance only after a batch has been durably handled (shipped or dead-lettered). Process death before durability means the next run re-reads those bytes, so no data loss is expected.
  - Dead-lettered batches replay on startup with the original `batch_id` preserved.
  - Every event carries `line_number`, `byte_offset`, `byte_end`, `sha256`, source adapter, and `captured_at_ns` for pinpointable forensic mapping.

## Privacy — what is transmitted

> **Private mode: transcript content is NOT transmitted. File paths, session IDs, hostname, OS username, per-line SHA-256 fingerprints, event subtype, and tool names ARE transmitted.**

`include_payload = false` (the default, "private" mode) keeps the *content* of each transcript line on your machine. It does **not** mean nothing leaves the machine: the identity and topology fields above ship unconditionally so the server can prove an event existed without seeing its content. The transport is HTTPS-only — the daemon refuses to start against a non-`https://` endpoint unless `allow_insecure_url = true` is set for local dev/staging (F-WD-019).

Set `include_payload = true` to ship full transcript bodies (still scanned by the redaction patterns in `[privacy]`).

*(Event subtype and tool-name extraction land in P2a; named here so the disclosure does not lag the code.)*

## Windows Self-Serve Install

Run PowerShell as Administrator:

```powershell
python -m pip install --upgrade ghostlogic-agent-watchdog
logicd enroll --token gl_enroll_xxx --endpoint-name $env:COMPUTERNAME --agent-id logicd
logicd install
```

`logicd enroll` redeems the one-time `gl_enroll_...` token with `https://api.ghostlogic.tech/api/v1/enroll`, writes the scoped `gl_agent_*` key locally, and does not print the full key. `logicd install` uses the enrolled config and does not prompt for a raw API key.

### Default locations

| Platform | Config + state directory | ACL method | Service instructions |
|---|---|---|---|
| Windows | `%PROGRAMDATA%\GhostLogic\` | `icacls` - SYSTEM + Administrators | Scheduled Task `logicd` |
| macOS | `~/Library/Application Support/GhostLogic/` | `chmod 600` - owner only | launchd LaunchAgent (per-user) |
| Linux | `$XDG_CONFIG_HOME/ghostlogic/` or `~/.config/ghostlogic/` | `chmod 600` - owner only | systemd --user unit (or system unit for root install) |

Override the default with `--data-dir`:

```bash
logicd enroll --token gl_enroll_xxx --data-dir /opt/ghostlogic
logicd install --data-dir /opt/ghostlogic
```

Legacy/manual mode is still available for operators who already have a scoped `gl_agent_*` key:

```bash
logicd install --legacy-api-key
```

## Run (foreground)

```bash
python -m logicd run --config /path/to/config.toml
```

Paths work the same on all three OSes; use your platform's path form.

## Naming Split

- Product and plugin display name: `GhostLogic Agent Watchdog`
- Repository: `ghostlogic-agent-watchdog`
- Package and plugin manifest name: `ghostlogic-agent-watchdog`
- Internal Python package and CLI module: `logicd`
- Internal config, unit, and label identifiers may still use `logicd` where stability matters

## License

Apache-2.0
