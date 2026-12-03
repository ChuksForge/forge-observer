"""packages/tenancy/mode.py: authentication mode shared by the API and the ingest service."""

from __future__ import annotations

import os


def auth_mode() -> str:
    """
    "dev"       no authentication; everything belongs to the default organization (local development).
    "enforced"  API keys (and Clerk session tokens on the API) are required; usage is metered.

    FORGE_AUTH_MODE selects it. The legacy FORGE_AUTH_REQUIRED=true means enforced.
    """
    mode = os.getenv("FORGE_AUTH_MODE", "").lower()
    if mode in ("dev", "enforced"):
        return mode
    return "enforced" if os.getenv("FORGE_AUTH_REQUIRED", "false").lower() == "true" else "dev"
