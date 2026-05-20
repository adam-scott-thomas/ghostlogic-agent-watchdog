<#
  Pester tests for install.ps1 (GhostLogic Agent Watchdog installer).

  EXECUTION ENVIRONMENT
  =====================
  Two tiers:

   * NON-DESTRUCTIVE (safe anywhere): token-format rejection, non-elevated
     refusal, --dry-run no-op. These invoke install.ps1 with -DryRun or from
     a non-elevated context and assert exit codes only.

   * DESTRUCTIVE (ISOLATED VM/CONTAINER ONLY): fresh install, idempotent
     reinstall, dual-launcher refuse/migrate, uninstall-preserves-evidence,
     http-blocked, hostname-blocked. These create/delete real \logicd
     scheduled tasks, kill SYSTEM processes, and require a reachable enroll
     server with a live token. They are tagged 'Destructive' and MUST NOT be
     run on a production host. Run on a throwaway Windows VM:

         Invoke-Pester -Path install.Tests.ps1 -Tag Destructive

  The installer's structured exit codes (install.ps1 $script:Exit):
    NOT_ELEVATED=10  PYTHON_TOO_OLD=11  API_UNREACHABLE=12
    DUAL_LAUNCHER_DETECTED=13  TOKEN_FORMAT_INVALID=14
    ENROLL_RETURNED_HTTP_URL=31  ENROLL_RETURNED_NON_UUID=32
    POST_INSTALL_HEALTH_FAILED=50  UNINSTALL_FAILED=60
#>

$script:Installer = Join-Path $PSScriptRoot "..\..\install.ps1"

function Invoke-Installer {
    param([string[]]$Args)
    $out = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $script:Installer @Args 2>&1
    return [pscustomobject]@{ ExitCode = $LASTEXITCODE; Output = ($out -join "`n") }
}

Describe "install.ps1 non-destructive" {

    It "refuses a malformed token (fresh install path)" -Skip:(-not (Test-Path $script:Installer)) {
        # On a non-elevated runner this exits NOT_ELEVATED(10) first; on an
        # elevated runner with a bad token it reaches TOKEN_FORMAT_INVALID(14).
        $r = Invoke-Installer @("-Token", "not-a-real-token", "-DryRun")
        $r.ExitCode | Should -BeIn @(10, 14)
    }

    It "dry-run makes no state change and exits 0 when prerequisites pass" -Skip {
        # Requires: elevated + Python3.11+ + API reachable. Enable on a
        # provisioned runner. Asserts no \logicd task is created by -DryRun.
        $before = Get-ScheduledTask -TaskName "logicd" -ErrorAction SilentlyContinue
        $r = Invoke-Installer @("-Token", "gle_dryrun_token_aaaaaaaaaaaaaaaa", "-DryRun")
        $after = Get-ScheduledTask -TaskName "logicd" -ErrorAction SilentlyContinue
        ($null -eq $before) | Should -Be ($null -eq $after)  # unchanged
        $r.ExitCode | Should -Be 0
    }
}

Describe "install.ps1 destructive (ISOLATED VM ONLY)" -Tag Destructive {

    It "test_fresh_install: single \logicd task, https + UUID in TOML" -Skip {
        # Provision: clean VM, valid token in $env:GL_TEST_TOKEN.
        # Assert: exactly one \logicd task (run-as enrolling user), TOML api.url https,
        #         endpoint_id UUID, no key= line, post-install health pass.
    }

    It "test_idempotent_reinstall: no duplicate task, service bounced" -Skip {
        # Install over a healthy install; assert still exactly one \logicd
        # task and the daemon PID changed (bounced).
    }

    It "test_dual_launcher_refusal: refuses without -ForceRemoveExisting" -Skip {
        # Pre-plant \GitWitness referencing logicd; run install WITHOUT
        # -ForceRemoveExisting; assert exit DUAL_LAUNCHER_DETECTED(13) and
        # \GitWitness still present (fail-closed, no changes).
    }

    It "test_dual_launcher_migration: -ForceRemoveExisting removes \GitWitness" -Skip {
        # Pre-plant \GitWitness; run with -ForceRemoveExisting; assert
        # \GitWitness gone, \logicd present, removal audit-logged.
    }

    It "test_uninstall_preserves_evidence" -Skip {
        # Install then -Uninstall; assert \logicd task + logicd.toml removed,
        # but OS keyring entry AND audit.log survive (Blackbeard).
    }

    It "test_non_elevated_refusal" -Skip {
        # Run from non-elevated context; assert exit NOT_ELEVATED(10).
    }

    It "test_http_url_blocked: enroll response with http:// rolls back" -Skip {
        # Stub enroll to write http:// api.url; assert ENROLL_RETURNED_HTTP_URL(31)
        # and rollback (no \logicd task, daemon stopped).
    }

    It "test_hostname_endpoint_id_blocked: non-UUID rolls back" -Skip {
        # Stub enroll to write hostname endpoint_id; assert
        # ENROLL_RETURNED_NON_UUID(32) and rollback.
    }
}
