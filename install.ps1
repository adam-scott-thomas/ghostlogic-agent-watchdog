#Requires -Version 5.1
# Usage: .\install.ps1 -EnrollmentToken "gl_enroll_or_gle_token_here"
[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [string]$EnrollmentToken
)

$ErrorActionPreference = "Stop"
$TaskName = "logicd"
$DisplayName = "GhostLogic Agent Watchdog"
$WheelDirRelative = ".\dist"
$WheelPattern = "ghostlogic_agent_watchdog-*.whl"
$ConfigPath = "C:\ProgramData\GhostLogic\agents\logicd.toml"
$LogPath = "C:\ProgramData\GhostLogic\logs\install.log"
$RunnerLogPath = "C:\ProgramData\GhostLogic\logs\logicd-task.log"
$ApiHost = "api.ghostlogic.tech"

function Write-InstallLog {
    param([string]$Message)
    $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    $line = "[$timestamp] $Message"
    Write-Host $Message
    Add-Content -LiteralPath $LogPath -Value $line -Encoding UTF8
}

function Fail-Install {
    param([string]$Message)
    try {
        Write-InstallLog "FAILURE: $Message"
    } catch {
        Write-Host "FAILURE: $Message"
    }
    Write-Host "FAILURE"
    exit 1
}

try {
    $logDir = Split-Path -Parent $LogPath
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
    "GhostLogic Agent Watchdog installer log" | Set-Content -LiteralPath $LogPath -Encoding UTF8

    $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    $adminRole = [Security.Principal.WindowsBuiltInRole]::Administrator
    if (-not $principal.IsInRole($adminRole)) {
        Fail-Install "Run this installer from an elevated PowerShell session: right-click PowerShell, Run as administrator."
    }

    # F-WD-013: disclose exactly what is transmitted before enrolling.
    Write-Host ""
    Write-Host "=============================== PRIVACY ==============================="
    Write-Host " Private mode: transcript content is NOT transmitted. File paths,"
    Write-Host " session IDs, hostname, OS username, per-line SHA-256 fingerprints,"
    Write-Host " event subtype, and tool names ARE transmitted."
    Write-Host " Transport is HTTPS-only. Set include_payload=true in the config to"
    Write-Host " ship full transcript bodies (scanned by redaction patterns)."
    Write-Host "======================================================================"
    Write-Host ""

    if ([string]::IsNullOrWhiteSpace($EnrollmentToken)) {
        $EnrollmentToken = Read-Host "Paste GhostLogic enrollment token"
    }
    if ([string]::IsNullOrWhiteSpace($EnrollmentToken)) {
        Fail-Install "Enrollment token is required."
    }

    $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pythonCommand) {
        Fail-Install "Python 3.11 or newer was not found on PATH."
    }
    $PythonExe = $pythonCommand.Source

    $versionOutput = & $PythonExe -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}'); raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
    if ($LASTEXITCODE -ne 0) {
        Fail-Install "Python 3.11 or newer is required. Found: $versionOutput"
    }
    Write-InstallLog "Using Python $versionOutput at $PythonExe"

    $wheelDir = Join-Path -Path $PSScriptRoot -ChildPath $WheelDirRelative
    # Resolve the newest matching wheel rather than a pinned version, so the
    # installer keeps working across version bumps (was pinned to a stale
    # 0.3.0 reference). Newest by LastWriteTime wins.
    $wheelFile = Get-ChildItem -Path $wheelDir -Filter $WheelPattern -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $wheelFile) {
        Fail-Install "No wheel matching '$WheelPattern' found in: $wheelDir"
    }
    $wheelPath = $wheelFile.FullName

    Write-InstallLog "Installing bundled wheel: $($wheelFile.Name)"
    & $PythonExe -m pip install --upgrade --force-reinstall $wheelPath *>> $LogPath
    if ($LASTEXITCODE -ne 0) {
        Fail-Install "Wheel install failed. See $LogPath"
    }

    Write-InstallLog "Running enrollment."
    # Required enroll command: logicd enroll --token <token> --endpoint-name $env:COMPUTERNAME --agent-id logicd
    $enrollOutput = & logicd enroll --token $EnrollmentToken --endpoint-name $env:COMPUTERNAME --agent-id logicd 2>&1
    $enrollExit = $LASTEXITCODE
    $agentKeyPrefix = "gl" + "_agent_"
    $agentKeyPattern = [regex]::Escape($agentKeyPrefix) + "\S+"
    foreach ($line in $enrollOutput) {
        Add-Content -LiteralPath $LogPath -Value (($line | Out-String).TrimEnd() -replace $agentKeyPattern, "[REDACTED_AGENT_KEY]") -Encoding UTF8
    }
    if ($enrollExit -ne 0) {
        Fail-Install "Enrollment failed. See $LogPath"
    }

    if (-not (Test-Path -LiteralPath $ConfigPath)) {
        Fail-Install "Expected config was not written: $ConfigPath"
    }
    Write-InstallLog "Verified config exists: $ConfigPath"

    $existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existingTask) {
        Write-InstallLog "Existing scheduled task found; stopping and recreating $TaskName."
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }

    $escapedPython = $PythonExe.Replace("'", "''")
    $escapedConfig = $ConfigPath.Replace("'", "''")
    $escapedRunnerLog = $RunnerLogPath.Replace("'", "''")
    $taskCommand = "& '$escapedPython' -m logicd run --config '$escapedConfig' *>> '$escapedRunnerLog'"
    $taskAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -Command `"$taskCommand`""
    $taskTrigger = New-ScheduledTaskTrigger -AtStartup
    $taskPrincipal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
    $taskSettings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)

    Write-InstallLog "Registering startup scheduled task: $TaskName ($DisplayName)."
    Register-ScheduledTask -TaskName $TaskName -Action $taskAction -Trigger $taskTrigger -Principal $taskPrincipal -Settings $taskSettings -Description $DisplayName -Force *>> $LogPath | Out-Null

    Write-InstallLog "Starting scheduled task."
    Start-ScheduledTask -TaskName $TaskName

    Start-Sleep -Seconds 8
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    if ($task.State -ne "Running") {
        $taskInfo = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue
        Fail-Install "logicd task is not running. State: $($task.State). LastTaskResult: $($taskInfo.LastTaskResult)"
    }
    Write-InstallLog "logicd task is running."

    Write-InstallLog "Waiting briefly for startup heartbeat and API connection."
    Start-Sleep -Seconds 15
    $apiReachable = $false
    try {
        $tcp = Test-NetConnection -ComputerName $ApiHost -Port 443 -WarningAction SilentlyContinue
        $apiReachable = [bool]$tcp.TcpTestSucceeded
    } catch {
        Write-InstallLog "WARN: API reachability probe errored: $($_.Exception.Message)"
    }
    if (-not $apiReachable) {
        Fail-Install "logicd task is running, but $ApiHost:443 was not reachable from this host."
    }
    Write-InstallLog "API endpoint reachable: $ApiHost:443. Startup heartbeat is queued by logicd run."

    Write-InstallLog "CONNECTED"
    Write-Host "CONNECTED"
    exit 0
} catch {
    Fail-Install $_.Exception.Message
}
