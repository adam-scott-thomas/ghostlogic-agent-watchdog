"""Config loader. Reads TOML, never writes.

API-key resolution (audit F-WD-003, 2026-05-01):
  Priority order on `Config.load`:
    1. OS keyring entry under service `ghostlogic-agent-watchdog`,
       username `api_key:<endpoint_id>` (or `api_key:default` when no
       endpoint_id is configured yet).
    2. Plain `api.key` literal in the TOML file (legacy / fallback).
    3. KeyError if neither exists.

  The `enroll` command writes to BOTH locations so freshly-enrolled agents
  work whether the keyring is reachable or not; steady-state operation
  prefers the keyring. Legacy `logicd install --legacy-api-key` also writes
  both locations. To migrate an existing agent off plaintext TOML, run
  `python -m logicd migrate-key`.
"""
from __future__ import annotations
import logging
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path

try:
    import keyring as _keyring
except ImportError:  # graceful: fall through to TOML
    _keyring = None  # type: ignore[assignment]

KEYRING_SERVICE = "ghostlogic-agent-watchdog"


class InsecureApiUrlError(ValueError):
    """api.url is not https:// and allow_insecure_url was not set.

    Audit ref: F-WD-019 (2026-05-19). A non-HTTPS endpoint sends the bearer
    token and every event payload in cleartext. We refuse to start rather
    than let production silently regress to http://."""


class InvalidEndpointIdError(ValueError):
    """endpoint_id is set but is not a UUID.

    Audit ref: F-WD-020 (2026-05-20). A hostname-as-endpoint_id (e.g.
    "HP_ENVY") means the enroll writer didn't persist the server-issued
    identity, so batches correlate by the collidable hostname instead of
    the canonical endpoint UUID. Unlike F-WD-019 there is NO override flag —
    a non-UUID endpoint_id is always a bug, never a dev convenience."""


def _keyring_username(endpoint_id: str) -> str:
    return f"api_key:{endpoint_id or 'default'}"


def read_api_key(endpoint_id: str, toml_fallback: str) -> str:
    """Resolve api_key for the given endpoint_id. Prefers keyring."""
    if _keyring is not None:
        try:
            value = _keyring.get_password(KEYRING_SERVICE, _keyring_username(endpoint_id))
            if value:
                return value
        except Exception as e:  # keyring backend missing / locked
            logging.getLogger(__name__).warning(
                "Keyring read failed (%s); falling back to TOML literal", e
            )
    if toml_fallback:
        return toml_fallback
    raise RuntimeError(
        "No API key found in keyring or TOML for endpoint_id="
        f"{endpoint_id!r}. Run `logicd enroll` (or set api.key in the "
        "config file) before starting the daemon."
    )


def write_api_key(endpoint_id: str, api_key: str) -> bool:
    """Persist api_key to keyring. Returns True on success, False if
    the keyring backend is unavailable (caller should still write to
    TOML for compatibility in that case)."""
    if _keyring is None:
        return False
    try:
        _keyring.set_password(KEYRING_SERVICE, _keyring_username(endpoint_id), api_key)
        return True
    except Exception as e:
        logging.getLogger(__name__).warning("Keyring write failed: %s", e)
        return False


def delete_api_key(endpoint_id: str) -> bool:
    if _keyring is None:
        return False
    try:
        _keyring.delete_password(KEYRING_SERVICE, _keyring_username(endpoint_id))
        return True
    except Exception:
        return False


# Defaults are conservative: payloads stay on the machine unless the
# operator explicitly opts in. Redaction patterns cover the obvious
# secret shapes (provider tokens, JWTs, AWS keys, long base64 blobs).
_DEFAULT_REDACT_PATTERNS = (
    r"sk-[A-Za-z0-9_\-]{16,}",                      # OpenAI / Anthropic-style
    r"gl_agent_[A-Za-z0-9_\-]{16,}",                # GhostLogic agent keys
    r"gl_session_[A-Za-z0-9_\-]{16,}",              # GhostLogic session tokens
    r"gl_enroll_[A-Za-z0-9_\-]{16,}",               # GhostLogic enrollment tokens
    r"ghp_[A-Za-z0-9]{20,}",                        # GitHub PATs
    r"github_pat_[A-Za-z0-9_]{20,}",                # GitHub fine-grained
    r"AKIA[0-9A-Z]{16}",                            # AWS access key ID
    r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+",  # JWT-shaped
    r"[A-Za-z0-9+/]{64,}={0,2}",                    # long base64 blobs
)


@dataclass(frozen=True)
class WatchEntry:
    name: str
    adapter: str
    paths: tuple[str, ...]
    sqlite: str | None = None


@dataclass(frozen=True)
class PrivacyConfig:
    """Controls what leaves the machine.

    DISCLOSURE (F-WD-013, 2026-05-19) — read this verbatim:
      Private mode: transcript content is NOT transmitted. File paths,
      session IDs, hostname, OS username, per-line SHA-256 fingerprints,
      event subtype, and tool names ARE transmitted.
    "Private" (include_payload=False) means the *content* of each line
      stays local. It does NOT mean nothing leaves the machine — the
      identity/topology fields above ship unconditionally so the server can
      prove an event existed. (subtype + tool_name extraction lands in P2a;
      named here so the disclosure does not lag the code.)

    include_payload=False (default): adapters strip the parsed JSON payload
      from every event before shipping. Server still receives event_id,
      sha256, byte offsets, line number, source, session id, hostname,
      timestamps — enough to prove the event existed without exposing the
      transcript content.

    redact_patterns: regex patterns. When include_payload=True, the
      payload's serialized form is scanned and matches replaced with
      `[REDACTED:<pattern_index>]`. Default list covers obvious secret
      shapes. Patterns can be added; defaults can be disabled with
      include_default_redactions=False.

    exclude_paths: glob patterns on the source file path. Events from
      files matching ANY pattern are dropped before they ever queue.
      Useful for blanket-excluding a project dir from capture."""

    include_payload: bool = False
    redact_patterns: tuple[str, ...] = ()
    include_default_redactions: bool = True
    exclude_paths: tuple[str, ...] = ()

    @property
    def effective_redact_patterns(self) -> tuple[str, ...]:
        if self.include_default_redactions:
            return _DEFAULT_REDACT_PATTERNS + self.redact_patterns
        return self.redact_patterns


@dataclass(frozen=True)
class Config:
    api_url: str
    api_key: str
    state_dir: Path
    audit_log: Path
    tick_seconds: int
    window_days: int
    max_concurrent_posts: int
    watches: tuple[WatchEntry, ...]
    privacy: PrivacyConfig = field(default_factory=PrivacyConfig)
    heartbeat_seconds: int = 60
    # endpoint_id: server-assigned UUID written to logicd.toml during
    # `logicd enroll`. Empty string for legacy configs that pre-date
    # endpoint isolation v1 (audit F-WD-002, 2026-05-01) — empty string
    # signals "fall back to hostname-only identity on the wire".
    endpoint_id: str = ""
    # allow_insecure_url: opt-in escape hatch for local dev/staging only.
    # Hard-defaults False. When True, a non-https api.url is permitted but
    # every startup logs a WARN. Production must never set this.
    # Audit ref: F-WD-019 (2026-05-19).
    allow_insecure_url: bool = False
    # compress_uploads: gzip the request body and send Content-Encoding: gzip.
    # Hard-defaults False. ONLY enable after the ingest server is deployed with
    # gzip-request support (server_fastapi_v2 GzipRequestMiddleware) — a gzipped
    # POST to a server without it 422s every batch. Audit ref: F-WD-015.
    compress_uploads: bool = False
    # Demo-mode fields (2026-05-04). Populated by `logicd demo-dog`;
    # production `logicd enroll` leaves these at defaults. demo_mode
    # is the load-bearing flag: the daemon prints a "Demo Mode"
    # banner + dashboard URL when it's true, and operators reading
    # logs / configs can tell which mode they're looking at without
    # inspecting the API key prefix.
    demo_mode: bool = False
    demo_tenant: str = ""
    dashboard_url: str = ""

    @staticmethod
    def load(path: str | Path) -> "Config":
        path = Path(path)
        with path.open("rb") as f:
            raw = tomllib.load(f)

        api = raw.get("api", {})
        tick = raw.get("tick", {})
        priv = raw.get("privacy", {})
        demo = raw.get("demo", {})
        watches = tuple(
            WatchEntry(
                name=w["name"],
                adapter=w["adapter"],
                paths=tuple(w["paths"]),
                sqlite=w.get("sqlite"),
            )
            for w in raw.get("watch", [])
        )
        privacy = PrivacyConfig(
            include_payload=bool(priv.get("include_payload", False)),
            redact_patterns=tuple(priv.get("redact_patterns", ())),
            include_default_redactions=bool(priv.get("include_default_redactions", True)),
            exclude_paths=tuple(priv.get("exclude_paths", ())),
        )
        endpoint_id = str(api.get("endpoint_id", ""))

        # F-WD-020 (2026-05-20): if endpoint_id is set it MUST be a UUID. An
        # empty value is allowed (legacy hostname-only-on-the-wire mode); a
        # non-empty non-UUID means the enroll writer persisted a hostname
        # instead of the server-issued identity. No override flag — always a bug.
        if endpoint_id:
            try:
                uuid.UUID(endpoint_id)
            except (ValueError, AttributeError, TypeError):
                raise InvalidEndpointIdError(
                    f"F-WD-020: endpoint_id must be a server-issued UUID (got "
                    f"{endpoint_id!r}). A hostname here means enrollment didn't "
                    "persist the server identity. Re-enroll to fix."
                )

        # F-WD-019 (2026-05-19): refuse non-HTTPS endpoints unless the
        # operator explicitly opts in for dev/staging. Checked before key
        # resolution so a misconfigured prod box fails fast and loud.
        api_url = str(api["url"]).rstrip("/")
        allow_insecure_url = bool(api.get("allow_insecure_url", False))
        if not api_url.lower().startswith("https://"):
            if allow_insecure_url:
                logging.getLogger(__name__).warning(
                    "F-WD-019: api.url=%r is not HTTPS but allow_insecure_url=true. "
                    "The bearer token and every event payload will transit in "
                    "CLEARTEXT. DEV/STAGING ONLY — never set this in production.",
                    api_url,
                )
            else:
                raise InsecureApiUrlError(
                    f"F-WD-019: api.url must use https:// (got {api_url!r}). "
                    "Refusing to start: a non-HTTPS endpoint sends the bearer "
                    "token and every event payload in cleartext. For local "
                    "dev/staging, set `allow_insecure_url = true` under [api] "
                    "to override (this logs a WARN at every startup)."
                )

        # Prefer keyring; fall back to TOML literal. See module docstring.
        # `api.get("key", "")` because TOML may legitimately omit the
        # literal once migrated to keyring.
        resolved_api_key = read_api_key(endpoint_id, str(api.get("key", "")))
        return Config(
            api_url=api_url,
            api_key=resolved_api_key,
            state_dir=Path(raw["state_dir"]).expanduser(),
            audit_log=Path(raw["audit_log"]).expanduser(),
            tick_seconds=int(tick.get("seconds", 600)),
            window_days=int(tick.get("window_days", 7)),
            max_concurrent_posts=int(api.get("max_concurrent_posts", 3)),
            watches=watches,
            privacy=privacy,
            heartbeat_seconds=int(raw.get("heartbeat_seconds", 60)),
            endpoint_id=endpoint_id,
            allow_insecure_url=allow_insecure_url,
            compress_uploads=bool(api.get("compress_uploads", False)),
            demo_mode=bool(demo.get("mode", False)),
            demo_tenant=str(demo.get("tenant", "") or ""),
            dashboard_url=str(demo.get("dashboard_url", "") or ""),
        )
