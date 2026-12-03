"""
apps/api/dependencies/tenancy.py

Per-request tenancy: the Principal, a connection pool wrapper that scopes every connection to the
caller's organization (for row-level security), and project access checks.

ScopedPool sets the session setting `app.org_id` when a connection is acquired and clears it
before the connection goes back to the pool, so a pooled connection can never carry one tenant's
scope into another request. It needs a session-level connection: do NOT put the API behind a
transaction-mode pooler (pgbouncer in transaction mode, Supabase pooler on port 6543). Use a
direct connection or session mode.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

from fastapi import HTTPException, Request

from packages.tenancy.scope import ScopedPool  # noqa: F401  (re-exported)

DEFAULT_ORG_ID = "00000000-0000-0000-0000-000000000001"
_PROJECT_TTL = 60.0
_project_cache: dict[tuple[str, str], float] = {}


@dataclass(frozen=True)
class Principal:
    kind: str                           # "dev" | "user" | "api_key"
    org_id: str
    role: str = "member"                # "admin" | "member"
    plan: str = "free"
    user_id: Optional[str] = None
    project_key: Optional[str] = None   # API keys are bound to exactly one project
    key_id: Optional[str] = None
    scopes: tuple[str, ...] = ()

    @property
    def is_admin(self) -> bool:
        return self.kind in ("user", "dev") and self.role == "admin"


def principal_of(request: Request) -> Principal:
    p = getattr(request.state, "principal", None)
    if p is None:
        raise HTTPException(status_code=500, detail="authentication dependency did not run")
    return p


def scoped_db(request: Request) -> ScopedPool:
    """The request's database handle, scoped to the caller's organization."""
    return ScopedPool(request.app.state.db, principal_of(request).org_id)


async def ensure_project(request: Request, project_key: str) -> None:
    """404 unless `project_key` belongs to the caller's organization (and API key's project)."""
    p = principal_of(request)
    if p.kind == "dev":
        return
    if p.kind == "api_key" and p.project_key != project_key:
        raise HTTPException(status_code=403,
                            detail=f"this API key is for project {p.project_key!r}, not {project_key!r}")
    ck = (p.org_id, project_key)
    now = time.monotonic()
    if _project_cache.get(ck, 0) > now:
        return
    async with request.app.state.db.acquire() as conn:
        ok = await conn.fetchval(
            "SELECT 1 FROM projects WHERE key = $1 AND org_id = $2::uuid", project_key, p.org_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"project {project_key!r} not found")
    if len(_project_cache) > 10_000:
        _project_cache.clear()
    _project_cache[ck] = now + _PROJECT_TTL


async def rls_problems(pool) -> list[str]:
    """
    Reasons row-level security would NOT protect tenants for this connection's role (empty list
    means it does). Superusers, BYPASSRLS roles and table owners are exempt from RLS.
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT r.rolsuper, r.rolbypassrls, current_user AS name, "
            "COALESCE((SELECT t.tableowner = current_user FROM pg_tables t "
            "           WHERE t.schemaname = 'public' AND t.tablename = 'spans'), FALSE) AS owns_tables, "
            "EXISTS (SELECT 1 FROM pg_class c WHERE c.relname = 'spans' AND c.relrowsecurity) AS rls_on "
            "FROM pg_roles r WHERE r.rolname = current_user")
    problems = []
    if row["rolsuper"]:
        problems.append(f"role {row['name']!r} is a superuser")
    if row["rolbypassrls"]:
        problems.append(f"role {row['name']!r} has BYPASSRLS")
    if row["owns_tables"]:
        problems.append(f"role {row['name']!r} owns the tables")
    if not row["rls_on"]:
        problems.append("row-level security is not enabled (migration 008 not applied?)")
    return problems
