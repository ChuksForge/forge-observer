"""
tests/versioning/test_prompts_postgres.py

The prompt registry and version statistics against a REAL Postgres: content-addressed
registration, lineage, label handling, concurrency, the trace join and the migration.

Skipped unless FORGE_TEST_DATABASE_URL is set and migrations 001-006 are applied.
Every test uses a unique project.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

DSN = os.getenv("FORGE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="FORGE_TEST_DATABASE_URL not set")

SEED = Path(__file__).resolve().parents[2] / "data" / "seed"


@pytest.fixture
async def pool():
    import asyncpg
    p = await asyncpg.create_pool(DSN, min_size=1, max_size=12)
    yield p
    await p.close()


@pytest.fixture
def project():
    return f"it-{uuid.uuid4().hex[:8]}"


async def add_spans(pool, project, version_id, n, *, status="ok", score=None, latency=300,
                    cost=0.001, kind="llm"):
    when = datetime.now(timezone.utc) - timedelta(minutes=5)
    rows = [(str(uuid.uuid4()), str(uuid.uuid4()), project, "llm_call", kind, status, "m", "x",
             "prompt text", "response text", latency, 10, 5, 15, cost, score, version_id, when)
            for _ in range(n)]
    async with pool.acquire() as c:
        await c.executemany(
            "INSERT INTO spans (span_id, trace_id, project_id, name, kind, status, model, provider, "
            "prompt, response, latency_ms, input_tokens, output_tokens, total_tokens, cost_usd, "
            "hallucination_score, prompt_version, started_at) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18)", rows)


# ── registration ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_first_version_then_lineage(pool, project):
    from apps.api.services import prompt_service as svc
    a, created_a = await svc.register_version(pool, project, "bot", "Be brief.")
    b, created_b = await svc.register_version(pool, project, "bot", "Be brief and polite.")
    assert (created_a, created_b) == (True, True)
    assert (a["version"], a["version_seq"], a["parent_id"]) == ("v1", 1, None)
    assert (b["version"], b["version_seq"], b["parent_id"]) == ("v2", 2, a["id"])


@pytest.mark.asyncio
async def test_id_is_the_deterministic_client_side_id(pool, project):
    from apps.api.services import prompt_service as svc
    from packages.versioning.registry import content_hash, version_id
    row, _ = await svc.register_version(pool, project, "bot", "Hello {name}")
    assert row["id"] == version_id(project, "bot", content_hash("Hello {name}"))
    assert row["variables"] == ["name"]


@pytest.mark.asyncio
async def test_reregistering_same_content_is_idempotent_even_with_other_whitespace(pool, project):
    from apps.api.services import prompt_service as svc
    a, _ = await svc.register_version(pool, project, "bot", "Be brief.")
    b, created = await svc.register_version(pool, project, "bot", "Be brief.\r\n\r\n", version="other")
    assert created is False and b["id"] == a["id"] and b["version"] == "v1"


@pytest.mark.asyncio
async def test_reverting_to_old_content_returns_the_old_version(pool, project):
    from apps.api.services import prompt_service as svc
    a, _ = await svc.register_version(pool, project, "bot", "one")
    await svc.register_version(pool, project, "bot", "two")
    again, created = await svc.register_version(pool, project, "bot", "one")
    assert created is False and again["id"] == a["id"]


@pytest.mark.asyncio
async def test_same_content_under_different_names_or_projects_is_separate(pool, project):
    from apps.api.services import prompt_service as svc
    a, _ = await svc.register_version(pool, project, "bot", "same")
    b, _ = await svc.register_version(pool, project, "other", "same")
    c, _ = await svc.register_version(pool, project + "x", "bot", "same")
    assert len({a["id"], b["id"], c["id"]}) == 3


@pytest.mark.asyncio
async def test_explicit_label_conflict(pool, project):
    from apps.api.services import prompt_service as svc
    await svc.register_version(pool, project, "bot", "one", version="2.3")
    with pytest.raises(svc.PromptConflict):
        await svc.register_version(pool, project, "bot", "different", version="2.3")


@pytest.mark.asyncio
async def test_auto_label_skips_a_hand_labelled_version(pool, project):
    from apps.api.services import prompt_service as svc
    await svc.register_version(pool, project, "bot", "one", version="v2")     # seq 1, label v2
    b, _ = await svc.register_version(pool, project, "bot", "two")           # seq 2, "v2" is taken
    assert b["version_seq"] == 2 and b["version"] == "v3"


@pytest.mark.asyncio
async def test_explicit_parent_and_missing_parent(pool, project):
    from apps.api.services import prompt_service as svc
    a, _ = await svc.register_version(pool, project, "bot", "one")
    await svc.register_version(pool, project, "bot", "two")
    c, _ = await svc.register_version(pool, project, "bot", "three", parent_version="v1")
    assert c["parent_id"] == a["id"]
    with pytest.raises(svc.PromptRefError):
        await svc.register_version(pool, project, "bot", "four", parent_version="nope")


@pytest.mark.asyncio
async def test_invalid_inputs(pool, project):
    from apps.api.services import prompt_service as svc
    from packages.versioning.registry import PromptNameError
    with pytest.raises(PromptNameError):
        await svc.register_version(pool, project, "bad name", "x")
    with pytest.raises(ValueError):
        await svc.register_version(pool, project, "bot", "   ")


@pytest.mark.asyncio
async def test_concurrent_registration_assigns_unique_gapless_sequence(pool, project):
    from apps.api.services import prompt_service as svc
    results = await asyncio.gather(*[
        svc.register_version(pool, project, "bot", f"content {i}") for i in range(10)])
    seqs = sorted(r[0]["version_seq"] for r in results)
    assert seqs == list(range(1, 11)) and all(r[1] for r in results)


@pytest.mark.asyncio
async def test_concurrent_registration_of_identical_content_creates_one_row(pool, project):
    from apps.api.services import prompt_service as svc
    results = await asyncio.gather(*[
        svc.register_version(pool, project, "bot", "identical") for _ in range(8)])
    assert sum(1 for r in results if r[1]) == 1
    assert len({r[0]["id"] for r in results}) == 1


# ── reads and statistics ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_list_prompts_and_versions_with_usage(pool, project):
    from apps.api.services import prompt_service as svc
    a, _ = await svc.register_version(pool, project, "bot", "one")
    b, _ = await svc.register_version(pool, project, "bot", "two")
    await add_spans(pool, project, a["id"], 3)
    await add_spans(pool, project, b["id"], 5)
    await add_spans(pool, project, b["id"], 2, kind="chain")        # not an LLM call: excluded

    prompts = await svc.list_prompts(pool, project)
    assert len(prompts) == 1
    p = prompts[0]
    assert (p["name"], p["version_count"], p["latest_version"], p["trace_count"]) == ("bot", 2, "v2", 8)

    versions = await svc.list_versions(pool, project, "bot")
    assert [v["version"] for v in versions] == ["v2", "v1"]
    assert versions[0]["parent_version"] == "v1" and versions[0]["trace_count"] == 5
    assert versions[1]["trace_count"] == 3


@pytest.mark.asyncio
async def test_version_stats_counts_scored_spans_only_for_hallucination(pool, project):
    from apps.api.services import prompt_service as svc
    a, _ = await svc.register_version(pool, project, "bot", "one")
    await add_spans(pool, project, a["id"], 3, score=0.9)           # hallucinated
    await add_spans(pool, project, a["id"], 5, score=0.1)           # fine
    await add_spans(pool, project, a["id"], 4, score=None)          # not scored yet
    await add_spans(pool, project, a["id"], 2, status="error")
    s = (await svc.version_stats(pool, project, [a["id"]]))[a["id"]]
    assert s["n"] == 14 and s["errors"] == 2
    assert s["scored"] == 8 and s["hallucinated"] == 3


@pytest.mark.asyncio
async def test_version_stats_latency_cost_and_window(pool, project):
    from apps.api.services import prompt_service as svc
    a, _ = await svc.register_version(pool, project, "bot", "one")
    await add_spans(pool, project, a["id"], 10, latency=100, cost=0.01)
    await add_spans(pool, project, a["id"], 10, latency=300, cost=0.03)
    s = (await svc.version_stats(pool, project, [a["id"]]))[a["id"]]
    assert abs(s["avg_latency_ms"] - 200) < 1e-6 and abs(s["avg_cost_usd"] - 0.02) < 1e-9
    assert s["sd_latency_ms"] > 0 and s["p95_latency_ms"] >= s["p50_latency_ms"]

    future = datetime.now(timezone.utc) + timedelta(hours=1)
    assert await svc.version_stats(pool, project, [a["id"]], since=future) == {}


@pytest.mark.asyncio
async def test_trace_tagged_before_registration_joins_after_it(pool, project):
    """The SDK tags spans with the locally computed id; registration may arrive later."""
    from apps.api.services import prompt_service as svc
    from packages.versioning.registry import content_hash, version_id
    vid = version_id(project, "bot", content_hash("late registration"))
    await add_spans(pool, project, vid, 4)
    assert (await svc.version_stats(pool, project, [vid]))[vid]["n"] == 4
    row, _ = await svc.register_version(pool, project, "bot", "late registration")
    assert row["id"] == vid
    assert (await svc.list_versions(pool, project, "bot"))[0]["trace_count"] == 4


@pytest.mark.asyncio
async def test_resolve_ref_by_label_id_and_latest(pool, project):
    from apps.api.services import prompt_service as svc
    a, _ = await svc.register_version(pool, project, "bot", "one")
    b, _ = await svc.register_version(pool, project, "bot", "two")
    assert await svc.resolve_ref(pool, project, "bot", "v1") == a["id"]
    assert await svc.resolve_ref(pool, project, "bot", b["id"]) == b["id"]
    assert await svc.resolve_ref(pool, project, "bot", "latest") == b["id"]
    assert await svc.resolve_ref(pool, project, "bot", "v9") is None
    assert await svc.resolve_ref(pool, project, "other", "v1") is None


@pytest.mark.asyncio
async def test_version_traces_pagination_and_previews(pool, project):
    from apps.api.services import prompt_service as svc
    a, _ = await svc.register_version(pool, project, "bot", "one")
    await add_spans(pool, project, a["id"], 7)
    first = await svc.version_traces(pool, project, a["id"], limit=5, offset=0)
    rest = await svc.version_traces(pool, project, a["id"], limit=5, offset=5)
    assert len(first) == 5 and len(rest) == 2
    assert first[0]["prompt_preview"] == "prompt text"


@pytest.mark.asyncio
async def test_get_version_with_and_without_content(pool, project):
    from apps.api.services import prompt_service as svc
    a, _ = await svc.register_version(pool, project, "bot", "one")
    assert (await svc.get_version(pool, a["id"]))["content"] == "one"
    assert "content" not in await svc.get_version(pool, a["id"], include_content=False)
    assert await svc.get_version(pool, "not-a-uuid") is None


# ── migration ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_migration_006_is_idempotent_and_recorded(pool):
    sql = (SEED / "006_phase6_prompts.sql").read_text()
    async with pool.acquire() as c:
        await c.execute(sql)
        await c.execute(sql)
        assert await c.fetchval(
            "SELECT 1 FROM schema_migrations WHERE version = '006_phase6_prompts'") == 1
