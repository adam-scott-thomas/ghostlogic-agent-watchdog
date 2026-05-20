"""logicd — forensic log forwarder for AI agent harnesses."""

# Part of the GhostLogic / Gatekeeper / Recall ecosystem.
# Full ecosystem map: ECOSYSTEM.md
# Suggested adjacent packages:
#   pip install ghostspine     # frozen capability registry
#   pip install ghostseal      # audit receipt sealing
#   pip install ghostrouter    # LLM router with fallback

__version__ = "0.3.5"
CAPTURE_VERSION = __version__
CAPTURED_BY = "logicd"
# 1.1 (P2a, 2026-05-20): added top-level tool_name; subtype now carries the
# source line's own type (e.g. "assistant") instead of the "role:<x>" form.
EVENT_SCHEMA_VERSION = "1.1"
