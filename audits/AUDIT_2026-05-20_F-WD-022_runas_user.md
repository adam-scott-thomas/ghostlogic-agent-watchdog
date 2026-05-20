---
title: F-WD-022 — daemon must run as the enrolling user, not SYSTEM
project: ghostlogic-agent-watchdog
package: logicd
date: 2026-05-20
auditor: Claude (Opus 4.7)
status: remediated
severity: high
related: AUDIT_2026-05-20_F-WD-021_dual_launcher.md
---

## F-WD-022 — SYSTEM launcher is incompatible with per-user keyring + `~` paths

### Finding

Discovered during the 2026-05-20 HP_Envy cutover. The canonical `\logicd` task was
specified to run as **SYSTEM** (F-WD-021 requirement #1). When started as SYSTEM the
daemon launched and immediately exited (0 processes, empty logs, before its first
audit write). Two independent reasons, both intrinsic to SYSTEM:

1. **Windows Credential Manager (keyring) is per-user.** The scoped `gl_agent_*` key
   is stored in the *enrolling user's* vault. SYSTEM has a separate vault and cannot
   read it. With the key now keyring-only (no TOML literal — installer req #6), a
   SYSTEM daemon finds no key and `Config.load` raises before startup.
2. **`~` expands to the run-as profile.** Watch paths are `~/.claude/projects/*/*.jsonl`
   and `~/.codex/...`. As SYSTEM, `~` resolves to
   `C:\Windows\System32\config\systemprofile`, not `C:\Users\<user>` — so a SYSTEM
   daemon would watch the wrong tree and capture nothing of the user's sessions.

Requirement #1 (run as SYSTEM) therefore directly conflicts with requirements #6
(keyring-only) and with the per-user session paths the daemon exists to watch.

### Evidence

Running the daemon as the enrolling user (adam) against the same config:

```
startup  (api_url https, endpoint_id ca32dd10-..., 2 watches)
batch_shipped status=200  (event_count 1000)
batch_shipped status=200  (event_count 1000)
batch_shipped status=200  (event_count 195)
```

End-to-end success: tool_events shipped to the VM at HTTP 200. As SYSTEM: silent exit.

### Decision

Adam, 2026-05-20: **run `\logicd` as the enrolling user**, not SYSTEM. A forensic
watchdog that captures a specific user's AI-coding sessions, reading that user's
keyring and home directory, should run *as that user*. SYSTEM bought "survives
logoff" at the cost of being unable to do its core job.

### Remediation (installer)

- `New-ScheduledTaskPrincipal -UserId <enrolling user> -LogonType Interactive -RunLevel Limited`
- Trigger `-AtLogOn -User <enrolling user>` (was `-AtStartup`, SYSTEM/ServiceAccount).
- `$script:RunAsUser = "$env:USERDOMAIN\$env:USERNAME"` (the elevated installer's
  invoking user is still the enrolling user).
- Drift detection updated: a stale SYSTEM (or other-principal) task is re-registered
  as the enrolling user.
- Post-install health hardened to poll for the daemon (an interactive/logon task
  spawns its python child a few seconds after `Start-ScheduledTask`); array-safe
  process counting (a single-snapshot count returned a null/blank and false-rolled-back
  a working daemon).

The single-canonical-launcher + fail-closed dual-launcher guarantees of F-WD-021 are
unchanged; only the principal/trigger of that one task changed.

### Note for non-Windows

macOS/Linux already register a *per-user* launchd LaunchAgent / systemd `--user` unit
(see README), so they were never affected — this was a Windows-SYSTEM-specific defect.
