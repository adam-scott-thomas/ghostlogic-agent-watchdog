#Requires -Version 5.1
<#
.SYNOPSIS
  GhostLogic Agent Watchdog (logicd) productized installer.

.DESCRIPTION
  Single canonical launcher (\logicd, run as the enrolling user). Fail-closed
  on dual launchers.
  Idempotent. Enforces https + UUID endpoint_id + keyring-only key. Structured
  exit codes. Pre/post-install health checks with rollback. Uninstall preserves
  forensic evidence (keyring + audit.log).

  See README "Installer" section + audits/AUDIT_2026-05-20_F-WD-021_dual_launcher.md.

.PARAMETER Token
  Enrollment token (gle_...). Required for a fresh install / --Reenroll.

.PARAMETER ForceRemoveExisting
  Disable+delete every non-canonical launcher referencing the daemon, then
  proceed. One-time migration knob (F-WD-021).

.PARAMETER DryRun
  Run pre-install checks + print intended actions. No state change. Exit 0.

.PARAMETER Reenroll
  Force re-enrollment even if an enrolled healthy install exists.

.PARAMETER Uninstall
  Remove the daemon (task, processes, config, pause sentinel). PRESERVES the
  keyring entry and audit.log (Blackbeard).

.PARAMETER DataDir
  Override the platform data directory (default %PROGRAMDATA%\GhostLogic).
#>
[CmdletBinding()]
param(
    [string]$Token,
    [switch]$ForceRemoveExisting,
    [switch]$DryRun,
    [switch]$Reenroll,
    [switch]$Uninstall,
    [string]$DataDir
)

$ErrorActionPreference = "Stop"

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
$script:CanonicalTaskName = "logicd"          # ONE name. Never \GitWitness etc.
$script:CanonicalTaskPath = "\"               # root task folder
# F-WD-022: the daemon runs as the ENROLLING USER (not SYSTEM) so it can read
# that user's keyring + ~/.claude + ~/.codex. When elevated, $env:USERNAME is
# still the invoking (enrolling) user.
$script:RunAsUser = "$env:USERDOMAIN\$env:USERNAME"
$script:ApiBaseUrl        = "https://api.ghostlogic.tech"
$script:HealthUrl         = "$ApiBaseUrl/health"
$script:DisplayName       = "GhostLogic Agent Watchdog"

if (-not $DataDir -or [string]::IsNullOrWhiteSpace($DataDir)) {
    $DataDir = Join-Path $env:ProgramData "GhostLogic"
}
$script:ConfigPath = Join-Path $DataDir "agents\logicd.toml"
$script:StateDir   = Join-Path $DataDir "state\logicd"
$script:PausePath  = Join-Path $StateDir "paused.json"
$script:AuditLog   = Join-Path $DataDir "logs\logicd.log"
$script:InstallLog = Join-Path $DataDir "logs\install.log"

# Structured exit codes (documented in README "Installer error codes").
$script:Exit = @{
    OK                       = 0
    NOT_ELEVATED             = 10
    PYTHON_TOO_OLD           = 11
    API_UNREACHABLE          = 12
    DUAL_LAUNCHER_DETECTED   = 13
    TOKEN_FORMAT_INVALID     = 14
    WHEEL_INSTALL_FAILED     = 20
    IMPORT_VERIFY_FAILED     = 21
    ENROLL_HTTP_ERROR        = 30
    ENROLL_RETURNED_HTTP_URL = 31
    ENROLL_RETURNED_NON_UUID = 32
    KEYRING_MIGRATE_FAILED   = 33
    TASK_CREATE_FAILED       = 40
    POST_INSTALL_HEALTH_FAILED = 50
    UNINSTALL_FAILED         = 60
}

# ---------------------------------------------------------------------------
# Logging + exit
# ---------------------------------------------------------------------------
function Write-Log {
    param([string]$Message, [string]$Level = "INFO")
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ssK"
    $line = "[$ts] [$Level] $Message"
    Write-Host $line
    try {
        $dir = Split-Path -Parent $script:InstallLog
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
        Add-Content -LiteralPath $script:InstallLog -Value $line -Encoding UTF8
    } catch { }
}

function Exit-Named {
    param([string]$CodeName, [string]$Message)
    $code = $script:Exit[$CodeName]
    if ($null -eq $code) { $code = 1 }
    if ($Message) { Write-Log "FAILURE [$CodeName]: $Message" "ERROR" }
    Write-Host "RESULT: $CodeName ($code)"
    exit $code
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
function Test-Elevated {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $p = New-Object Security.Principal.WindowsPrincipal($id)
    return $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-PythonExe {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $cmd) { return $null }
    return $cmd.Source
}

function Get-DaemonTasks {
    # Every scheduled task whose action references the daemon, across all
    # folders. Requires elevation to see SYSTEM tasks (F-WD-021: the SYSTEM
    # \logicd task was invisible to non-elevated queries).
    return Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object {
        $_.Actions | Where-Object {
            ($_.Execute -match 'logicd|ghostlogic-agent-watchdog') -or
            ($_.Arguments -match 'logicd|ghostlogic-agent-watchdog')
        }
    }
}

function Test-IsCanonical {
    param($Task)
    return ($Task.TaskName -eq $script:CanonicalTaskName -and $Task.TaskPath -eq $script:CanonicalTaskPath)
}

function Emit-AuditEvent {
    # Chain-correct audit emission via the daemon's own AuditLog so the hash
    # chain stays intact (a raw Add-Content line would break it).
    param([string]$Kind, [hashtable]$Payload)
    $py = Get-PythonExe
    if (-not $py) { return }
    $json = ($Payload | ConvertTo-Json -Compress)
    $code = @"
import json,sys
from logicd.audit import AuditLog
AuditLog(r'''$script:AuditLog''').emit(sys.argv[1], json.loads(sys.argv[2]))
"@
    try { & $py -c $code $Kind $json 2>$null } catch { }
}

function Read-ConfigJson {
    param([string]$Path)
    $py = Get-PythonExe
    $code = "import tomllib,sys,json; print(json.dumps(tomllib.load(open(sys.argv[1],'rb'))))"
    $out = & $py -c $code $Path 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
    return ($out | ConvertFrom-Json)
}

function Test-Uuid {
    param([string]$Value)
    $g = [guid]::Empty
    return [guid]::TryParse($Value, [ref]$g)
}

function Remove-NonCanonicalLaunchers {
    param($Tasks)
    foreach ($t in $Tasks) {
        if (Test-IsCanonical $t) { continue }
        $full = "$($t.TaskPath)$($t.TaskName)"
        Write-Log "Removing non-canonical launcher: $full (F-WD-021 migration)" "WARN"
        $xml = ""
        try { $xml = (Export-ScheduledTask -TaskName $t.TaskName -TaskPath $t.TaskPath -ErrorAction SilentlyContinue) } catch { }
        Emit-AuditEvent "installer_removed_launcher" @{
            task = $full; reason = "F-WD-021 non-canonical launcher"; definition = $xml
            removed_at = (Get-Date -Format o)
        }
        try {
            Stop-ScheduledTask -TaskName $t.TaskName -TaskPath $t.TaskPath -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $t.TaskName -TaskPath $t.TaskPath -Confirm:$false -ErrorAction Stop
            Write-Log "Removed $full"
        } catch {
            Exit-Named "TASK_CREATE_FAILED" "could not remove non-canonical task $full : $($_.Exception.Message)"
        }
    }
}

function Stop-DaemonProcesses {
    Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'logicd' } |
        ForEach-Object {
            try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop; Write-Log "stopped pid $($_.ProcessId)" }
            catch { Write-Log "could not stop pid $($_.ProcessId): $($_.Exception.Message)" "WARN" }
        }
}

function Get-DaemonProcesses {
    return @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'logicd' })
}

function New-CanonicalTask {
    param([string]$PythonExe)
    $runnerLog = Join-Path $DataDir "logs\logicd-task.log"
    $escPy  = $PythonExe.Replace("'", "''")
    $escCfg = $script:ConfigPath.Replace("'", "''")
    $escLog = $runnerLog.Replace("'", "''")
    $taskCommand = "& '$escPy' -m logicd run --config '$escCfg' *>> '$escLog'"
    $action    = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command `"$taskCommand`""
    # F-WD-022 (2026-05-20): run as the ENROLLING USER, not SYSTEM. The daemon
    # must read the user's per-user keyring (Windows Credential Manager is
    # per-user) and the user's ~/.claude + ~/.codex sessions (`~` expands to
    # the runas profile). SYSTEM can do neither. Logon trigger; least privilege.
    $trigger   = New-ScheduledTaskTrigger -AtLogOn -User $script:RunAsUser
    $principal = New-ScheduledTaskPrincipal -UserId $script:RunAsUser -LogonType Interactive -RunLevel Limited
    $settings  = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
    try {
        Register-ScheduledTask -TaskName $script:CanonicalTaskName -TaskPath $script:CanonicalTaskPath `
            -Action $action -Trigger $trigger -Principal $principal -Settings $settings `
            -Description $script:DisplayName -Force *>> $script:InstallLog | Out-Null
        Write-Log "Registered canonical task $($script:CanonicalTaskPath)$($script:CanonicalTaskName) (run-as $script:RunAsUser, AtLogon)."
    } catch {
        Exit-Named "TASK_CREATE_FAILED" "Register-ScheduledTask failed: $($_.Exception.Message)"
    }
}

function Invoke-Rollback {
    param([string]$Reason)
    Write-Log "ROLLBACK: $Reason" "ERROR"
    Emit-AuditEvent "installer_rollback" @{ reason = $Reason; at = (Get-Date -Format o) }
    try { Stop-ScheduledTask -TaskName $script:CanonicalTaskName -TaskPath $script:CanonicalTaskPath -ErrorAction SilentlyContinue } catch { }
    try { Unregister-ScheduledTask -TaskName $script:CanonicalTaskName -TaskPath $script:CanonicalTaskPath -Confirm:$false -ErrorAction SilentlyContinue } catch { }
    Stop-DaemonProcesses
    try { if (Test-Path -LiteralPath $script:ConfigPath) { Remove-Item -LiteralPath $script:ConfigPath -Force } } catch { }
}

function Invoke-PostInstallHealth {
    param([string]$PythonExe)
    # Poll for the daemon to appear and settle. A logon/interactive task can
    # take a few seconds to spawn its python child after Start-ScheduledTask,
    # so poll up to 45s for exactly one daemon process rather than taking a
    # single brittle snapshot. @() guarantees an array so .Count is never null.
    Write-Log "Post-install health: polling up to 45s for the daemon to settle."
    $deadline = (Get-Date).AddSeconds(45)
    $procs = @()
    do {
        Start-Sleep -Seconds 3
        $procs = @(Get-DaemonProcesses)
    } while ($procs.Count -eq 0 -and (Get-Date) -lt $deadline)
    # Give a busy first tick a moment, then confirm a stable single process.
    Start-Sleep -Seconds 3
    $procs = @(Get-DaemonProcesses)
    $n = $procs.Count
    if ($n -ne 1) {
        Invoke-Rollback "expected exactly 1 logicd process, found $n"
        Exit-Named "POST_INSTALL_HEALTH_FAILED" "process count = $n"
    }
    $ws = $procs[0].WorkingSetSize
    if ($ws -ge 500MB) {
        Invoke-Rollback "working set $([math]::Round($ws/1MB))MB >= 500MB"
        Exit-Named "POST_INSTALL_HEALTH_FAILED" "working set ballooned"
    }
    if (-not (Test-Path -LiteralPath $script:AuditLog) -or (Get-Item $script:AuditLog).Length -le 0) {
        Invoke-Rollback "audit.log has no events"
        Exit-Named "POST_INSTALL_HEALTH_FAILED" "no audit events written"
    }
    $tail = Get-Content -LiteralPath $script:AuditLog -Tail 200 -ErrorAction SilentlyContinue
    if ($tail -match '"status":\s*(401|403|413)' -or $tail -match 'key_revoked') {
        Invoke-Rollback "auth/oversize error in audit.log"
        Exit-Named "POST_INSTALL_HEALTH_FAILED" "401/403/413 or key_revoked present"
    }
    if (Test-Path -LiteralPath $script:PausePath) {
        Invoke-Rollback "paused.json present after start"
        Exit-Named "POST_INSTALL_HEALTH_FAILED" "daemon paused"
    }
    & $PythonExe -m logicd status --config $script:ConfigPath | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Invoke-Rollback "logicd status reports paused/error (exit $LASTEXITCODE)"
        Exit-Named "POST_INSTALL_HEALTH_FAILED" "logicd status exit $LASTEXITCODE"
    }
    Write-Log "Post-install health PASSED: 1 pid, WS $([math]::Round($ws/1MB))MB, events flowing, not paused."
}

# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------
function Invoke-Uninstall {
    if (-not (Test-Elevated)) {
        Exit-Named "NOT_ELEVATED" "Re-launch from an elevated PowerShell: Right-click -> Run as administrator."
    }
    Write-Log "Uninstalling $($script:DisplayName)."
    # Log the uninstall to the hash-chained audit log BEFORE removing anything.
    Emit-AuditEvent "uninstall" @{ at = (Get-Date -Format o); by = $env:USERNAME }

    try {
        $existing = Get-ScheduledTask -TaskName $script:CanonicalTaskName -TaskPath $script:CanonicalTaskPath -ErrorAction SilentlyContinue
        if ($existing) {
            Stop-ScheduledTask  -TaskName $script:CanonicalTaskName -TaskPath $script:CanonicalTaskPath -ErrorAction SilentlyContinue
            Disable-ScheduledTask -TaskName $script:CanonicalTaskName -TaskPath $script:CanonicalTaskPath -ErrorAction SilentlyContinue | Out-Null
            Unregister-ScheduledTask -TaskName $script:CanonicalTaskName -TaskPath $script:CanonicalTaskPath -Confirm:$false -ErrorAction Stop
            Write-Log "Removed canonical task."
        }
        Stop-DaemonProcesses
        foreach ($p in @($script:ConfigPath, $script:PausePath)) {
            if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Force; Write-Log "removed $p" }
        }
    } catch {
        Exit-Named "UNINSTALL_FAILED" $_.Exception.Message
    }
    Write-Log "Uninstall complete. PRESERVED: OS keyring entry + audit.log (forensic record)."
    Write-Host "RESULT: OK (0)"
    exit $script:Exit.OK
}

# ===========================================================================
# MAIN
# ===========================================================================
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $script:InstallLog) | Out-Null
"GhostLogic Agent Watchdog installer - $(Get-Date -Format o)" | Set-Content -LiteralPath $script:InstallLog -Encoding UTF8

if ($Uninstall) { Invoke-Uninstall }

# ---- Pre-install checks (no state change) ----
Write-Log "=== Pre-install checks ==="

if (-not (Test-Elevated)) {
    Exit-Named "NOT_ELEVATED" "Re-launch from an elevated PowerShell: Right-click -> Run as administrator."
}

$PythonExe = Get-PythonExe
if (-not $PythonExe) { Exit-Named "PYTHON_TOO_OLD" "Python not found on PATH." }
& $PythonExe -c "import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)"
if ($LASTEXITCODE -ne 0) { Exit-Named "PYTHON_TOO_OLD" "Python 3.11+ required." }
Write-Log "Python OK: $PythonExe"

# Reachability
try {
    $resp = Invoke-WebRequest -Uri $script:HealthUrl -UseBasicParsing -TimeoutSec 15 -ErrorAction Stop
    if ($resp.StatusCode -ne 200) { Exit-Named "API_UNREACHABLE" "$script:HealthUrl returned $($resp.StatusCode)" }
} catch {
    Exit-Named "API_UNREACHABLE" "$script:HealthUrl not reachable: $($_.Exception.Message)"
}
Write-Log "API health OK: $script:HealthUrl"

# Dual-launcher detection (fail-closed)
$daemonTasks = @(Get-DaemonTasks)
$nonCanonical = @($daemonTasks | Where-Object { -not (Test-IsCanonical $_) })
$canonicalCount = @($daemonTasks | Where-Object { Test-IsCanonical $_ }).Count
if (($nonCanonical.Count -gt 0) -or ($daemonTasks.Count -gt 1)) {
    $names = ($daemonTasks | ForEach-Object { "$($_.TaskPath)$($_.TaskName)" }) -join ", "
    if (-not $ForceRemoveExisting) {
        Exit-Named "DUAL_LAUNCHER_DETECTED" "launchers referencing the daemon: [$names]. Re-run with -ForceRemoveExisting to migrate (F-WD-021)."
    }
    Write-Log "Dual-launcher detected [$names]; -ForceRemoveExisting set, will migrate."
}

# Determine whether this is an idempotent re-install of a healthy enrolled host
$existingCfg = $null
if (Test-Path -LiteralPath $script:ConfigPath) { $existingCfg = Read-ConfigJson $script:ConfigPath }
$healthyEnrolled = $false
if ($existingCfg -and $existingCfg.api -and $existingCfg.api.endpoint_id) {
    if ((Test-Uuid $existingCfg.api.endpoint_id) -and ($existingCfg.api.url -like "https://*")) {
        $healthyEnrolled = $true
    }
}
$willEnroll = $Reenroll -or (-not $healthyEnrolled)

# Token format sanity (only needed if we will enroll)
if ($willEnroll) {
    if ([string]::IsNullOrWhiteSpace($Token) -or -not ($Token -match '^gle?_[A-Za-z0-9_\-]{16,}$')) {
        Exit-Named "TOKEN_FORMAT_INVALID" "Token must look like gle_... (>=16 chars). Pass -Token."
    }
}

Write-Log "=== Intended actions ==="
Write-Log ("  migrate non-canonical launchers : " + ($(if ($nonCanonical.Count -gt 0) { "yes ($($nonCanonical.Count))" } else { "none" })))
Write-Log ("  enroll                          : " + ($(if ($willEnroll) { "yes (fresh/reenroll)" } else { "no (healthy install, upgrade-in-place)" })))
Write-Log  "  pip upgrade                     : yes"
Write-Log ("  canonical task                  : $($script:CanonicalTaskPath)$($script:CanonicalTaskName) (run-as $script:RunAsUser)")
Write-Log ("  config                          : $script:ConfigPath")

if ($DryRun) {
    Write-Log "--dry-run: no changes made."
    Write-Host "RESULT: OK (0)  [dry-run]"
    exit $script:Exit.OK
}

# ---- State changes begin ----
Write-Log "=== Install ==="

if ($nonCanonical.Count -gt 0 -and $ForceRemoveExisting) {
    Remove-NonCanonicalLaunchers $daemonTasks
}

# Clear a stale F-WD-010 pause sentinel from a prior life.
if (Test-Path -LiteralPath $script:PausePath) {
    Remove-Item -LiteralPath $script:PausePath -Force
    Write-Log "Cleared stale paused.json (F-WD-010)."
}

# pip upgrade (PyPI; falls back to local dist wheel if present next to script)
Write-Log "Upgrading ghostlogic-agent-watchdog."
$localWheel = Get-ChildItem -Path (Join-Path $PSScriptRoot "dist") -Filter "ghostlogic_agent_watchdog-*.whl" -File -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($localWheel) {
    Write-Log "Installing local wheel: $($localWheel.Name)"
    & $PythonExe -m pip install --upgrade --force-reinstall --no-deps $localWheel.FullName *>> $script:InstallLog
} else {
    & $PythonExe -m pip install --upgrade ghostlogic-agent-watchdog *>> $script:InstallLog
}
if ($LASTEXITCODE -ne 0) { Exit-Named "WHEEL_INSTALL_FAILED" "pip install failed. See $script:InstallLog" }

# Verify the install loaded.
$ver = & $PythonExe -c "import logicd; from logicd.config import InsecureApiUrlError; print(logicd.__version__)" 2>$null
if ($LASTEXITCODE -ne 0 -or -not $ver) { Exit-Named "IMPORT_VERIFY_FAILED" "import logicd failed post-install." }
Write-Log "Installed logicd $ver"

# Enroll (fresh / reenroll) or re-template (idempotent upgrade)
if ($willEnroll) {
    Write-Log "Enrolling (token redacted)."
    # Capture stderr WITHOUT letting $ErrorActionPreference='Stop' turn a
    # non-zero `logicd enroll` (which prints to stderr) into a bare exit-1
    # throw. We want to read $LASTEXITCODE and emit a NAMED code instead.
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $enrollOut = & $PythonExe -m logicd enroll --token $Token --api-url $script:ApiBaseUrl --endpoint-name $env:COMPUTERNAME --agent-id logicd --data-dir $DataDir 2>&1
    $enrollExit = $LASTEXITCODE
    $ErrorActionPreference = $prevEAP
    $agentKeyPattern = ([regex]::Escape("gl" + "_agent_")) + "\S+"
    foreach ($l in $enrollOut) {
        Add-Content -LiteralPath $script:InstallLog -Value (($l | Out-String).TrimEnd() -replace $agentKeyPattern, "[REDACTED_AGENT_KEY]") -Encoding UTF8
    }
    if ($enrollExit -ne 0) { Exit-Named "ENROLL_HTTP_ERROR" "logicd enroll exit $enrollExit. See $script:InstallLog" }
} else {
    Write-Log "Healthy enrolled install; preserving endpoint_id + keyring key (no re-enroll)."
}

# Validate the resulting config - fail-closed on http:// or non-UUID endpoint_id.
$cfg = Read-ConfigJson $script:ConfigPath
if (-not $cfg) { Invoke-Rollback "config unreadable"; Exit-Named "ENROLL_HTTP_ERROR" "config not written/parseable" }
if (-not ($cfg.api.url -like "https://*")) {
    Invoke-Rollback "api.url not https"
    Exit-Named "ENROLL_RETURNED_HTTP_URL" "api.url = $($cfg.api.url)"
}
if (-not (Test-Uuid $cfg.api.endpoint_id)) {
    Invoke-Rollback "endpoint_id not a UUID"
    Exit-Named "ENROLL_RETURNED_NON_UUID" "endpoint_id = $($cfg.api.endpoint_id)"
}
Write-Log "Config valid: https url + UUID endpoint_id $($cfg.api.endpoint_id)."

# Key must live in the keyring only. Since enroll now writes NO key literal
# when the keyring write succeeds, this is normally a no-op. The migrate path
# only runs on keyring-unavailable hosts (key present in TOML).
$keyInToml = $false
if ($cfg.api.PSObject.Properties.Name -contains 'key' -and -not [string]::IsNullOrEmpty($cfg.api.key)) { $keyInToml = $true }
if ($keyInToml) {
    Write-Log "Leftover TOML key literal found; migrating to keyring (unlock/relock)."
    # The enrolled config is ACL-locked read-only (even for Administrators), so
    # migrate-key can't rewrite it. Briefly grant Administrators full control,
    # migrate, then re-apply the lock. Handles pre-fix installs that embedded a
    # key literal before enroll switched to keyring-only.
    icacls $script:ConfigPath /grant "*S-1-5-32-544:(F)" *>> $script:InstallLog 2>&1 | Out-Null
    $prevEAP2 = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    & $PythonExe -m logicd migrate-key --config $script:ConfigPath --commit *>> $script:InstallLog
    $migExit = $LASTEXITCODE
    $ErrorActionPreference = $prevEAP2
    # Re-lock regardless of outcome.
    & $PythonExe -c "from pathlib import Path; from logicd.installer import lock_acls; lock_acls(Path(r'$($script:ConfigPath)'))" *>> $script:InstallLog 2>&1 | Out-Null
    if ($migExit -ne 0) { Invoke-Rollback "keyring migrate failed"; Exit-Named "KEYRING_MIGRATE_FAILED" "migrate-key failed" }
    $cfg = Read-ConfigJson $script:ConfigPath
    if ($cfg.api.PSObject.Properties.Name -contains 'key' -and -not [string]::IsNullOrEmpty($cfg.api.key)) {
        Invoke-Rollback "key still in TOML after migrate"
        Exit-Named "KEYRING_MIGRATE_FAILED" "TOML key not cleared"
    }
    Write-Log "Key migrated to OS keyring; TOML literal cleared."
}

# Canonical task: create or verify-in-place. Never a second task.
$existingTask = Get-ScheduledTask -TaskName $script:CanonicalTaskName -TaskPath $script:CanonicalTaskPath -ErrorAction SilentlyContinue
if (-not $existingTask) {
    New-CanonicalTask -PythonExe $PythonExe
} else {
    $action = ($existingTask.Actions | Select-Object -First 1)
    $principal = $existingTask.Principal
    # Drift if it's not running as the enrolling user (F-WD-022 - e.g. a stale
    # SYSTEM task), or the action no longer launches the daemon.
    $runAsShort = ($script:RunAsUser -split '\\')[-1]
    $drift = ($principal.UserId -notmatch [regex]::Escape($runAsShort)) -or ($action.Arguments -notmatch 'logicd run')
    if ($drift) {
        Write-Log "Existing task drift detected; re-registering in place." "WARN"
        New-CanonicalTask -PythonExe $PythonExe
    } else {
        Write-Log "Canonical task already correct; leaving in place."
    }
}

# Bounce the service: stop, wait, start, verify single pid.
try { Stop-ScheduledTask -TaskName $script:CanonicalTaskName -TaskPath $script:CanonicalTaskPath -ErrorAction SilentlyContinue } catch { }
Stop-DaemonProcesses
Start-Sleep -Seconds 3
try {
    Enable-ScheduledTask -TaskName $script:CanonicalTaskName -TaskPath $script:CanonicalTaskPath -ErrorAction SilentlyContinue | Out-Null
    Start-ScheduledTask -TaskName $script:CanonicalTaskName -TaskPath $script:CanonicalTaskPath -ErrorAction Stop
} catch {
    Exit-Named "TASK_CREATE_FAILED" "could not start canonical task: $($_.Exception.Message)"
}

# Post-install health (30s) + rollback on any miss.
Invoke-PostInstallHealth -PythonExe $PythonExe

Write-Log "=== SUCCESS ==="
Write-Log "  version    : $ver"
Write-Log "  endpoint_id: $($cfg.api.endpoint_id)"
Write-Log "  api.url    : $($cfg.api.url)"
Write-Log "  task       : $($script:CanonicalTaskPath)$($script:CanonicalTaskName) (run-as $script:RunAsUser, running)"
Write-Log "  config     : $script:ConfigPath"
Write-Host "RESULT: OK (0)"
exit $script:Exit.OK
