"""
scripts/backfill_metrics.py

Backfills the metrics_hourly table from raw spans data.

Use this when:
  - The worker was down and hourly aggregation didn't run
  - You seeded spans and want the analytics charts to show data immediately
  - You changed the aggregation logic and need to recompute historical data

Usage:
    python scripts/backfill_metrics.py --hours 24
    python scripts/backfill_metrics.py --hours 168 --project prod-chatbot

Idempotent — uses INSERT ... ON CONFLICT DO UPDATE.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://forge:forge@localhost:5432/forge_obs")


async def backfill(hours: int, project_id: str | None = None) -> None:
    import asyncpg

    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=3)
    print(f"Backfilling metrics_hourly for last {hours}h"
          + (f" (project={project_id})" if project_id else " (all projects)"))

    project_filter = "AND project_id = $2" if project_id else ""
    params = [hours, project_id] if project_id else [hours]

    BACKFILL_SQL = f"""
        INSERT INTO metrics_hourly (
            project_id, model, hour_bucket,
            request_count, error_count,
            total_tokens, total_cost_usd,
            avg_latency_ms, p50_latency_ms, p95_latency_ms, p99_latency_ms,
            hallucination_rate,
            updated_at
        )
        SELECT
            project_id,
            model,
            DATE_TRUNC('hour', started_at)                              AS hour_bucket,
            COUNT(*)                                                     AS request_count,
            COUNT(*) FILTER (WHERE status = 'error')                    AS error_count,
            COALESCE(SUM(total_tokens), 0)                              AS total_tokens,
            COALESCE(SUM(cost_usd), 0)                                  AS total_cost_usd,
            AVG(latency_ms)::INT                                         AS avg_latency_ms,
            PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY latency_ms)::INT AS p50_latency_ms,
            PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY latency_ms)::INT AS p95_latency_ms,
            PERCENTILE_CONT(0.99) WITHIN GROUP (ORDER BY latency_ms)::INT AS p99_latency_ms,
            AVG(CASE WHEN hallucination_score >= 0.5 THEN 1.0 ELSE 0.0 END) AS hallucination_rate,
            NOW()                                                        AS updated_at
        FROM spans
        WHERE started_at >= NOW() - ($1::int * INTERVAL '1 hour')
        {project_filter}
        GROUP BY project_id, model, DATE_TRUNC('hour', started_at)
        ON CONFLICT (project_id, model, hour_bucket)
        DO UPDATE SET
            request_count      = EXCLUDED.request_count,
            error_count        = EXCLUDED.error_count,
            total_tokens       = EXCLUDED.total_tokens,
            total_cost_usd     = EXCLUDED.total_cost_usd,
            avg_latency_ms     = EXCLUDED.avg_latency_ms,
            p50_latency_ms     = EXCLUDED.p50_latency_ms,
            p95_latency_ms     = EXCLUDED.p95_latency_ms,
            p99_latency_ms     = EXCLUDED.p99_latency_ms,
            hallucination_rate = EXCLUDED.hallucination_rate,
            updated_at         = NOW()
    """

    async with pool.acquire() as conn:
        result = await conn.execute(BACKFILL_SQL, *params)
        rows_affected = result.split()[-1]
        print(f"  Upserted {rows_affected} hourly metric rows")

    await pool.close()
    print("Backfill complete.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Backfill metrics_hourly from raw spans")
    parser.add_argument("--hours",   type=int, default=24, help="Lookback window in hours (default: 24)")
    parser.add_argument("--project", type=str, default=None, help="Limit to a specific project_id")
    args = parser.parse_args()
    asyncio.run(backfill(args.hours, args.project))
