"""
apps/api/services/org_service.py

Organization, project, API key, usage and billing-event operations.

Everything that touches tenant data takes a ScopedPool and ALSO filters by org_id explicitly,
so it stays correct even if row-level security is not active (superuser connection in dev).
Cross-tenant steps that have no organization yet (resolving a Clerk org, applying a Stripe
event) go through the SECURITY DEFINER functions from migration 008.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Optional

import asyncpg

from packages.tenancy import Plan, generate_api_key, period_key
from packages.tenancy.plans import next_period_start
from packages.tenancy.usage import UsageMeter, usage_key

MAX_ACTIVE_KEYS_PER_PROJECT = 25


class LimitExceeded(Exception):
    """A plan limit blocks the operation. `.detail` is safe to show the user."""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


def _clean(row) -> dict:
    return dict(row) if row is not None else {}


# ── Organization ──────────────────────────────────────────────────────────────

async def get_org(pool, org_id: str) -> Optional[dict]:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id::text AS id, name, slug, plan, plan_status, "
            "(stripe_customer_id IS NOT NULL) AS has_billing, created_at "
            "FROM organizations WHERE id = $1::uuid", org_id)
    return dict(row) if row else None


async def get_stripe_customer(pool, org_id: str) -> Optional[str]:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT stripe_customer_id FROM organizations WHERE id = $1::uuid", org_id)


# ── Projects ──────────────────────────────────────────────────────────────────

async def list_projects(pool, org_id: str) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id::text AS id, name, slug, key, description, created_at FROM projects "
            "WHERE org_id = $1::uuid ORDER BY created_at DESC", org_id)
    return [dict(r) for r in rows]


async def create_project(pool, org_id: str, org_slug: str, plan: Plan, name: str, slug: str,
                         description: Optional[str]) -> dict:
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"projects:{org_id}")
            if plan.max_projects is not None:
                n = await conn.fetchval("SELECT COUNT(*) FROM projects WHERE org_id = $1::uuid", org_id)
                if n >= plan.max_projects:
                    raise LimitExceeded(
                        f"The {plan.name} plan allows {plan.max_projects} projects. Upgrade to add more.")
            try:
                row = await conn.fetchrow(
                    "INSERT INTO projects (org_id, name, slug, key, description) "
                    "VALUES ($1::uuid, $2, $3, $4, $5) "
                    "RETURNING id::text AS id, name, slug, key, description, created_at",
                    org_id, name, slug, f"{org_slug}_{slug}"[:128], description)
            except asyncpg.UniqueViolationError:
                raise Conflict(f"Project slug {slug!r} already exists")
    return dict(row)


# ── API keys ──────────────────────────────────────────────────────────────────

_KEY_COLS = ("k.id::text AS id, k.key_prefix, k.name, k.scopes, k.last_used_at, k.expires_at, "
             "k.revoked, k.created_at, k.created_by, p.key AS project_key, p.name AS project_name")


async def create_api_key(pool, org_id: str, project_key: str, name: str, scopes: list[str],
                         expires_in_days: Optional[int], created_by: Optional[str]) -> tuple[dict, str]:
    """Create a key for one project. Returns (row, raw_key); the raw key cannot be recovered later."""
    raw, prefix, digest = generate_api_key()
    expires = datetime.now(timezone.utc) + timedelta(days=expires_in_days) if expires_in_days else None
    async with pool.acquire() as conn:
        async with conn.transaction():
            project_id = await conn.fetchval(
                "SELECT id FROM projects WHERE key = $1 AND org_id = $2::uuid", project_key, org_id)
            if project_id is None:
                raise NotFound(f"project {project_key!r} not found")
            active = await conn.fetchval(
                "SELECT COUNT(*) FROM api_keys WHERE project_id = $1 AND NOT revoked", project_id)
            if active >= MAX_ACTIVE_KEYS_PER_PROJECT:
                raise LimitExceeded(f"A project can have at most {MAX_ACTIVE_KEYS_PER_PROJECT} active API keys.")
            key_id = await conn.fetchval(
                "INSERT INTO api_keys (project_id, key_prefix, key_hash, name, scopes, expires_at, created_by) "
                "VALUES ($1, $2, $3, $4, $5::text[], $6, $7) RETURNING id", project_id, prefix, digest, name,
                scopes, expires, created_by)
            row = await conn.fetchrow(f"SELECT {_KEY_COLS} FROM api_keys k JOIN projects p ON p.id = k.project_id "
                                      f"WHERE k.id = $1", key_id)
    return dict(row), raw


async def list_api_keys(pool, org_id: str, project_key: Optional[str] = None) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT {_KEY_COLS} FROM api_keys k JOIN projects p ON p.id = k.project_id "
            f"WHERE p.org_id = $1::uuid AND ($2::text IS NULL OR p.key = $2) "
            f"ORDER BY k.created_at DESC", org_id, project_key)
    return [dict(r) for r in rows]


async def revoke_api_key(pool, org_id: str, key_id: str) -> str:
    """Revoke a key; returns its hash so the caller can drop it from caches."""
    async with pool.acquire() as conn:
        digest = await conn.fetchval(
            "UPDATE api_keys k SET revoked = TRUE FROM projects p "
            "WHERE k.id = $1::uuid AND k.project_id = p.id AND p.org_id = $2::uuid AND NOT k.revoked "
            "RETURNING k.key_hash", key_id, org_id)
    if digest is None:
        raise NotFound("API key not found or already revoked")
    return digest


# ── Usage and limits ──────────────────────────────────────────────────────────

async def eval_runs_in_period(pool, org_id: str, now: Optional[datetime] = None) -> int:
    now = now or datetime.now(timezone.utc)
    start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT COUNT(*) FROM eval_runs r JOIN projects p ON p.key = r.project_id "
            "WHERE p.org_id = $1::uuid AND r.created_at >= $2", org_id, start)


async def check_eval_quota(pool, org_id: str, plan: Plan) -> None:
    if plan.eval_runs_per_month is None:
        return
    used = await eval_runs_in_period(pool, org_id)
    if used >= plan.eval_runs_per_month:
        raise LimitExceeded(f"The {plan.name} plan allows {plan.eval_runs_per_month} eval runs per month "
                            f"({used} used). Upgrade or wait until next month.")


async def usage_snapshot(pool, org_id: str, plan: Plan, meter: Optional[UsageMeter] = None) -> dict:
    now = datetime.now(timezone.utc)
    period = period_key(now)
    async with pool.acquire() as conn:
        stored = await conn.fetchval(
            "SELECT traces FROM usage_monthly WHERE org_id = $1::uuid AND period = $2", org_id, period) or 0
        projects = await conn.fetchval("SELECT COUNT(*) FROM projects WHERE org_id = $1::uuid", org_id)
    live = 0
    if meter is not None:
        try:
            live = await meter.current(org_id)
        except Exception:
            live = 0                      # Redis unavailable: fall back to the flushed value
    evals = await eval_runs_in_period(pool, org_id, now)
    return {
        "period": period, "resets_at": next_period_start(now), "plan": plan.name,
        "traces": {"used": max(int(stored), live), "limit": plan.traces_per_month},
        "eval_runs": {"used": int(evals), "limit": plan.eval_runs_per_month},
        "projects": {"used": int(projects), "limit": plan.max_projects},
    }


async def upsert_usage(conn, org_id: str, period: str, traces: int) -> None:
    """Used by the worker flush: idempotent because the counter is cumulative for the period."""
    await conn.execute(
        "INSERT INTO usage_monthly (org_id, period, traces) VALUES ($1::uuid, $2, $3) "
        "ON CONFLICT (org_id, period) DO UPDATE SET traces = GREATEST(usage_monthly.traces, EXCLUDED.traces), "
        "updated_at = now()", org_id, period, traces)


# ── Stripe events ─────────────────────────────────────────────────────────────

async def apply_stripe_event(pool, event: dict, change) -> tuple[str, Optional[str], list[str]]:
    """
    Apply a plan change exactly once. Returns (outcome, org_id, key_hashes_to_invalidate) where
    outcome is "applied", "duplicate" or "unknown_org". The event id is recorded in the same
    transaction as the change, so a failure rolls both back and Stripe's retry reprocesses it.
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            is_new = await conn.fetchval("SELECT forge_record_stripe_event($1, $2)", event["id"], event["type"])
            if not is_new:
                return "duplicate", None, []
            org_id = await conn.fetchval(
                "SELECT forge_apply_plan_change($1::uuid, $2, $3, $4, $5)",
                change.org_id, change.customer_id, change.plan, change.status, change.subscription_id)
            if org_id is None:
                raise _Rollback()
            hashes = [r[0] for r in await conn.fetch("SELECT forge_org_key_hashes($1::uuid)", org_id)]
    return "applied", str(org_id), hashes


class _Rollback(Exception):
    pass


async def apply_stripe_event_safe(pool, event: dict, change) -> tuple[str, Optional[str], list[str]]:
    try:
        return await apply_stripe_event(pool, event, change)
    except _Rollback:
        return "unknown_org", None, []
