"""Minimal built-in vcL2L helpers.

The full vcL2L library lives outside this repository (on the author's
workstation). Cloud deployments cannot import it, which previously made
``query_as_ref`` return ``vcl2l_unavailable`` on every call. This module
provides a small, dependency-free ``make_ref`` so the CMC tools work everywhere. Chain *validation* still requires the real library. When the real library is importable it
is preferred (see ``causal_memory_core``).
"""

from __future__ import annotations

VALID_STALENESS = {"fresh", "stale", "unknown"}
LOCATOR_MAX = 256


def make_ref(
    ref_id: str,
    ref_type: str,
    locator: str,
    resolved: bool = True,
    staleness: str = "fresh",
) -> dict:
    """Build a CONTEXT_REF ref dict compatible with vcL2L ``make_ref``."""
    if not isinstance(ref_id, str) or not ref_id.strip():
        raise ValueError("ref_id must be a non-empty string")
    if staleness not in VALID_STALENESS:
        raise ValueError(f"staleness must be one of {sorted(VALID_STALENESS)}")
    return {
        "ref_id": ref_id,
        "ref_type": ref_type,
        "locator": str(locator)[:LOCATOR_MAX],
        "resolved": bool(resolved),
        "staleness": staleness,
    }
