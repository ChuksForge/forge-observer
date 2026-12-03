"""
tests/tenancy/test_tenancy_postgres.py

Tenant isolation against a REAL Postgres, connecting as the actual restricted `forge_app` login
role (not by pretending). Skipped unless FORGE_TEST_DATABASE_URL points at a database with
migrations 001-008 applied, owned by a privileged role.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

DSN = os.getenv("FORGE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="FORGE_TEST_DATABASE_URL not set")
APP_PASSWORD = "forge-app-test-pw"


def app_dsn() -> str:
    u = urlsplit(DSN)
    host = u.netloc.rsplit("@", 1)[-1]
    return urlunsplit((u.scheme, f"forge_app:{APP_PASSWORD}@{host}", u.path, u.query, u.fragment))


@pytest.fixture
async def owner():
    import asyncpg
    p = await asyncpg.create_pool(DSN, min_size=1, max_size=6)
    async with p.acquire() as c:
        await c.execute(f"ALTER ROLE forge_app WITH LOGIN PASSWORD '{APP_PASSWORD}'")
    yield p
    await p.close()


@pytest.fixture
async def app():
    """Pool that logs in as forge_app. Skips cleanly if the role cannot log in."""
    import asyncpg
    p = await asyncpg.create_pool(app_dsn(), min_size=1, max_size=6)
    yield p
    await p.close()


class Tenant:
    def __init__(self, org_id, slug, project_key, project_id):
        self.org_id, self.slug, self.project_key, self.project_id = org_id, slug, project_key, project_id


async def make_tenant(owner, plan="free") -> Tenant:
    slug = f"t{uuid.uuid4().hex[:8]}"
    async with owner.acquire() as c:
        org_id = str(await c.fetchval(
            "INSERT INTO organizations (name, slug, plan) VALUES ($1, $1, $2) RETURNING id", slug, plan))
        key = f"{slug}_main"
        pid = str(await c.fetchval(
            "INSERT INTO projects (org_id, name, slug, key) VALUES ($1::uuid, 'Main', 'main', $2) RETURNING id",
            org_id, key))
    return Tenant(org_id, slug, key, pid)


async def add_span(owner, project_key, hours_ago=1):
    sid = str(uuid.uuid4())
    async with owner.acquire() as c:
        await c.execute(
            "INSERT INTO spans (span_id, trace_id, project_id, name, kind, status, model, provider, started_at) "
            "VALUES ($1,$2,$3,'n','llm','ok','m','x',$4)", sid, str(uuid.uuid4()), project_key,
            datetime.now(timezone.utc) - timedelta(hours=hours_ago))
    return sid


def scoped(pool, org_id):
    from packages.tenancy import ScopedPool
    return ScopedPool(pool, org_id)


# ── isolation ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_connected_role_is_really_unprivileged(owner, app):
    from apps.api.dependencies.tenancy import rls_problems
    assert await rls_problems(app) == []
    assert any("superuser" in p or "owns" in p for p in await rls_problems(owner))


@pytest.mark.asyncio
async def test_each_org_sees_only_its_own_rows(owner, app):
    a, b = await make_tenant(owner), await make_tenant(owner)
    sa, sb = await add_span(owner, a.project_key), await add_span(owner, b.project_key)

    for me, other, mine, theirs in ((a, b, sa, sb), (b, a, sb, sa)):
        async with scoped(app, me.org_id).acquire() as c:
            ids = {r["span_id"] for r in await c.fetch("SELECT span_id FROM spans")}
            assert mine in ids and theirs not in ids
            assert {r["key"] for r in await c.fetch("SELECT key FROM projects")} == {me.project_key}
            assert {r["slug"] for r in await c.fetch("SELECT slug FROM organizations")} == {me.slug}


@pytest.mark.asyncio
async def test_no_scope_means_no_rows_fail_closed(owner, app):
    t = await make_tenant(owner)
    await add_span(owner, t.project_key)
    async with app.acquire() as c:                       # connected as forge_app but never scoped
        assert await c.fetchval("SELECT COUNT(*) FROM spans") == 0
        assert await c.fetchval("SELECT COUNT(*) FROM projects") == 0
        assert await c.fetchval("SELECT COUNT(*) FROM organizations") == 0


@pytest.mark.asyncio
async def test_scope_does_not_leak_to_the_next_user_of_a_pooled_connection(owner):
    import asyncpg
    t = await make_tenant(owner)
    await add_span(owner, t.project_key)
    pool = await asyncpg.create_pool(app_dsn(), min_size=1, max_size=1)      # force connection reuse
    try:
        async with scoped(pool, t.org_id).acquire() as c:
            assert await c.fetchval("SELECT COUNT(*) FROM spans") == 1
        async with pool.acquire() as c:                                      # next request, unscoped
            assert await c.fetchval("SELECT COUNT(*) FROM spans") == 0
            assert await c.fetchval("SELECT current_setting('app.org_id', true)") in (None, "")
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_cross_tenant_write_is_refused(owner, app):
    import asyncpg
    a, b = await make_tenant(owner), await make_tenant(owner)
    async with scoped(app, a.org_id).acquire() as c:
        with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
            await c.execute(
                "INSERT INTO spans (span_id, trace_id, project_id, name, kind, status, started_at) "
                "VALUES ($1,$2,$3,'n','llm','ok',now())", str(uuid.uuid4()), str(uuid.uuid4()), b.project_key)
        with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
            await c.execute("INSERT INTO projects (org_id, name, slug, key) VALUES ($1::uuid,'x','x',$2)",
                            b.org_id, f"{b.slug}_stolen")


@pytest.mark.asyncio
async def test_cross_tenant_update_and_delete_touch_nothing(owner, app):
    a, b = await make_tenant(owner), await make_tenant(owner)
    sb = await add_span(owner, b.project_key)
    async with scoped(app, a.org_id).acquire() as c:
        assert await c.execute("UPDATE spans SET name='pwned' WHERE span_id=$1", sb) == "UPDATE 0"
        assert await c.execute("DELETE FROM spans WHERE span_id=$1", sb) == "DELETE 0"
        assert await c.execute("UPDATE organizations SET plan='enterprise' WHERE id=$1::uuid", b.org_id) == "UPDATE 0"
    async with owner.acquire() as c:
        assert await c.fetchval("SELECT name FROM spans WHERE span_id=$1", sb) == "n"


@pytest.mark.asyncio
async def test_prompt_versions_and_id_lookups_are_isolated(owner, app):
    from apps.api.services import prompt_service as svc
    a, b = await make_tenant(owner), await make_tenant(owner)
    row_b, _ = await svc.register_version(owner, b.project_key, "bot", "secret prompt")
    assert await svc.get_version(scoped(app, a.org_id), row_b["id"]) is None          # id-based lookup
    assert (await svc.get_version(scoped(app, b.org_id), row_b["id"]))["content"] == "secret prompt"
    assert await svc.list_prompts(scoped(app, a.org_id), b.project_key) == []


@pytest.mark.asyncio
async def test_tables_without_project_id_follow_their_parent(owner, app):
    a, b = await make_tenant(owner), await make_tenant(owner)
    sb = await add_span(owner, b.project_key)
    async with owner.acquire() as c:
        await c.execute("INSERT INTO scoring_jobs (span_id, score) VALUES ($1, 0.9)", sb)
        suite = await c.fetchval("INSERT INTO eval_suites (project_id, name) VALUES ($1,'s') RETURNING id", b.project_key)
        run = await c.fetchval("INSERT INTO eval_runs (suite_id, project_id) VALUES ($1,$2) RETURNING id", suite, b.project_key)
        await c.execute("INSERT INTO eval_cases (run_id, case_id) VALUES ($1,'c1')", run)
    async with scoped(app, a.org_id).acquire() as c:
        assert await c.fetchval("SELECT COUNT(*) FROM scoring_jobs") == 0
        assert await c.fetchval("SELECT COUNT(*) FROM eval_cases") == 0
        assert await c.fetchval("SELECT COUNT(*) FROM eval_runs") == 0
    async with scoped(app, b.org_id).acquire() as c:
        assert await c.fetchval("SELECT COUNT(*) FROM scoring_jobs") == 1
        assert await c.fetchval("SELECT COUNT(*) FROM eval_cases") == 1


@pytest.mark.asyncio
async def test_api_keys_and_cache_are_isolated(owner, app):
    from apps.api.services import org_service as svc
    a, b = await make_tenant(owner), await make_tenant(owner)
    await svc.create_api_key(owner, b.org_id, b.project_key, "k", ["ingest"], None, "u")
    assert await svc.list_api_keys(scoped(app, a.org_id), a.org_id) == []
    async with owner.acquire() as c:
        await c.execute("INSERT INTO llm_cache (project_id, model, scope_hash, prompt_hash, prompt, response, "
                        "embedding, expires_at) VALUES ($1,'m',$2,$2,'p','r',$3::vector, now()+interval '1 day')",
                        b.project_key, "a" * 64, "[" + ",".join(["0.1"] * 256) + "]")
    async with scoped(app, a.org_id).acquire() as c:
        assert await c.fetchval("SELECT COUNT(*) FROM llm_cache") == 0


# ── API keys ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_key_lifecycle_create_resolve_expire_revoke(owner):
    from apps.api.services import org_service as svc
    from packages.tenancy import hash_key
    from packages.tenancy.pg import make_key_fetch
    t = await make_tenant(owner)
    fetch = make_key_fetch(owner)

    row, raw = await svc.create_api_key(owner, t.org_id, t.project_key, "prod", ["ingest", "api"], None, "user_1")
    rec = await fetch(hash_key(raw))
    assert (rec.org_id, rec.project_key, rec.plan, set(rec.scopes)) == (t.org_id, t.project_key, "free", {"ingest", "api"})
    assert row["key_prefix"] == raw[:12] and "key_hash" not in row

    digest = await svc.revoke_api_key(owner, t.org_id, row["id"])
    assert digest == hash_key(raw) and await fetch(digest) is None
    with pytest.raises(svc.NotFound):
        await svc.revoke_api_key(owner, t.org_id, row["id"])                      # already revoked

    _, raw2 = await svc.create_api_key(owner, t.org_id, t.project_key, "temp", ["ingest"], 1, None)
    async with owner.acquire() as c:
        await c.execute("UPDATE api_keys SET expires_at = now() - interval '1 minute' WHERE key_hash = $1", hash_key(raw2))
    assert await fetch(hash_key(raw2)) is None


@pytest.mark.asyncio
async def test_cannot_mint_or_revoke_keys_across_organizations(owner):
    from apps.api.services import org_service as svc
    a, b = await make_tenant(owner), await make_tenant(owner)
    with pytest.raises(svc.NotFound):
        await svc.create_api_key(owner, a.org_id, b.project_key, "x", ["ingest"], None, None)
    row, _ = await svc.create_api_key(owner, b.org_id, b.project_key, "k", ["ingest"], None, None)
    with pytest.raises(svc.NotFound):
        await svc.revoke_api_key(owner, a.org_id, row["id"])


@pytest.mark.asyncio
async def test_key_cap_per_project(owner):
    from apps.api.services import org_service as svc
    t = await make_tenant(owner)
    for i in range(svc.MAX_ACTIVE_KEYS_PER_PROJECT):
        await svc.create_api_key(owner, t.org_id, t.project_key, f"k{i}", ["ingest"], None, None)
    with pytest.raises(svc.LimitExceeded):
        await svc.create_api_key(owner, t.org_id, t.project_key, "one-too-many", ["ingest"], None, None)


@pytest.mark.asyncio
async def test_last_used_is_updated_but_throttled(owner):
    from apps.api.services import org_service as svc
    from packages.tenancy import hash_key
    t = await make_tenant(owner)
    _, raw = await svc.create_api_key(owner, t.org_id, t.project_key, "k", ["ingest"], None, None)
    async with owner.acquire() as c:
        await c.fetch("SELECT * FROM forge_lookup_api_key($1)", hash_key(raw))
        first = await c.fetchval("SELECT last_used_at FROM api_keys WHERE key_hash=$1", hash_key(raw))
        await c.fetch("SELECT * FROM forge_lookup_api_key($1)", hash_key(raw))
        second = await c.fetchval("SELECT last_used_at FROM api_keys WHERE key_hash=$1", hash_key(raw))
    assert first is not None and second == first


# ── projects, limits, usage ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_project_limit_follows_the_plan(owner):
    from apps.api.services import org_service as svc
    from packages.tenancy import DEFAULT_PLANS
    t = await make_tenant(owner, plan="free")                        # already has 1 project
    free = DEFAULT_PLANS["free"]
    for i in range(free.max_projects - 1):
        p = await svc.create_project(owner, t.org_id, t.slug, free, f"P{i}", f"p{i}", None)
        assert p["key"] == f"{t.slug}_p{i}"
    with pytest.raises(svc.LimitExceeded):
        await svc.create_project(owner, t.org_id, t.slug, free, "Extra", "extra", None)
    await svc.create_project(owner, t.org_id, t.slug, DEFAULT_PLANS["pro"], "Extra", "extra", None)


@pytest.mark.asyncio
async def test_concurrent_project_creation_cannot_exceed_the_limit(owner):
    from apps.api.services import org_service as svc
    from packages.tenancy import DEFAULT_PLANS
    t = await make_tenant(owner)
    free = DEFAULT_PLANS["free"]
    results = await asyncio.gather(*[svc.create_project(owner, t.org_id, t.slug, free, f"N{i}", f"n{i}", None)
                                     for i in range(6)], return_exceptions=True)
    assert sum(1 for r in results if isinstance(r, dict)) == free.max_projects - 1
    assert all(isinstance(r, (dict, svc.LimitExceeded)) for r in results)


@pytest.mark.asyncio
async def test_duplicate_project_slug_conflicts(owner):
    from apps.api.services import org_service as svc
    from packages.tenancy import DEFAULT_PLANS
    t = await make_tenant(owner)
    with pytest.raises(svc.Conflict):
        await svc.create_project(owner, t.org_id, t.slug, DEFAULT_PLANS["pro"], "Again", "main", None)


@pytest.mark.asyncio
async def test_usage_upsert_is_idempotent_and_monotonic(owner):
    from apps.api.services import org_service as svc
    t = await make_tenant(owner)
    async with owner.acquire() as c:
        await svc.upsert_usage(c, t.org_id, "202611", 100)
        await svc.upsert_usage(c, t.org_id, "202611", 100)
        await svc.upsert_usage(c, t.org_id, "202611", 40)           # stale/lower never reduces it
        assert await c.fetchval("SELECT traces FROM usage_monthly WHERE org_id=$1::uuid AND period='202611'", t.org_id) == 100
        await svc.upsert_usage(c, t.org_id, "202611", 250)
        assert await c.fetchval("SELECT traces FROM usage_monthly WHERE org_id=$1::uuid AND period='202611'", t.org_id) == 250


@pytest.mark.asyncio
async def test_eval_quota_counts_this_months_runs_for_the_org_only(owner):
    from apps.api.services import org_service as svc
    from packages.tenancy import Plan
    a, b = await make_tenant(owner), await make_tenant(owner)
    async with owner.acquire() as c:
        for t, n in ((a, 3), (b, 50)):
            suite = await c.fetchval("INSERT INTO eval_suites (project_id, name) VALUES ($1,'s') RETURNING id", t.project_key)
            for _ in range(n):
                await c.execute("INSERT INTO eval_runs (suite_id, project_id) VALUES ($1,$2)", suite, t.project_key)
        old = await c.fetchval("SELECT id FROM eval_suites WHERE project_id=$1", a.project_key)
        await c.execute("INSERT INTO eval_runs (suite_id, project_id, created_at) VALUES ($1,$2, now() - interval '70 days')",
                        old, a.project_key)
    assert await svc.eval_runs_in_period(owner, a.org_id) == 3
    await svc.check_eval_quota(owner, a.org_id, Plan("x", None, 4, None, None))
    with pytest.raises(svc.LimitExceeded):
        await svc.check_eval_quota(owner, a.org_id, Plan("x", None, 3, None, None))


# ── Clerk organization provisioning ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_first_sight_of_a_clerk_org_creates_org_default_project_and_member(owner):
    cid = f"org_{uuid.uuid4().hex[:10]}"
    async with owner.acquire() as c:
        r = await c.fetchrow("SELECT * FROM forge_resolve_clerk_org($1,'Acme Corp!',$2,'admin')", cid, "user_1")
        assert r["r_created"] is True and r["r_plan"] == "free"
        org = str(r["r_org_id"])
        assert await c.fetchval("SELECT COUNT(*) FROM projects WHERE org_id=$1::uuid AND slug='default'", org) == 1
        assert await c.fetchval("SELECT role FROM organization_members WHERE org_id=$1::uuid AND user_id='user_1'", org) == "admin"

        again = await c.fetchrow("SELECT * FROM forge_resolve_clerk_org($1,'Acme Corp!',$2,'member')", cid, "user_1")
        assert str(again["r_org_id"]) == org and again["r_created"] is False
        assert await c.fetchval("SELECT role FROM organization_members WHERE org_id=$1::uuid AND user_id='user_1'", org) == "member"


@pytest.mark.asyncio
async def test_concurrent_first_requests_create_exactly_one_organization(owner):
    cid = f"org_{uuid.uuid4().hex[:10]}"

    async def one(i):
        async with owner.acquire() as c:
            return str((await c.fetchrow("SELECT * FROM forge_resolve_clerk_org($1,'race',$2,'member')", cid, f"u{i}"))["r_org_id"])

    ids = await asyncio.gather(*[one(i) for i in range(6)])
    assert len(set(ids)) == 1
    async with owner.acquire() as c:
        assert await c.fetchval("SELECT COUNT(*) FROM organizations WHERE clerk_org_id=$1", cid) == 1


# ── Stripe events ─────────────────────────────────────────────────────────────

def event(eid, type_="checkout.session.completed"):
    return {"id": eid, "type": type_}


@pytest.mark.asyncio
async def test_checkout_upgrades_once_and_replays_are_ignored(owner):
    from apps.api.services import org_service as svc
    from packages.tenancy import PlanChange
    t = await make_tenant(owner)
    ch = PlanChange("pro", "active", org_id=t.org_id, customer_id=f"cus_{t.slug}", subscription_id="sub_1")
    eid = f"evt_{uuid.uuid4().hex}"
    out, org, hashes = await svc.apply_stripe_event_safe(owner, event(eid), ch)
    assert (out, org) == ("applied", t.org_id)
    async with owner.acquire() as c:
        row = await c.fetchrow("SELECT plan, plan_status, stripe_customer_id FROM organizations WHERE id=$1::uuid", t.org_id)
        assert (row["plan"], row["stripe_customer_id"]) == ("pro", f"cus_{t.slug}")
        await c.execute("UPDATE organizations SET plan='free' WHERE id=$1::uuid", t.org_id)
    out2, _, _ = await svc.apply_stripe_event_safe(owner, event(eid), ch)            # replay
    assert out2 == "duplicate"
    async with owner.acquire() as c:
        assert await c.fetchval("SELECT plan FROM organizations WHERE id=$1::uuid", t.org_id) == "free"   # not re-applied


@pytest.mark.asyncio
async def test_subscription_events_find_the_org_by_customer_and_return_key_hashes(owner):
    from apps.api.services import org_service as svc
    from packages.tenancy import PlanChange, hash_key
    t = await make_tenant(owner)
    cust = f"cus_{uuid.uuid4().hex[:8]}"
    _, raw = await svc.create_api_key(owner, t.org_id, t.project_key, "k", ["ingest"], None, None)
    await svc.apply_stripe_event_safe(owner, event(f"e{uuid.uuid4().hex}"), PlanChange("pro", "active", t.org_id, cust, "sub"))
    out, org, hashes = await svc.apply_stripe_event_safe(
        owner, event(f"e{uuid.uuid4().hex}", "customer.subscription.deleted"), PlanChange("free", "canceled", None, cust, "sub"))
    assert (out, org) == ("applied", t.org_id) and hash_key(raw) in hashes
    async with owner.acquire() as c:
        assert await c.fetchval("SELECT plan FROM organizations WHERE id=$1::uuid", t.org_id) == "free"


@pytest.mark.asyncio
async def test_unknown_customer_is_not_recorded_so_a_retry_can_succeed_later(owner):
    from apps.api.services import org_service as svc
    from packages.tenancy import PlanChange
    eid = f"evt_{uuid.uuid4().hex}"
    out, org, _ = await svc.apply_stripe_event_safe(owner, event(eid), PlanChange("pro", "active", None, "cus_nobody", None))
    assert (out, org) == ("unknown_org", None)
    async with owner.acquire() as c:
        assert await c.fetchval("SELECT COUNT(*) FROM stripe_events WHERE id=$1", eid) == 0


@pytest.mark.asyncio
async def test_manually_managed_orgs_ignore_billing_events(owner):
    from apps.api.services import org_service as svc
    from packages.tenancy import PlanChange
    t = await make_tenant(owner, plan="enterprise")
    async with owner.acquire() as c:
        await c.execute("UPDATE organizations SET plan_status='manual' WHERE id=$1::uuid", t.org_id)
    out, _, _ = await svc.apply_stripe_event_safe(owner, event(f"e{uuid.uuid4().hex}"),
                                                  PlanChange("free", "canceled", t.org_id, "cus_x", None))
    assert out == "unknown_org"
    async with owner.acquire() as c:
        assert await c.fetchval("SELECT plan FROM organizations WHERE id=$1::uuid", t.org_id) == "enterprise"


@pytest.mark.asyncio
async def test_the_app_role_cannot_reach_stripe_events_or_other_orgs_via_functions(owner, app):
    import asyncpg
    t = await make_tenant(owner)
    async with app.acquire() as c:
        with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
            await c.fetch("SELECT * FROM stripe_events")
        with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
            await c.fetch("SELECT * FROM schema_migrations")
        # the definer functions are callable, but unknown keys reveal nothing
        assert await c.fetch("SELECT * FROM forge_lookup_api_key($1)", "0" * 64) == []


# ── migration ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_migration_008_is_idempotent_and_does_not_reset_the_default_org_plan(owner):
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[2] / "data" / "seed" / "008_phase8_tenancy.sql").read_text()
    default = "00000000-0000-0000-0000-000000000001"
    async with owner.acquire() as c:
        await c.execute("UPDATE organizations SET plan='free', plan_status=NULL WHERE id=$1::uuid", default)
        await c.execute(sql)
        await c.execute(sql)
        assert await c.fetchval("SELECT plan FROM organizations WHERE id=$1::uuid", default) == "free"   # not flipped back
        assert await c.fetchval("SELECT 1 FROM schema_migrations WHERE version='008_phase8_tenancy'") == 1
        await c.execute("UPDATE organizations SET plan='enterprise', plan_status='manual' WHERE id=$1::uuid", default)
