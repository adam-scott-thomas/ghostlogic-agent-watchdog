# GhostLogic Agent Watchdog Log Outage Audit

Date: 2026-05-09
Host: HP_Envy
Scope: local GhostLogic Agent Watchdog runtime, API delivery status, buffered Claude/Codex logs, source coverage, and code-level failure causes.

## Executive Summary

The watchdog is running, but API delivery is effectively stopped.

The process is live as:

```text
C:\Users\adam\AppData\Local\Programs\Python\Python312\pythonw.exe -m logicd run --config C:\ProgramData\GhostLogic\agents\logicd.toml
```

The last confirmed successful API ingest in `logicd.log` was:

```text
2026-05-04T00:23:51-04:00 status=200
```

After that point, live batches have been rejected with `401` / `403` auth failures, and old buffered batches have been replayed repeatedly into `413 Request Entity Too Large` responses.

The last several days of logs are not gone. They are buffered locally in:

```text
C:\ProgramData\GhostLogic\state\logicd\dead_letter
C:\Users\adam\.codex\sessions
C:\Users\adam\.codex\history.jsonl
C:\Users\adam\.claude\projects
C:\Users\adam\.claude\history.jsonl
```

Current dead-letter queue:

```text
205 batch files
1,740,843,297 bytes (about 1.66 GiB)
1,512,382 buffered events
```

Buffered event sources:

```text
claude-code  1,470,963
codex-cli       34,654
logicd           6,765
```

## Primary Findings

### 1. API pings stopped being accepted because the configured key / endpoint identity is invalid

Evidence in `C:\ProgramData\GhostLogic\logs\logicd.log`:

```text
key_revoked_or_unauthorized status=401 response={"detail":"Invalid or missing API key"}
key_revoked_or_unauthorized status=403 response={"detail":{"error":"endpoint_id mismatch","key_endpoint_id":"HP_Envy/logicd","envelope_endpoint_id":"HP_Envy"}}
```

The active config file is:

```text
C:\ProgramData\GhostLogic\agents\logicd.toml
```

It was last written on:

```text
2026-05-03T13:22:41-04:00
```

The config contains an API key, but no `api.endpoint_id`. That means the client envelope falls back to hostname-only identity. The server has rejected at least some batches because the key is scoped to `HP_Envy/logicd` while the envelope says `HP_Envy`.

Relevant code:

```text
logicd\client.py:78-82 sends endpoint_id only if configured.
logicd\config.py:186-202 loads endpoint_id, defaulting to empty string.
logicd\installer.py:70-85 writes legacy installer config without endpoint_id.
logicd\enroll.py:149-161 writes enrolled config with endpoint_id.
```

Conclusion: this host is running a legacy/manual installed config, not a current enrolled config with server-issued `endpoint_id`.

### 2. Auth-fatal errors are not actually pausing the daemon

The intended behavior is documented and partially implemented:

```text
logicd\client.py:127-137 raises KeyRevokedOrUnauthorized for 401/403.
logicd\watcher.py:120-126 expects KeyRevokedOrUnauthorized to propagate and pause the daemon.
logicd\__main__.py:203-211 exits non-zero on KeyRevokedOrUnauthorized.
tests\test_auth_fatal.py:1-7 says 401/403 should hard pause.
```

But `_flush_live` catches every exception, including `KeyRevokedOrUnauthorized`, requeues the events, and does not re-raise:

```text
logicd\watcher.py:323-331
```

Observed result:

```text
35,081 key_revoked_or_unauthorized events
35,096 flush_failed events
daemon still running since 2026-05-04T00:23:12-04:00
```

Conclusion: auth failure is swallowed by the live flush loop. The service never exits, so it spins forever and keeps growing local audit/backlog state.

### 3. Dead-letter replay is hammering the API with oversized batches

Evidence:

```text
462,107 batch_rejected events with status=413
461,910 dead_letter_reship_failed events
```

The largest dead-letter files are far above typical ingress limits:

```text
922,624,060 bytes  618,789 events  1777103603038950200_5936c8c1998f.json
210,563,973 bytes  265,932 events  1778094578737913900_b5ecad16cd25.json
131,945,691 bytes  164,010 events  1778094613064886300_78a37821a3f6.json
104,395,230 bytes   32,716 events  1777822331339285800_8f507f300de8.json
```

Current replay behavior posts a dead-letter body exactly as originally parked:

```text
logicd\watcher.py:270-291
logicd\client.py:88-95
```

That preserves idempotency, but there is no split / re-chunk path for batches that are permanently too large for nginx.

Conclusion: oversized historical dead letters cannot drain without either a server-side max-body increase or a client-side replay splitter that preserves traceability.

### 4. The watcher is ingesting non-jsonl Claude files despite the configured pattern

Configured Claude watch:

```text
~/.claude/projects/*/*.jsonl
```

Actual dead-letter extension inventory:

```text
.txt      1,150,698 events
.jsonl      356,571 events
<none>        7,096 events
.md           5,472 events
.json           681 events
```

Non-jsonl Claude events:

```text
1,156,851 events
758 unique non-jsonl paths
```

Representative paths:

```text
C:/Users/adam/.claude/projects/.../tool-results/*.txt
C:/Users/adam/.claude/projects/.../memory/MEMORY.md
C:/Users/adam/.claude/projects/.../sessions-index.json
```

Root cause in matching:

```text
logicd\watcher.py:246-253
```

`_watch_for_path` converts a glob pattern into a prefix by splitting on `*`, so `~/.claude/projects/*/*.jsonl` becomes effectively `~/.claude/projects/`. Anything under that tree is accepted.

Conclusion: the client is collecting far more than intended, including tool output text files, which materially contributes to oversized batches.

### 5. Batch size limits are bypassed under file-drain bursts

Configured limits:

```text
logicd\batch.py:11 MAX_EVENTS_PER_BATCH = 1000
logicd\batch.py:12 MAX_BYTES_PER_BATCH = 5 MiB
```

However, `_drain_pending_files` can push an entire large file before the orchestrator checks `queue.should_flush_now`, and `BatchQueue.drain()` drains all accumulated events:

```text
logicd\watcher.py:202-221
logicd\batch.py:38-41
logicd\watcher.py:316-331
```

Observed impossible-if-enforced batch sizes:

```text
618,789 events in one dead-letter batch
922,624,060 bytes in one dead-letter file
```

Conclusion: the queue has threshold predicates, but live flushing does not slice batches to those thresholds. A single busy file or startup priming pass can produce an oversized POST.

### 6. Local raw logs are still active

Current raw source state since 2026-05-05:

Codex sessions:

```text
21 jsonl files
86.70 MiB
latest modified 2026-05-09T17:05:36-04:00
```

Claude projects:

```text
55 files under projects modified since 2026-05-05
81.28 MiB
36 jsonl files
10 txt files
5 md files
4 json files
latest modified 2026-05-09T17:05:14-04:00
```

Other active source files:

```text
C:\Users\adam\.codex\history.jsonl        0.88 MiB  modified 2026-05-09T17:04:57-04:00
C:\Users\adam\.claude\history.jsonl       1.75 MiB  modified 2026-05-09T17:02:23-04:00
C:\Users\adam\.codex\logs_2.sqlite      137.07 MiB  modified 2026-05-09T17:05:22-04:00
C:\Users\adam\.codex\logs_2.sqlite-wal   17.25 MiB  modified 2026-05-09T17:05:35-04:00
```

Conclusion: the source logs themselves are still being written. The outage is delivery/collection behavior, not source-log disappearance.

## Incident Timeline

```text
2026-04-24T15:56:29-04:00  first startup in current audit log
2026-04-24T16:08:45-04:00  first successful batch_shipped status=200
2026-04-24T17:18:10-04:00  first 413 batch_rejected
2026-05-01T04:15:40-04:00  first flush_failed in current log
2026-05-04T00:23:28-04:00  latest startup
2026-05-04T00:23:51-04:00  last successful batch_shipped status=200
2026-05-04T00:23:55-04:00  first key_revoked_or_unauthorized after latest startup
2026-05-09T17:04:58-04:00  latest observed 413 replay failure during this audit
```

## Counts By Audit Kind

From `C:\ProgramData\GhostLogic\logs\logicd.log`:

```text
batch_rejected                  462,107
dead_letter_reship_failed       461,910
flush_failed                     35,096
key_revoked_or_unauthorized      35,081
batch_shipped                    10,639
batch_client_error                  310
batch_retry                         217
batch_dead_lettered                 212
startup                               6
dead_letter_reshipped                 4
dead_letter_loaded_for_replay         2
```

HTTP status counts:

```text
413  462,107
401   29,071
403    6,010
200   10,639
502      217
```

## Dead-Letter Inventory By Day

```text
2026-04-25  3 files   899.69 MiB  631,638 events
2026-04-27  1 file      1.98 MiB      388 events
2026-05-02  1 file      1.15 MiB      130 events
2026-05-03  8 files   131.20 MiB   61,656 events
2026-05-04 48 files    78.92 MiB  101,024 events
2026-05-05 73 files    78.69 MiB   99,269 events
2026-05-06  9 files   391.75 MiB  517,529 events
2026-05-07 11 files    12.77 MiB   17,122 events
2026-05-08 39 files    44.97 MiB   58,689 events
2026-05-09 12 files    19.09 MiB   24,937 events
```

## Operational Risk

The daemon has been running since `2026-05-04T00:23:12-04:00` with:

```text
WorkingSet64 about 4.89 GB
CPU time about 245,594 seconds
logicd.log size about 518 MB
```

This is consistent with an infinite failure loop: auth failures are requeued, dead-letter replay repeatedly posts batches the server will never accept, and the audit log records every failed attempt.

## Recommended Remediation Order

1. Stop or pause the watchdog before more local churn:

```text
Stop process 8132 or disable its startup mechanism.
```

2. Re-enroll the endpoint and replace the legacy config with a config containing:

```text
[api]
endpoint_id = "<server-issued endpoint id>"
```

3. Fix `_flush_live` so `KeyRevokedOrUnauthorized` is re-raised, matching the documented auth-fatal behavior.

4. Fix watch matching so adapter files must match the configured glob, not only the pre-glob root prefix.

5. Fix batching so POST bodies are sliced below both event-count and byte-size limits before shipping or dead-lettering.

6. Add a dead-letter recovery tool for existing oversized files:

```text
read one dead-letter body
split events into acceptable chunks
preserve original parent batch id in metadata
generate new child batch ids / idempotency keys
archive the original only after child chunks are accepted
```

7. Re-run replay only after auth and batch-size fixes are in place.

## Files Audited

```text
C:\ProgramData\GhostLogic\agents\logicd.toml
C:\ProgramData\GhostLogic\logs\logicd.log
C:\ProgramData\GhostLogic\logs\logicd-demo.log
C:\ProgramData\GhostLogic\logs\ghostlogic-agent.log
C:\ProgramData\GhostLogic\state\logicd\offsets.db
C:\ProgramData\GhostLogic\state\logicd\dead_letter\*.json
C:\Users\adam\.codex\sessions\**\*.jsonl
C:\Users\adam\.codex\history.jsonl
C:\Users\adam\.codex\logs_2.sqlite
C:\Users\adam\.claude\projects\**
C:\Users\adam\.claude\history.jsonl
D:\lost_marbles\ghostlogic-agent-watchdog\logicd\watcher.py
D:\lost_marbles\ghostlogic-agent-watchdog\logicd\client.py
D:\lost_marbles\ghostlogic-agent-watchdog\logicd\batch.py
D:\lost_marbles\ghostlogic-agent-watchdog\logicd\config.py
D:\lost_marbles\ghostlogic-agent-watchdog\logicd\installer.py
D:\lost_marbles\ghostlogic-agent-watchdog\logicd\enroll.py
D:\lost_marbles\ghostlogic-agent-watchdog\tests\test_auth_fatal.py
D:\lost_marbles\ghostlogic-agent-watchdog\tests\test_durability.py
```
