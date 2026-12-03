"""
apps/api/dependencies/auth.py

Authentication for the main API.

FORGE_AUTH_MODE
  dev       (default) no authentication; every request acts as an admin of the default
            organization. Local development only.
  enforced  Authorization: Bearer <token> is required. The token is either
              * an API key (fobs_...), bound to one project, needs the "api" scope; or
              * a Clerk session JWT for a dashboard user in an active organization.

The legacy FORGE_AUTH_REQUIRED=true is treated as enforced.

When a request names a project (?project_id=), access to that project is checked here; routes
that take project_id in a JSON body call ensure_project() themselves. Row-level security in
Postgres is the second line of defence, not the first.
"""

from __future__ import annotations

import os
import time
from typing import Optional

from fastapi import Depends, HTTPException, Request, status

from packages.tenancy import AuthError, looks_like_key
from packages.tenancy.mode import auth_mode  # noqa: F401  (re-exported for routes)

from .tenancy import DEFAULT_ORG_ID, Principal, ensure_project

_IDENTITY_TTL = 60.0
_identity_cache: dict[tuple[str, str], tuple[tuple[str, str], float]] = {}


def _extract_bearer(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer ") or not auth.removeprefix("Bearer ").strip():
        raise HTTPException(status.HTTP_401_UNAUTHORIZED,
                            detail="Missing or malformed Authorization header. Expected: Bearer <token>",
                            headers={"WWW-Authenticate": "Bearer"})
    return auth.removeprefix("Bearer ").strip()


async def _principal_from_key(request: Request, token: str) -> Principal:
    rec = await request.app.state.key_resolver.resolve(token)
    if rec is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid, expired or revoked API key",
                            headers={"WWW-Authenticate": "Bearer"})
    if not rec.allows("api"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="This API key does not have the 'api' scope")
    return Principal(kind="api_key", org_id=rec.org_id, role="member", plan=rec.plan,
                     project_key=rec.project_key, key_id=rec.key_id, scopes=rec.scopes)


async def _principal_from_clerk(request: Request, token: str) -> Principal:
    verifier = getattr(request.app.state, "clerk", None)
    if verifier is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED,
                            detail="Session tokens are not accepted: Clerk is not configured on this server")
    try:
        identity = verifier.verify(token)
    except AuthError as exc:
        raise HTTPException(exc.status, detail=str(exc), headers={"WWW-Authenticate": "Bearer"})

    ck = (identity.user_id, identity.clerk_org_id)
    cached = _identity_cache.get(ck)
    if cached and cached[1] > time.monotonic() and cached[0][2] == identity.role:
        org_id, plan, _ = cached[0]
    else:
        async with request.app.state.db.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM forge_resolve_clerk_org($1, $2, $3, $4)",
                                      identity.clerk_org_id, identity.org_slug, identity.user_id, identity.role)
        org_id, plan = str(row["r_org_id"]), row["r_plan"]
        if len(_identity_cache) > 10_000:
            _identity_cache.clear()
        _identity_cache[ck] = ((org_id, plan, identity.role), time.monotonic() + _IDENTITY_TTL)
    return Principal(kind="user", org_id=org_id, role=identity.role, plan=plan, user_id=identity.user_id)


async def require_auth(request: Request) -> Principal:
    """Authenticate the request, attach the Principal to request.state, check ?project_id=."""
    existing = getattr(request.state, "principal", None)
    if existing is not None:                       # already authenticated (dependency applied twice)
        return existing

    if auth_mode() == "dev":
        principal = Principal(kind="dev", org_id=DEFAULT_ORG_ID, role="admin", plan="enterprise")
        request.state.principal = principal
        return principal

    token = _extract_bearer(request)
    principal = (await _principal_from_key(request, token) if looks_like_key(token)
                 else await _principal_from_clerk(request, token))
    request.state.principal = principal

    project = request.query_params.get("project_id")
    if project:
        await ensure_project(request, project)
    return principal


async def require_admin(principal: Principal = Depends(require_auth)) -> Principal:
    """Organization admins only (dashboard users; API keys can never manage keys or billing)."""
    if not principal.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Organization admin access required")
    return principal


# Convenience aliases used by routers
AuthDep = Depends(require_auth)
AdminDep = Depends(require_admin)
