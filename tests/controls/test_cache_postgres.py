"""
tests/controls/test_cache_postgres.py

PgVectorBackend against a REAL Postgres with pgvector (migration 007). Skipped unless
FORGE_TEST_DATABASE_URL is set. This is where the unverified assumptions live: that asyncpg
passes a '[..]' text literal to `$n::vector`, that cosine ordering works, TTL, upsert, stats.
"""

from __future__ import annotations

import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

DSN = os.getenv("FORGE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="FORGE_TEST_DATABASE_URL not set")

Q = "How do I reset my password for the dashboard?"


@pytest.fixture
async def backend():
    import asyncpg
    from packages.caching.pg import PgVectorBackend
    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
    yield PgVectorBackend(pool)
    await pool.close()


@pytest.fixture
def project():
    return f"it-{uuid.uuid4().hex[:8]}"


@pytest.mark.asyncio
async def test_store_then_exact_hit(backend, project):
    await backend.store(project, "gpt-4o", Q, "Click Forgot password.", input_tokens=1000, output_tokens=500)
    hit = await backend.lookup(project, "gpt-4o", Q)
    assert hit.response == "Click Forgot password." and hit.exact and hit.similarity == 1.0
    assert hit.saved_usd > 0


@pytest.mark.asyncio
async def test_fuzzy_hit_uses_vector_search(backend, project):
    await backend.store(project, "gpt-4o", Q, "A")
    hit = await backend.lookup(project, "gpt-4o", Q + " Thanks!")
    assert hit is not None and not hit.exact and 0.92 <= hit.similarity < 1.0
    assert await backend.lookup(project, "gpt-4o", "What is the capital of France?") is None


@pytest.mark.asyncio
async def test_numbers_and_negation_guard(backend, project):
    await backend.store(project, "gpt-4o", "Please refund 500 naira to my wallet today", "ok")
    assert await backend.lookup(project, "gpt-4o", "Please refund 5000 naira to my wallet today") is None


@pytest.mark.asyncio
async def test_scope_isolation(backend, project):
    await backend.store(project, "gpt-4o", Q, "A", system_prompt="sys")
    assert await backend.lookup(project, "gpt-4o", Q, system_prompt="sys") is not None
    assert await backend.lookup(project, "gpt-4o", Q, system_prompt="other") is None
    assert await backend.lookup(project, "gpt-4o-mini", Q, system_prompt="sys") is None
    assert await backend.lookup(project + "x", "gpt-4o", Q, system_prompt="sys") is None
    assert await backend.lookup(project, "gpt-4o", Q, system_prompt="sys", namespace="n") is None


@pytest.mark.asyncio
async def test_upsert_replaces_response(backend, project):
    await backend.store(project, "gpt-4o", Q, "old")
    await backend.store(project, "gpt-4o", Q, "new")
    assert (await backend.lookup(project, "gpt-4o", Q)).response == "new"
    assert (await backend.stats(project))["entries"] == 1


@pytest.mark.asyncio
async def test_expired_entries_are_not_served(backend, project):
    await backend.store(project, "gpt-4o", Q, "A", ttl_seconds=60)
    async with backend.pool.acquire() as c:
        await c.execute("UPDATE llm_cache SET expires_at = now() - interval '1 second' WHERE project_id=$1", project)
    assert await backend.lookup(project, "gpt-4o", Q) is None
    assert (await backend.stats(project))["entries"] == 0


@pytest.mark.asyncio
async def test_hits_and_savings_accumulate(backend, project):
    await backend.store(project, "gpt-4o", Q, "A", input_tokens=1000, output_tokens=500)
    for _ in range(3):
        await backend.lookup(project, "gpt-4o", Q)
    s = await backend.stats(project)
    assert s["hits"] == 3 and s["entries_with_hits"] == 1 and s["saved_usd"] > 0


@pytest.mark.asyncio
async def test_purge_by_project_and_model(backend, project):
    await backend.store(project, "gpt-4o", Q, "A")
    await backend.store(project, "gpt-4o-mini", Q, "B")
    assert await backend.purge(project, "gpt-4o") == 1
    assert await backend.lookup(project, "gpt-4o-mini", Q) is not None
    assert await backend.purge(project) == 1


@pytest.mark.asyncio
async def test_empty_response_not_stored(backend, project):
    await backend.store(project, "gpt-4o", Q, "   ")
    assert (await backend.stats(project))["entries"] == 0


@pytest.mark.asyncio
async def test_housekeeping_trims_to_the_cap(backend, project):
    backend.max_entries = 2
    for i in range(4):
        await backend.store(project, "m", f"distinct prompt {i} about unrelated topic {i}", f"r{i}")
    async with backend.pool.acquire() as c:
        await backend._housekeep(c, project)
    assert (await backend.stats(project))["entries"] == 2


@pytest.mark.asyncio
async def test_migration_007_is_idempotent(backend):
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[2] / "data" / "seed" / "007_phase7_cache.sql").read_text()
    async with backend.pool.acquire() as c:
        await c.execute(sql)
        await c.execute(sql)
        assert await c.fetchval("SELECT 1 FROM schema_migrations WHERE version='007_phase7_cache'") == 1
