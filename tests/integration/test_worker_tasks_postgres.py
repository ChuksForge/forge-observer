"""
tests/integration/test_worker_tasks_postgres.py

The periodic Celery tasks must succeed on EVERY invocation in the same process, not just
the first. Regression for a defect where each cached an asyncpg pool created inside one
asyncio.run() loop and failed from the second run on. These tests are deliberately
synchronous: the tasks call asyncio.run() themselves.

Skipped unless FORGE_TEST_DATABASE_URL is set.
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

DSN = os.getenv("FORGE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="FORGE_TEST_DATABASE_URL not set")


@pytest.fixture(autouse=True)
def _point_tasks_at_test_db(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", DSN)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def test_aggregation_task_is_repeatable():
    from apps.worker.tasks.aggregation import aggregate_metrics_task
    results = [aggregate_metrics_task() for _ in range(3)]
    assert [r["status"] for r in results] == ["ok"] * 3, results


def test_trace_denorm_task_is_repeatable():
    from apps.worker.tasks.traces import denormalize_traces_task
    results = [denormalize_traces_task() for _ in range(3)]
    assert [r["status"] for r in results] == ["ok"] * 3, results


def test_hallucination_task_is_repeatable():
    from apps.worker.tasks.hallucination import score_hallucination_task
    results = [score_hallucination_task() for _ in range(3)]
    assert [r["status"] for r in results] == ["ok"] * 3, results


def test_backfill_task_is_repeatable():
    from apps.worker.tasks.aggregation import backfill_task
    assert [backfill_task(hours=2)["status"] for _ in range(2)] == ["ok", "ok"]
