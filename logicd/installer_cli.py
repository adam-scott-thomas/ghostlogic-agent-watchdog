"""`logicd-installer` - cross-platform front door to the productized installer.

On Windows it invokes the bundled install.ps1 (elevation, single canonical
\\logicd task, dual-launcher detection, health checks). On macOS/Linux it
points the operator at `logicd enroll` + the platform service manager.

The fail-closed config validation (`validate_enrolled_config`) is shared logic
so the Python and PowerShell surfaces agree on what an unsafe install looks
like. Audit refs: F-WD-019 (https), F-WD-020 (UUID endpoint_id), F-WD-021
(single canonical launcher)."""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import uuid
from pathlib import Path


# Installer error-code names shared with install.ps1's $script:Exit table.
ENROLL_RETURNED_HTTP_URL = "ENROLL_RETURNED_HTTP_URL"
ENROLL_RETURNED_NON_UUID = "ENROLL_RETURNED_NON_UUID"
KEY_IN_TOML = "KEY_IN_TOML"


def validate_enrolled_config(cfg: dict) -> str | None:
    """Return an installer error-code name if the enrolled config is unsafe,
    else None. Mirrors install.ps1's post-enroll fail-closed checks:

      - api.url must be https://            -> ENROLL_RETURNED_HTTP_URL
      - endpoint_id must be a UUID          -> ENROLL_RETURNED_NON_UUID
      - api.key must not remain in the TOML -> KEY_IN_TOML (keyring-only)
    """
    api = cfg.get("api", {}) if isinstance(cfg, dict) else {}
    url = str(api.get("url", ""))
    if not url.lower().startswith("https://"):
        return ENROLL_RETURNED_HTTP_URL
    endpoint_id = str(api.get("endpoint_id", ""))
    try:
        uuid.UUID(endpoint_id)
    except (ValueError, AttributeError, TypeError):
        return ENROLL_RETURNED_NON_UUID
    if api.get("key"):
        return KEY_IN_TOML
    return None


def _bundled_install_ps1() -> Path | None:
    p = Path(__file__).resolve().parent / "install.ps1"
    return p if p.exists() else None


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="logicd-installer",
        description="Install/uninstall the GhostLogic Agent Watchdog (Windows).",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    inst = sub.add_parser("install", help="Install or upgrade the daemon (idempotent).")
    inst.add_argument("--token", help="Enrollment token (gle_...). Required for fresh/--reenroll.")
    inst.add_argument("--force-remove-existing", action="store_true",
                      help="Migrate: remove non-canonical launchers (F-WD-021), then install.")
    inst.add_argument("--dry-run", action="store_true",
                      help="Run pre-install checks + print intended actions; change nothing.")
    inst.add_argument("--reenroll", action="store_true",
                      help="Force re-enrollment even if a healthy enrolled install exists.")
    inst.add_argument("--data-dir", help="Override the platform data directory.")

    un = sub.add_parser("uninstall", help="Remove the daemon (preserves keyring + audit.log).")
    un.add_argument("--data-dir", help="Override the platform data directory.")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    if sys.platform != "win32":
        print(
            "logicd-installer is Windows-only. On macOS/Linux:\n"
            "  python -m logicd enroll --token gle_... --api-url https://api.ghostlogic.tech\n"
            "  then register the printed launchd/systemd unit.",
            file=sys.stderr,
        )
        return 2

    ps1 = _bundled_install_ps1()
    if not ps1:
        print("ERROR: bundled install.ps1 not found in the installed package.", file=sys.stderr)
        return 1

    pwsh = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
    cmd = [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1)]
    if args.cmd == "uninstall":
        cmd.append("-Uninstall")
        if args.data_dir:
            cmd += ["-DataDir", args.data_dir]
    else:
        if args.token:
            cmd += ["-Token", args.token]
        if args.force_remove_existing:
            cmd.append("-ForceRemoveExisting")
        if args.dry_run:
            cmd.append("-DryRun")
        if args.reenroll:
            cmd.append("-Reenroll")
        if args.data_dir:
            cmd += ["-DataDir", args.data_dir]

    return subprocess.call(cmd)


if __name__ == "__main__":
    sys.exit(main())
