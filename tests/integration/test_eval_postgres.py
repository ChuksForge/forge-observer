"""
tests/integration/test_eval_postgres.py

Runs the evaluation pipeline against a REAL Postgres (LLM calls still mocked).
Skipped unless FORGE_TEST_DATABASE_URL is set and the schema + migrations 002-004
have been applied.

  FORGE_TEST_DATABASE_URL=postgresql://forge:forge@localhost:5432/forge_obs \
      pytest tests/integration/test_eval_postgres.py -v

Each test uses a unique project_id, so no cleanup between runs is needed.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

DSN = os.getenv("FORGE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="FORGE_TEST_DATABASE_URL not set")

SEED = Path(__file__).resolve().parents[2] / "data" / "seed"
CASES = [
    {"id": "c1", "prompt": "What is RAG?", "expected_output": "RAG retrieves documents."},
    {"id": "c2", "prompt": "What is a token?", "expected_output": "A unit of text."},
]
ANSWER = ("Retrieval-augmented generation combines retrieval of documents with generation "
          "so that answers are grounded in the retrieved context for the user.")


def acc(score):
    return {"score": score, "passed": score >= 0.8, "reasoning": "ok",
            "key_points_covered": [], "key_points_missed": [], "latency_ms": 1, "error": None}


@pytest.fixture
async def pool():
    import asyncpg
    p = await asyncpg.create_pool(DSN, min_size=1, max_size=3)
    yield p
    await p.close()


async def make_suite(pool):
    from apps.api.services import eval_service
    project = f"it-{uuid.uuid4().hex[:8]}"
    suite = await eval_service.create_suite(pool, project, "qa", None, None, {"cases": CASES})
    return project, suite["id"]


async def run(pool, suite_id, score):
    from packages.evaluation.runner import EvalRunner
    runner = EvalRunner(pool=pool, api_key="k")
    with patch.object(runner, "_call_llm", AsyncMock(return_value=(ANSWER, 100, 50))), \
         patch("packages.evaluation.runner.score_accuracy", AsyncMock(return_value=acc(score))):
        return await runner.run_suite(suite_id, prompt_version=f"v-{score}")


@pytest.mark.asyncio
async def test_migration_004_is_idempotent(pool):
    sql = (SEED / "004_phase4_eval.sql").read_text()
    async with pool.acquire() as conn:
        await conn.execute(sql)
        await conn.execute(sql)
        assert await conn.fetchval("SELECT to_regclass('public.eval_cases')") is not None


@pytest.mark.asyncio
async def test_run_persists_runs_cases_and_metrics(pool):
    from apps.api.services import eval_service
    project, suite_id = await make_suite(pool)
    res = await run(pool, suite_id, 0.9)

    row = await eval_service.get_run(pool, res.run_id)
    assert row["status"] == "completed" and row["total_cases"] == 2 and row["passed_cases"] == 2
    assert row["metrics"]["pass_rate"] == 1.0          # JSONB decoded by the service
    assert row["prompt_version"] == "v-0.9" and row["suite_name"] == "qa"

    cases = await eval_service.get_run_cases(pool, res.run_id)
    assert {c["case_id"] for c in cases} == {"c1", "c2"} and all(c["passed"] for c in cases)

    runs = await eval_service.list_runs(pool, project)
    assert [r["id"] for r in runs] == [res.run_id]
    assert [r["id"] for r in await eval_service.list_runs(pool, project, suite_id)] == [res.run_id]


@pytest.mark.asyncio
async def test_regression_detected_persisted_and_reported(pool):
    from apps.api.services import eval_service
    _, suite_id = await make_suite(pool)
    first = await run(pool, suite_id, 0.95)
    assert not first.has_regressions                    # nothing to compare against yet

    second = await run(pool, suite_id, 0.5)
    assert second.has_regressions
    assert "accuracy" in {r.metric for r in second.regressions}

    stored = (await eval_service.get_run(pool, second.run_id))["regressions"]
    assert any(r["metric"] == "accuracy" for r in stored)

    report = await eval_service.get_regression_report(pool, second.run_id)
    assert report["has_regressions"] and report["compared_to"] == first.run_id
    assert report["previous_metrics"]["accuracy"] == 0.95

    # The older run is compared with nothing earlier
    assert (await eval_service.get_regression_report(pool, first.run_id))["compared_to"] is None


@pytest.mark.asyncio
async def test_failed_run_is_marked_failed(pool):
    from apps.api.services import eval_service
    from packages.evaluation.runner import EvalRunner
    _, suite_id = await make_suite(pool)
    runner = EvalRunner(pool=pool, api_key="k")
    with patch.object(runner, "_execute", AsyncMock(side_effect=RuntimeError("kaboom"))):
        with pytest.raises(RuntimeError):
            await runner.run_suite(suite_id)
    async with pool.acquire() as conn:
        status = await conn.fetchval(
            "SELECT status FROM eval_runs WHERE suite_id = $1::uuid", suite_id)
    assert status == "failed"


@pytest.mark.asyncio
async def test_deleting_a_run_cascades_to_cases(pool):
    _, suite_id = await make_suite(pool)
    res = await run(pool, suite_id, 0.9)
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM eval_runs WHERE id = $1::uuid", res.run_id)
        left = await conn.fetchval(
            "SELECT count(*) FROM eval_cases WHERE run_id = $1::uuid", res.run_id)
    assert left == 0
