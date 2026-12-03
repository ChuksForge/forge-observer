"""
apps/worker/tasks/aggregation.py

Celery task: recompute metrics_hourly on a schedule (beat: every 60s, window 2h).
A 2-hour window means the boundary hour is always recomputed, so spans arriving just
after an hour rollover are never missed. See apps/worker/db.py for why a pool is
opened per run.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from apps.worker.db import pool_context
from packages.analytics.aggregations import compute_for_window, AggregationResult

logger = logging.getLogger("forge.worker.tasks.aggregation")


def _summary(result: AggregationResult) -> dict:
    return {
        "status": "ok",
        "window_hours": result.window_hours,
        "rows_upserted": result.rows_upserted,
        "projects_processed": result.projects_processed,
        "duration_ms": result.duration_ms,
        "ran_at": result.ran_at.isoformat(),
    }


def aggregate_metrics_task() -> dict:
    """Celery entry point. Returns a summary dict; never raises."""
    try:
        result = asyncio.run(_run_aggregation())
        logger.info("Aggregation task complete | rows=%d | duration=%dms",
                    result.rows_upserted, result.duration_ms)
        return _summary(result)
    except Exception as exc:
        logger.error("Aggregation task failed: %s", exc, exc_info=True)
        return {"status": "error", "error": str(exc),
                "ran_at": datetime.now(timezone.utc).isoformat()}


async def _run_aggregation() -> AggregationResult:
    async with pool_context() as pool:
        return await compute_for_window(pool, window_hours=2)


def backfill_task(hours: int = 24, project_id: str | None = None) -> dict:
    """On-demand backfill of any window (script, Celery CLI)."""
    try:
        result = asyncio.run(_run_backfill(hours=hours, project_id=project_id))
        return _summary(result)
    except Exception as exc:
        logger.error("Backfill task failed: %s", exc, exc_info=True)
        return {"status": "error", "error": str(exc)}


async def _run_backfill(hours: int, project_id: str | None) -> AggregationResult:
    async with pool_context() as pool:
        return await compute_for_window(pool, window_hours=hours, project_id=project_id)
