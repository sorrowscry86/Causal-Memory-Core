"""Per-agent token authentication for the hosted Causal Memory Core.

Design goals
------------
* Secure by default: if no agent keys are configured, every protected
  endpoint refuses requests (fail closed) instead of running open.
* Easy to add agents: each agent gets its own random token. Only the
  SHA-256 hash of the token is stored on the server, in one environment
  variable, so adding/revoking an agent is a one-line change.
* Least privilege: every key carries a role.

Key registry format (env ``CMC_AGENT_KEYS``)
-------------------------------------------
Entries separated by commas, semicolons or newlines::

    name:role:sha256hex

``role`` is one of ``read`` < ``write`` < ``admin``. Generate entries with
``python scripts/cmc_agent_token.py <name> --role write``.

Tokens are accepted as ``Authorization: Bearer <token>`` or
``X-API-Key: <token>``. The legacy single ``API_KEY`` variable is still
honoured as an ``admin`` key named ``legacy`` so old clients keep working.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
from dataclasses import dataclass
from typing import Dict, Optional

logger = logging.getLogger("cmc-auth")

ROLE_LEVELS = {"read": 1, "write": 2, "admin": 3}
TOKEN_PREFIX = "cmc_"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")

# Which role each MCP tool / REST action needs.
TOOL_ROLES = {
    "query": "read",
    "query_as_ref": "read",
    "add_event": "write",
    "add_event_chain": "write",
    "run_memory_maintenance": "admin",
}


@dataclass(frozen=True)
class Agent:
    name: str
    role: str

    def can(self, required_role: str) -> bool:
        return ROLE_LEVELS.get(self.role, 0) >= ROLE_LEVELS[required_role]


class KeyRegistryError(ValueError):
    """Raised when CMC_AGENT_KEYS is malformed (fail closed at startup)."""


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_token(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]", "", name.lower())[:16] or "agent"
    return f"{TOKEN_PREFIX}{slug}_{secrets.token_urlsafe(32)}"


def parse_registry(raw: str) -> Dict[str, Agent]:
    """Parse ``name:role:hash`` entries into ``{hash: Agent}``.

    Any malformed entry raises KeyRegistryError, so a typo can never silently
    widen or drop access.
    """
    registry: Dict[str, Agent] = {}
    names = set()
    for chunk in re.split(r"[,;\n]+", raw or ""):
        entry = chunk.strip()
        if not entry or entry.startswith("#"):
            continue
        parts = entry.split(":")
        if len(parts) != 3:
            raise KeyRegistryError("entry must be name:role:sha256hex (got %d fields)" % len(parts))
        name, role, digest = (p.strip() for p in parts)
        digest = digest.lower()
        if not _NAME_RE.match(name):
            raise KeyRegistryError(f"invalid agent name {name!r}")
        if role not in ROLE_LEVELS:
            raise KeyRegistryError(f"invalid role {role!r} for agent {name!r}")
        if not _HASH_RE.match(digest):
            raise KeyRegistryError(f"agent {name!r}: hash must be 64 lowercase hex chars")
        if name in names:
            raise KeyRegistryError(f"duplicate agent name {name!r}")
        if digest in registry:
            raise KeyRegistryError(f"agent {name!r} reuses another agent's token")
        names.add(name)
        registry[digest] = Agent(name=name, role=role)
    return registry


class Authenticator:
    def __init__(self, registry: Dict[str, Agent]):
        self._registry = dict(registry)

    @classmethod
    def from_env(cls) -> "Authenticator":
        registry = parse_registry(os.getenv("CMC_AGENT_KEYS", ""))
        legacy = os.getenv("API_KEY", "").strip()
        if legacy:
            digest = hash_token(legacy)
            if digest not in registry:
                registry[digest] = Agent(name="legacy", role="admin")
        return cls(registry)

    @property
    def configured(self) -> bool:
        return bool(self._registry)

    @property
    def agent_names(self):
        return sorted(a.name for a in self._registry.values())

    def authenticate(self, token: Optional[str]) -> Optional[Agent]:
        if not token:
            return None
        digest = hash_token(token.strip())
        # Constant-time comparison across all entries.
        match: Optional[Agent] = None
        for known, agent in self._registry.items():
            if hmac.compare_digest(known, digest):
                match = agent
        return match


def extract_token(headers) -> Optional[str]:
    """Pull a token from Authorization: Bearer or X-API-Key headers."""
    auth = headers.get("authorization") or ""
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip() or None
    key = headers.get("x-api-key")
    return key.strip() if key else None


# Set by the HTTP server for the duration of each authenticated request so
# the MCP tool handlers can enforce per-tool roles.
import contextvars  # noqa: E402

CURRENT_PRINCIPAL: contextvars.ContextVar[Optional[Agent]] = contextvars.ContextVar(
    "cmc_current_principal", default=None
)
