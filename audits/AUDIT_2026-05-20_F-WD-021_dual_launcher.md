---
title: F-WD-021 — dual-launcher pathology
project: ghostlogic-agent-watchdog
package: logicd
date: 2026-05-20
auditor: Claude (Opus 4.7)
status: open -> remediated-by-installer-overhaul
severity: high
related: AUDIT_2026-05-09_agent_log_outage.md, AUDIT_2026-05-19.md, logicd_freeze_and_dual_launcher (memory)
---

## F-WD-021 — dual-launcher pathology: installer task-name history + migration plan

### Finding

On 2026-05-19/20, HP_Envy was running **two** `logicd` daemons concurrently:
- PID 4360 launched by scheduled task **`\GitWitness`** (run-as `adam`, At-logon)
- PID 4056 launched by scheduled task **`\logicd`** (run-as `SYSTEM`, ServiceAccount, ONSTART)

Both tailed the same sources and looped on the same dead-letter queue, roughly doubling resource burn and confounding the kill (the SYSTEM one was invisible to a non-elevated `schtasks /query /tn logicd` and survived the first kill).

### Origin of `\GitWitness` — git archaeology (Step 0)

```
git log --all -S "GitWitness" --oneline      -> (empty)
git log -p --all -- install.ps1 logicd/installer.py logicd/enroll.py | grep -i gitwitness  -> (empty)
```

**`GitWitness` appears nowhere in the repository's history.** Every installer the repo has ever shipped uses the single task name `logicd`:
- `logicd/installer.py:26` `AGENT_NAME = "logicd"`; `:180-203` `schtasks /create /tn logicd ... /ru SYSTEM`
- `install.ps1:10` `$TaskName = "logicd"`; `:131` `Register-ScheduledTask -TaskName $TaskName ... SYSTEM`

**Conclusion:** `\GitWitness` was created **out-of-band** — a hand-rolled scheduled task (likely an early dev experiment; the name suggests a "git watcher" framing) pointing at `pythonw -m logicd run`. It is NOT a product artifact and no install-via-installer deployment will reproduce it.

### Blast radius for other deployments

- Deployments installed via `install.ps1` / `logicd install` have only `\logicd` — **not** vulnerable to the *specific* `\GitWitness` collision.
- BUT the installer historically did **nothing to detect or prevent** a second, differently-named launcher (hand-rolled, or a renamed leftover). Any host where someone manually wired a task — or where a prior task name was abandoned and a new one added — carries the same latent pathology. The product had no fail-closed guard.

### Remediation (installer overhaul, 2026-05-20)

The productized installer enforces, at install time:
1. **Single canonical launcher**: `$script:CanonicalTaskName = "\logicd"`, run as the
   enrolling user (logon trigger). One name, ever. *(Superseded the initial SYSTEM
   choice — see F-WD-022: SYSTEM can't read the per-user keyring or `~/.claude`.)*
2. **Dual-launcher detection (fail-closed)**: enumerate every scheduled task whose action references `logicd`/`ghostlogic-agent-watchdog` across all folders. If any non-canonical name exists, or more than one task references the daemon, **refuse** with exit `DUAL_LAUNCHER_DETECTED`.
3. **`--force-remove-existing`**: disable+delete every non-canonical launcher, audit-logging each removal with its original definition, then proceed. (HP_Envy uses this once to clear the disabled `\GitWitness` residue.)
4. Idempotent re-install never creates a second task; verifies/updates the canonical task in place.

### Migration plan for existing installs

- Existing `\logicd`-only installs: re-run installer; idempotent path verifies/updates in place, no migration needed.
- Installs with a non-canonical or extra launcher (e.g. `\GitWitness`): re-run **once** with `--force-remove-existing`; the installer removes the stray task (audit-logged) and leaves only `\logicd`.
- CHANGELOG + README document the one-time `--force-remove-existing` migration.

### Status
Remediated by the installer overhaul (PR: installer productization). HP_Envy migrates via `logicd-installer install --token ... --force-remove-existing` at cutover.
