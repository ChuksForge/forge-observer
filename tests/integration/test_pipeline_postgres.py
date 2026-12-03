"""
tests/integration/test_pipeline_postgres.py

Real-Postgres checks for the core SQL (span writes, hourly aggregation, analytics
queries, trace denormalisation, hallucination persistence). Skipped unless
FORGE_TEST_DATABASE_URL is set and schema.sql + migrations 002-004 are applied.

  FORGE_TEST_DATABASE_URL=postgresql://forge:forge@localhost:5432/forge_obs \
      pytest tests/integration/test_pipeline_postgres.py -v

Origin: a smoke run of these queries against a real database found that the latency
histogram query put an aggregate in GROUP BY. Mocked tests cannot catch that class of bug.
"""

from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

DSN = os.getenv("FORGE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="FORGE_TEST_DATABASE_URL not set")


def make_spans(project):
    now = datetime.now(timezone.utc)

    def span(hours_ago, model, latency, status="ok"):
        t = now - timedelta(hours=hours_ago)
        return {
            "span_id": str(uuid.uuid4()), "trace_id": str(uuid.uuid4()), "project_id": project,
            "name": "llm_call", "kind": "llm", "status": status, "model": model,
            "provider": "anthropic", "prompt": "What is RAG?", "response": "RAG retrieves docs.",
            "latency_ms": latency,
            "token_counts": {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150},
            "cost_usd": 0.001, "metadata": {},
            "started_at": t.isoformat(),
            "ended_at": (t + timedelta(milliseconds=latency)).isoformat(),
        }

    # latencies 300,400 | 500,700,900 | 1200  -> histogram buckets 2 / 3 / 1
    return [span(5, "claude-haiku-4-5", 300), span(5, "claude-haiku-4-5", 500),
            span(3, "gpt-4o", 900), span(0.5, "claude-haiku-4-5", 400),
            span(0.4, "gpt-4o", 1200, "error"), span(0.2, "gpt-4o", 700)]


@pytest.fixture
async def seeded():
    import asyncpg
    from apps.worker.worker import _write_spans
    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=3)
    project = f"it-{uuid.uuid4().hex[:8]}"
    spans = make_spans(project)
    await _write_spans(pool, spans)
    yield pool, project, spans
    await pool.close()


@pytest.mark.asyncio
async def test_spans_are_written_with_token_and_cost_columns(seeded):
    pool, project, _ = seeded
    async with pool.acquire() as c:
        row = await c.fetchrow(
            "SELECT count(*) n, sum(total_tokens) t, sum(cost_usd) cost FROM spans WHERE project_id=$1",
            project)
    assert row["n"] == 6 and row["t"] == 900 and float(row["cost"]) == pytest.approx(0.006)


@pytest.mark.asyncio
async def test_duplicate_span_ids_are_ignored(seeded):
    from apps.worker.worker import _write_spans
    pool, project, spans = seeded
    await _write_spans(pool, spans)       # same span_ids again
    async with pool.acquire() as c:
        assert await c.fetchval("SELECT count(*) FROM spans WHERE project_id=$1", project) == 6


@pytest.mark.asyncio
async def test_hourly_aggregation_is_idempotent(seeded):
    from packages.analytics.aggregations import compute_for_window
    pool, project, _ = seeded

    async def rows():
        async with pool.acquire() as c:
            return await c.fetchval("SELECT count(*) FROM metrics_hourly WHERE project_id=$1", project)

    await compute_for_window(pool, window_hours=8)
    first = await rows()
    await compute_for_window(pool, window_hours=8)
    assert first >= 3 and await rows() == first


@pytest.mark.asyncio
async def test_overview_merges_hourly_and_recent_data(seeded):
    from packages.analytics.aggregations import compute_for_window
    from apps.api.services import analytics_service as svc
    pool, project, _ = seeded
    await compute_for_window(pool, window_hours=8)

    day = await svc.get_overview(pool, project, 24)        # hourly table + recent raw spans
    assert day["total_requests"] == 6
    assert float(day["total_cost_usd"]) == pytest.approx(0.006)

    hour = await svc.get_overview(pool, project, 1)        # raw spans only
    assert hour["total_requests"] == 3


@pytest.mark.asyncio
async def test_timeseries_models_cost_trends_run(seeded):
    from packages.analytics.aggregations import compute_for_window
    from apps.api.services import analytics_service as svc
    pool, project, _ = seeded
    await compute_for_window(pool, window_hours=8)

    assert len(await svc.get_timeseries(pool, project, 24)) >= 2
    models = {r["model"]: r["request_count"] for r in await svc.get_model_breakdown(pool, project, 24)}
    assert models == {"claude-haiku-4-5": 3, "gpt-4o": 3}
    assert len(await svc.get_cost_breakdown(pool, project, 24, "model")) == 2
    assert len(await svc.get_cost_breakdown(pool, project, 24, "day")) >= 1
    assert set(await svc.get_trends(pool, project, current_hours=24)) >= {"request_count", "total_cost_usd"}


@pytest.mark.asyncio
async def test_latency_histogram_buckets_and_order(seeded):
    """Regression: previously failed with 'aggregate functions are not allowed in GROUP BY'."""
    from apps.api.services import analytics_service as svc
    pool, project, _ = seeded
    hist = await svc.get_latency_histogram(pool, project, 24)
    assert [h["bucket"] for h in hist] == ["0–500ms", "500ms–1s", "1s–1.5s"]
    assert [h["count"] for h in hist] == [2, 3, 1]


@pytest.mark.asyncio
async def test_trace_denormalisation(seeded):
    from apps.worker.tasks.traces import _UPSERT_TRACES_SQL
    pool, project, _ = seeded
    async with pool.acquire() as c:
        await c.execute(_UPSERT_TRACES_SQL, 600)
        n = await c.fetchval("SELECT count(*) FROM traces WHERE project_id=$1", project)
    assert n == 6                                           # one trace per span here


@pytest.mark.asyncio
async def test_hallucination_score_persists_to_spans_and_scoring_jobs(seeded):
    from packages.hallucination.pipeline import _FETCH_UNSCORED_SQL, _persist_score
    from packages.hallucination.scoring import HallucinationScore
    pool, project, spans = seeded

    async with pool.acquire() as c:
        assert isinstance(await c.fetch(_FETCH_UNSCORED_SQL, 5), list)   # SQL is valid

    hs = HallucinationScore(span_id=spans[0]["span_id"], score=0.72, reasoning="r",
                            flagged_claims=["x"], detector_scores={"llm_judge": 0.72},
                            detectors_run=1)
    await _persist_score(pool, hs)
    async with pool.acquire() as c:
        score = await c.fetchval("SELECT hallucination_score FROM spans WHERE span_id=$1", hs.span_id)
        sev = await c.fetchval("SELECT severity FROM scoring_jobs WHERE span_id=$1", hs.span_id)
    assert float(score) == pytest.approx(0.72) and sev == "high"
