"""Installer fail-closed config validation (shared by install.ps1 + CLI).

These cover the LOGIC behind the installer's ENROLL_RETURNED_HTTP_URL /
ENROLL_RETURNED_NON_UUID / keyring-only gates without needing Windows,
admin, schtasks, or a live enroll server (those live in the Pester suite,
which requires an isolated VM)."""
from __future__ import annotations

from logicd.installer_cli import (
    validate_enrolled_config,
    ENROLL_RETURNED_HTTP_URL,
    ENROLL_RETURNED_NON_UUID,
    KEY_IN_TOML,
)

UUID = "ca32dd10-d8de-4624-8e19-115027310dba"


def _cfg(url="https://api.ghostlogic.tech", endpoint_id=UUID, key=None):
    api = {"url": url, "endpoint_id": endpoint_id}
    if key is not None:
        api["key"] = key
    return {"api": api}


def test_clean_config_passes():
    assert validate_enrolled_config(_cfg()) is None


def test_http_url_blocked():
    assert validate_enrolled_config(_cfg(url="http://api.ghostlogic.tech")) == ENROLL_RETURNED_HTTP_URL


def test_empty_url_blocked():
    assert validate_enrolled_config(_cfg(url="")) == ENROLL_RETURNED_HTTP_URL


def test_hostname_endpoint_id_blocked():
    assert validate_enrolled_config(_cfg(endpoint_id="HP_ENVY")) == ENROLL_RETURNED_NON_UUID


def test_slashed_hostname_endpoint_id_blocked():
    assert validate_enrolled_config(_cfg(endpoint_id="HP_Envy/logicd")) == ENROLL_RETURNED_NON_UUID


def test_empty_endpoint_id_blocked():
    # The installer requires a UUID (unlike the daemon, which tolerates empty
    # as legacy on-wire-hostname mode). A fresh install must have the server UUID.
    assert validate_enrolled_config(_cfg(endpoint_id="")) == ENROLL_RETURNED_NON_UUID


def test_key_left_in_toml_blocked():
    assert validate_enrolled_config(_cfg(key="gl_agent_leftover")) == KEY_IN_TOML


def test_https_checked_before_uuid():
    # http:// + hostname endpoint_id -> http reported first (matches PS order).
    assert validate_enrolled_config(
        _cfg(url="http://x", endpoint_id="HP_ENVY")
    ) == ENROLL_RETURNED_HTTP_URL
