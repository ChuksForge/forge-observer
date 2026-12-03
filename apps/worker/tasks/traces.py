"""
apps/worker/tasks/traces.py

Celery task: denormalise spans into the traces table (beat: every 30s, 10 min lookback).
See apps/worker/db.py for why a pool is opened per run.
"""

from __future__ import annotations

import asyncio
import logging

from apps.worker.db import pool_context

logger = logging.getLogger("forge.worker.tasks.traces")

_UPSERT_TRACES_SQL = """
    INSERT INTO traces (
        trace_id,
        project_id,
        root_span_id,
        span_count,
        total_latency_ms,
        total_tokens,
        total_cost_usd,
        status,
        model,
        started_at,
        ended_at
    )
    SELECT
        trace_id,
        project_id,
        -- Root span: the one with no parent
        MIN(span_id) FILTER (WHERE parent_span_id IS NULL)     AS root_span_id,
        COUNT(*)::INTEGER                                        AS span_count,
        SUM(latency_ms)::INTEGER                                AS total_latency_ms,
        COALESCE(SUM(total_tokens), 0)::INTEGER                 AS total_tokens,
        COALESCE(SUM(cost_usd), 0)                              AS total_cost_usd,
        -- Worst status wins: error > ok
        CASE
            WHEN BOOL_OR(status = 'error')   THEN 'error'
            WHEN BOOL_OR(status = 'timeout') THEN 'timeout'
            ELSE 'ok'
        END                                                      AS status,
        -- Model from the root span (NULL parent = root)
        MIN(model) FILTER (WHERE parent_span_id IS NULL)        AS model,
        MIN(started_at)                                          AS started_at,
        MAX(ended_at)                                            AS ended_at
    FROM spans
    WHERE started_at >= NOW() - ($1::int * INTERVAL '1 minute')
    GROUP BY trace_id, project_id
    ON CONFLICT (trace_id)
    DO UPDATE SET
        span_count       = EXCLUDED.span_count,
        total_latency_ms = EXCLUDED.total_latency_ms,
        total_tokens     = EXCLUDED.total_tokens,
        total_cost_usd   = EXCLUDED.total_cost_usd,
        status           = EXCLUDED.status,
        model            = EXCLUDED.model,
        ended_at         = EXCLUDED.ended_at
"""


async def _run_trace_denorm(lookback_minutes: int = 10) -> int:
    async with pool_context() as pool:
        async with pool.acquire() as conn:
            result = await conn.execute(_UPSERT_TRACES_SQL, lookback_minutes)
    try:
        return int(result.split()[-1])
    except (IndexError, ValueError):
        return 0


def denormalize_traces_task(lookback_minutes: int = 10) -> dict:
    """Celery entry point. Returns a summary dict; never raises."""
    try:
        rows = asyncio.run(_run_trace_denorm(lookback_minutes))
        logger.info("Trace denorm complete | rows_upserted=%d", rows)
        return {"status": "ok", "rows_upserted": rows}
    except Exception as exc:
        logger.error("Trace denorm task failed: %s", exc, exc_info=True)
        return {"status": "error", "error": str(exc)}
