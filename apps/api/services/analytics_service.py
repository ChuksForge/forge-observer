"""
apps/api/services/analytics_service.py

Business logic for analytics queries — extracted from route handlers so they
are testable without a running FastAPI app.

Query strategy:
  The dashboard has two data freshness requirements:

  1. Stat cards (total requests, avg latency, cost, hallucination rate):
     Users expect these to reflect the LAST FEW MINUTES, not the last hour.
     → Always query raw spans table for the most recent data.
     → Fast enough at current scale; add read replica or materialized view
       at >10M spans if needed.

  2. Charts (timeseries, model breakdown, cost over time):
     These show trends over 24h/7d. Sub-minute freshness not required.
     → Query metrics_hourly when data is older than 2 hours.
     → Fall back to raw spans for the most recent 2 hours, then union.
     → This "split query" pattern gives chart accuracy with fast response.

  3. Recent-hour boundary:
     metrics_hourly lags up to 60 seconds (Celery beat interval).
     For the current in-progress hour we always read raw spans, then
     prepend the hourly rows for older hours. The frontend never sees a gap.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Optional

import asyncpg

from packages.analytics.aggregations import (
    TIMESERIES_FROM_HOURLY_SQL,
    MODEL_BREAKDOWN_FROM_HOURLY_SQL,
    OVERVIEW_FROM_HOURLY_SQL,
    compute_trends,
)

logger = logging.getLogger("forge.api.services.analytics")

# Boundary: data older than this uses metrics_hourly; newer uses raw spans
HOURLY_THRESHOLD_HOURS = 2


# ── Stat card ─────────────────────────────────────────────────────────────────

async def get_overview(
    pool: asyncpg.Pool,
    project_id: str,
    hours: int = 24,
) -> dict:
    """
    Returns aggregated stat card numbers.

    Strategy:
    - For hours <= HOURLY_THRESHOLD_HOURS: query raw spans (always fresh)
    - For hours > HOURLY_THRESHOLD_HOURS: use metrics_hourly for the bulk,
      raw spans for the most recent 2 hours, then merge
    """
    now   = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)

    if hours <= HOURLY_THRESHOLD_HOURS:
        return await _overview_from_spans(pool, project_id, since)

    # Split: bulk from hourly, recent from spans
    hourly_since  = since
    recent_cutoff = now - timedelta(hours=HOURLY_THRESHOLD_HOURS)

    hourly = await _overview_from_hourly(pool, project_id, hourly_since, recent_cutoff)
    recent = await _overview_from_spans(pool, project_id, recent_cutoff)
    return _merge_overviews(hourly, recent)


async def _overview_from_spans(
    pool: asyncpg.Pool,
    project_id: str,
    since: datetime,
    until: Optional[datetime] = None,
) -> dict:
    until_clause = "AND started_at < $3" if until else ""
    params = [project_id, since]
    if until:
        params.append(until)

    sql = f"""
        SELECT
            COUNT(*)::INTEGER                                              AS total_requests,
            COALESCE(AVG(latency_ms)::INTEGER, 0)                        AS avg_latency_ms,
            COALESCE(
                PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY latency_ms)::INTEGER,
                0
            )                                                              AS p95_latency_ms,
            COALESCE(SUM(cost_usd), 0)                                    AS total_cost_usd,
            COALESCE(SUM(total_tokens), 0)::BIGINT                        AS total_tokens,
            COALESCE(
                AVG(CASE WHEN hallucination_score >= 0.5 THEN 1.0 ELSE 0.0 END),
                0
            )                                                              AS hallucination_rate,
            COALESCE(
                AVG(CASE WHEN status = 'error' THEN 1.0 ELSE 0.0 END),
                0
            )                                                              AS error_rate,
            COUNT(*) FILTER (
                WHERE hallucination_score >= 0.7
            )::INTEGER                                                     AS flagged_count
        FROM spans
        WHERE project_id = $1
          AND started_at >= $2
          {until_clause}
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(sql, *params)
    return dict(row) if row else _empty_overview()


async def _overview_from_hourly(
    pool: asyncpg.Pool,
    project_id: str,
    since: datetime,
    until: datetime,
) -> dict:
    """Read overview from metrics_hourly for time range [since, until)."""
    sql = """
        SELECT
            COALESCE(SUM(request_count), 0)::INTEGER                     AS total_requests,
            COALESCE(
                (SUM(avg_latency_ms::BIGINT * request_count) /
                 NULLIF(SUM(request_count), 0))::INTEGER,
                0
            )                                                              AS avg_latency_ms,
            COALESCE(MAX(p95_latency_ms), 0)                              AS p95_latency_ms,
            COALESCE(SUM(total_cost_usd), 0)                              AS total_cost_usd,
            COALESCE(SUM(total_tokens), 0)::BIGINT                        AS total_tokens,
            COALESCE(
                (SUM(hallucination_rate * request_count) /
                 NULLIF(SUM(request_count), 0)),
                0
            )                                                              AS hallucination_rate,
            COALESCE(
                (SUM(error_count)::float / NULLIF(SUM(request_count), 0)),
                0
            )                                                              AS error_rate,
            0::INTEGER                                                     AS flagged_count
        FROM metrics_hourly
        WHERE project_id = $1
          AND hour_bucket >= $2
          AND hour_bucket <  $3
          AND model = ''
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(sql, project_id, since, until)
    return dict(row) if row else _empty_overview()


def _merge_overviews(hourly: dict, recent: dict) -> dict:
    """Combine two overview dicts by summing counts and averaging rates."""
    total_req = (hourly["total_requests"] or 0) + (recent["total_requests"] or 0)

    def weighted_avg(h_val, h_req, r_val, r_req):
        total = (h_req or 0) + (r_req or 0)
        if total == 0:
            return 0.0
        return ((h_val or 0) * (h_req or 0) + (r_val or 0) * (r_req or 0)) / total

    return {
        "total_requests":    total_req,
        "avg_latency_ms":    int(weighted_avg(
            hourly["avg_latency_ms"], hourly["total_requests"],
            recent["avg_latency_ms"], recent["total_requests"],
        )),
        "p95_latency_ms":    max(hourly.get("p95_latency_ms") or 0, recent.get("p95_latency_ms") or 0),
        "total_cost_usd":    float((hourly["total_cost_usd"] or 0) + (recent["total_cost_usd"] or 0)),
        "total_tokens":      int((hourly["total_tokens"] or 0) + (recent["total_tokens"] or 0)),
        "hallucination_rate": weighted_avg(
            hourly["hallucination_rate"], hourly["total_requests"],
            recent["hallucination_rate"], recent["total_requests"],
        ),
        "error_rate":        weighted_avg(
            hourly["error_rate"], hourly["total_requests"],
            recent["error_rate"], recent["total_requests"],
        ),
        "flagged_count":     int((hourly.get("flagged_count") or 0) + (recent.get("flagged_count") or 0)),
    }


def _empty_overview() -> dict:
    return {
        "total_requests": 0, "avg_latency_ms": 0, "p95_latency_ms": 0,
        "total_cost_usd": 0.0, "total_tokens": 0,
        "hallucination_rate": 0.0, "error_rate": 0.0, "flagged_count": 0,
    }


# ── Timeseries ────────────────────────────────────────────────────────────────

async def get_timeseries(
    pool: asyncpg.Pool,
    project_id: str,
    hours: int = 24,
    granularity: str = "hour",
) -> list[dict]:
    """
    Returns time-bucketed request/latency/cost data for charts.

    Split strategy:
    - Older buckets (>2h ago): read from metrics_hourly (fast)
    - Recent buckets (<=2h):   read from raw spans (fresh)
    - Merge and sort by bucket
    """
    now           = datetime.now(timezone.utc)
    since         = now - timedelta(hours=hours)
    recent_cutoff = now - timedelta(hours=HOURLY_THRESHOLD_HOURS)

    # Only use hourly table for "hour" granularity and when window > threshold
    use_hourly = granularity == "hour" and hours > HOURLY_THRESHOLD_HOURS

    if use_hourly:
        hourly_rows = await _timeseries_from_hourly(pool, project_id, since, recent_cutoff)
        recent_rows = await _timeseries_from_spans(pool, project_id, recent_cutoff, now, "hour")
        combined = hourly_rows + recent_rows
    else:
        combined = await _timeseries_from_spans(pool, project_id, since, now, granularity)

    return sorted(combined, key=lambda r: r["bucket"])


async def _timeseries_from_hourly(
    pool: asyncpg.Pool,
    project_id: str,
    since: datetime,
    until: datetime,
) -> list[dict]:
    sql = """
        SELECT
            hour_bucket                              AS bucket,
            SUM(request_count)::INTEGER              AS request_count,
            (SUM(avg_latency_ms::BIGINT * request_count) /
             NULLIF(SUM(request_count), 0))::INTEGER AS avg_latency_ms,
            SUM(total_cost_usd)                      AS total_cost_usd,
            (SUM(hallucination_rate * request_count) /
             NULLIF(SUM(request_count), 0))          AS hallucination_rate,
            (SUM(error_count)::float /
             NULLIF(SUM(request_count), 0))          AS error_rate
        FROM metrics_hourly
        WHERE project_id = $1
          AND hour_bucket >= $2
          AND hour_bucket <  $3
          AND model = ''
        GROUP BY hour_bucket
        ORDER BY hour_bucket ASC
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, project_id, since, until)
    return [_serialize_ts_row(r) for r in rows]


async def _timeseries_from_spans(
    pool: asyncpg.Pool,
    project_id: str,
    since: datetime,
    until: datetime,
    granularity: str,
) -> list[dict]:
    trunc = "hour" if granularity == "hour" else "day"
    sql = f"""
        SELECT
            DATE_TRUNC('{trunc}', started_at)                            AS bucket,
            COUNT(*)::INTEGER                                             AS request_count,
            AVG(latency_ms)::INTEGER                                      AS avg_latency_ms,
            COALESCE(SUM(cost_usd), 0)                                   AS total_cost_usd,
            AVG(CASE WHEN hallucination_score >= 0.5 THEN 1.0 ELSE 0.0 END) AS hallucination_rate,
            AVG(CASE WHEN status = 'error' THEN 1.0 ELSE 0.0 END)       AS error_rate
        FROM spans
        WHERE project_id = $1
          AND started_at >= $2
          AND started_at <  $3
        GROUP BY bucket
        ORDER BY bucket ASC
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, project_id, since, until)
    return [_serialize_ts_row(r) for r in rows]


def _serialize_ts_row(row) -> dict:
    d = dict(row)
    if isinstance(d.get("bucket"), datetime):
        d["bucket"] = d["bucket"].isoformat()
    return d


# ── Model breakdown ───────────────────────────────────────────────────────────

async def get_model_breakdown(
    pool: asyncpg.Pool,
    project_id: str,
    hours: int = 24,
) -> list[dict]:
    """
    Per-model aggregates — uses metrics_hourly for speed when possible.
    """
    now   = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)

    if hours <= HOURLY_THRESHOLD_HOURS:
        return await _model_breakdown_from_spans(pool, project_id, since)

    async with pool.acquire() as conn:
        rows = await conn.fetch(MODEL_BREAKDOWN_FROM_HOURLY_SQL, project_id, since)

    if rows:
        return [dict(r) for r in rows]

    # Fallback: no hourly data yet (first run, or backfill not done)
    return await _model_breakdown_from_spans(pool, project_id, since)


async def _model_breakdown_from_spans(
    pool: asyncpg.Pool,
    project_id: str,
    since: datetime,
) -> list[dict]:
    sql = """
        SELECT
            model,
            provider,
            COUNT(*)::INTEGER                                             AS request_count,
            COALESCE(SUM(cost_usd), 0)                                   AS total_cost_usd,
            COALESCE(AVG(latency_ms)::INTEGER, 0)                        AS avg_latency_ms,
            AVG(CASE WHEN hallucination_score >= 0.5 THEN 1.0 ELSE 0.0 END) AS hallucination_rate,
            COALESCE(SUM(total_tokens), 0)::BIGINT                       AS total_tokens
        FROM spans
        WHERE project_id = $1 AND started_at >= $2
        GROUP BY model, provider
        ORDER BY request_count DESC
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, project_id, since)
    return [dict(r) for r in rows]


# ── Trends ────────────────────────────────────────────────────────────────────

async def get_trends(
    pool: asyncpg.Pool,
    project_id: str,
    metrics: list[str] | None = None,
    current_hours: int = 24,
) -> dict[str, dict]:
    """
    Period-over-period trends for multiple metrics.
    Returns {metric_name: trend_dict} for each requested metric.
    """
    default_metrics = ["request_count", "total_cost_usd", "avg_latency_ms", "hallucination_rate"]
    requested = metrics or default_metrics

    results = {}
    for metric in requested:
        try:
            results[metric] = await compute_trends(
                pool, project_id, metric, current_hours=current_hours
            )
        except ValueError as e:
            logger.warning("Trend computation skipped for %s: %s", metric, e)

    return results


# ── Cost breakdown ────────────────────────────────────────────────────────────

async def get_cost_breakdown(
    pool: asyncpg.Pool,
    project_id: str,
    hours: int = 24 * 30,
    group_by: str = "model",
) -> list[dict]:
    """Cost breakdown by model or by day."""
    now   = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)

    if group_by == "model":
        sql = """
            SELECT
                model,
                provider,
                COUNT(*)::INTEGER       AS request_count,
                SUM(cost_usd)           AS total_cost_usd,
                SUM(input_tokens)       AS total_input_tokens,
                SUM(output_tokens)      AS total_output_tokens
            FROM spans
            WHERE project_id = $1 AND started_at >= $2
            GROUP BY model, provider
            ORDER BY total_cost_usd DESC
        """
    else:
        sql = """
            SELECT
                DATE_TRUNC('day', started_at) AS day,
                SUM(cost_usd)                  AS total_cost_usd,
                COUNT(*)::INTEGER              AS request_count,
                SUM(total_tokens)::BIGINT      AS total_tokens
            FROM spans
            WHERE project_id = $1 AND started_at >= $2
            GROUP BY day
            ORDER BY day ASC
        """

    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, project_id, since)

    result = []
    for row in rows:
        d = dict(row)
        if "day" in d and isinstance(d["day"], datetime):
            d["day"] = d["day"].isoformat()
        result.append(d)
    return result


# ── Latency histogram ─────────────────────────────────────────────────────────

async def get_latency_histogram(
    pool: asyncpg.Pool,
    project_id: str,
    hours: int = 24,
) -> list[dict]:
    """Latency distribution in fixed buckets for the histogram chart."""
    now   = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)

    # Bucket in a subquery so the outer GROUP BY is on a plain column; ordering by
    # MIN(latency_ms) keeps the buckets in ascending latency order.
    sql = """
        SELECT bucket, COUNT(*)::INTEGER AS count
        FROM (
            SELECT
                latency_ms,
                CASE
                    WHEN latency_ms < 500   THEN '0–500ms'
                    WHEN latency_ms < 1000  THEN '500ms–1s'
                    WHEN latency_ms < 1500  THEN '1s–1.5s'
                    WHEN latency_ms < 2000  THEN '1.5s–2s'
                    WHEN latency_ms < 3000  THEN '2s–3s'
                    WHEN latency_ms < 4000  THEN '3s–4s'
                    ELSE                         '4s+'
                END AS bucket
            FROM spans
            WHERE project_id = $1 AND started_at >= $2
        ) t
        GROUP BY bucket
        ORDER BY MIN(latency_ms)
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, project_id, since)
    return [{"bucket": r["bucket"], "count": r["count"]} for r in rows]
