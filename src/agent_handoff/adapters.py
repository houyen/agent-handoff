"""Adapter capability table.

Core logic checks capabilities rather than adapter names so additional transports
can share profile, live-session, or workspace behaviour without pretending to be Orca.
"""

from __future__ import annotations

from .errors import InvalidInput

CAPABILITIES: dict[str, frozenset[str]] = {
    "orca-orchestration": frozenset({"profiles", "workspace"}),
    "orca-terminal": frozenset({"live_sessions"}),
    "subprocess": frozenset({"profiles"}),
}

HOST_ADAPTERS: dict[str, str] = {
    "orca": "orca-orchestration",
    "subprocess": "subprocess",
}


def has_capability(adapter: str, capability: str) -> bool:
    """Return True if the named adapter declares the given capability; unknown adapters return False."""
    if not isinstance(adapter, str):
        return False
    return capability in CAPABILITIES.get(adapter, frozenset())


def adapters_with_capability(capability: str) -> tuple[str, ...]:
    """Return all adapter names that declare the given capability."""
    return tuple(name for name, caps in CAPABILITIES.items() if capability in caps)


def adapter_for_profile(profile) -> str:
    """Return the transport adapter name for an agent profile's host."""
    host = getattr(profile, "host", None)
    if host not in HOST_ADAPTERS:
        raise InvalidInput(f"unsupported profile host: {host!r}")
    return HOST_ADAPTERS[host]
