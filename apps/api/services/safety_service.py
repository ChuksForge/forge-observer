"""
apps/api/services/safety_service.py

Read-side queries for the guardrail and cache dashboards. Both features record what they did on
the trace span (span.metadata["guardrails"] and span.metadata["cache"]; kinds, stages and
counts only, never the text involved), so these are aggregations over spans.metadata (JSONB).
Partial indexes for them are created in migration 008.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Optional

import asyncpg

# jsonb_array_elements raises on a non-array, so coerce anything unexpected to an empty array.
_VIOLATIONS = ("CASE WHEN jsonb_typeof(s.metadata->'guardrails'->'violations') = 'array' "
               "THEN s.metadata->'guardrails'->'violations' ELSE '[]'::jsonb END")


def _json(raw, default):
    if raw is None:
        return default
    return json.loads(raw) if isinstance(raw, str) else raw


def _day(d) -> str:
    return d.date().isoformat() if hasattr(d, "date") else str(d)


async def guardrail_summary(pool: asyncpg.Pool, project_id: str, since: datetime) -> dict:
    async with pool.acquire() as conn:
        totals = await conn.fetchrow(
            """
            SELECT COUNT(*)::int AS total_spans,
                   COUNT(*) FILTER (WHERE s.metadata ? 'guardrails')::int AS spans_with_activity,
                   COUNT(*) FILTER (WHERE s.metadata->'guardrails'->>'blocked' = 'true')::int AS blocked_spans
              FROM spans s
             WHERE s.project_id = $1 AND s.started_at >= $2
            """, project_id, since)
        by_kind = await conn.fetch(
            f"""
            SELECT v->>'kind' AS kind, v->>'stage' AS stage, v->>'action' AS action, COUNT(*)::int AS count
              FROM spans s CROSS JOIN LATERAL jsonb_array_elements({_VIOLATIONS}) v
             WHERE s.project_id = $1 AND s.started_at >= $2 AND s.metadata ? 'guardrails'
             GROUP BY 1, 2, 3 ORDER BY 4 DESC, 1 LIMIT 100
            """, project_id, since)
        daily = await conn.fetch(
            f"""
            SELECT date_trunc('day', s.started_at) AS day,
                   COUNT(*) FILTER (WHERE v->>'action' = 'block')::int  AS blocked,
                   COUNT(*) FILTER (WHERE v->>'action' = 'redact')::int AS redacted,
                   COUNT(*) FILTER (WHERE v->>'action' = 'flag')::int   AS flagged
              FROM spans s CROSS JOIN LATERAL jsonb_array_elements({_VIOLATIONS}) v
             WHERE s.project_id = $1 AND s.started_at >= $2 AND s.metadata ? 'guardrails'
             GROUP BY 1 ORDER BY 1
            """, project_id, since)
    return {
        "total_spans": totals["total_spans"],
        "spans_with_activity": totals["spans_with_activity"],
        "blocked_spans": totals["blocked_spans"],
        "by_kind": [dict(r) for r in by_kind],
        "daily": [{"day": _day(r["day"]), "blocked": r["blocked"], "redacted": r["redacted"],
                   "flagged": r["flagged"]} for r in daily],
    }


async def guardrail_violations(pool: asyncpg.Pool, project_id: str, since: datetime,
                               only_blocked: bool = False, kind: Optional[str] = None,
                               limit: int = 50, offset: int = 0) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT s.span_id, s.trace_id, s.name, s.model, s.status, s.started_at,
                   s.metadata->'guardrails' AS guardrails
              FROM spans s
             WHERE s.project_id = $1 AND s.started_at >= $2 AND s.metadata ? 'guardrails'
               AND (NOT $3::boolean OR s.metadata->'guardrails'->>'blocked' = 'true')
               AND ($4::text IS NULL OR s.metadata->'guardrails'->'violations' @> jsonb_build_array(jsonb_build_object('kind', $4::text)))
             ORDER BY s.started_at DESC
             LIMIT $5 OFFSET $6
            """, project_id, since, only_blocked, kind, limit, offset)
    out = []
    for r in rows:
        g = _json(r["guardrails"], {})
        out.append({"span_id": r["span_id"], "trace_id": r["trace_id"], "name": r["name"],
                    "model": r["model"], "status": r["status"], "started_at": r["started_at"],
                    "blocked": bool(g.get("blocked")), "violations": g.get("violations", [])})
    return out


async def cache_overview(pool: asyncpg.Pool, project_id: str, since: datetime) -> dict:
    """Cache hit rate and estimated savings from the spans the cache annotated."""
    async with pool.acquire() as conn:
        totals = await conn.fetchrow(
            """
            SELECT COUNT(*) FILTER (WHERE s.metadata->'cache'->>'hit' = 'true')::int  AS hits,
                   COUNT(*) FILTER (WHERE s.metadata->'cache'->>'hit' = 'false')::int AS misses,
                   COUNT(*) FILTER (WHERE s.metadata->'cache'->>'hit' = 'true'
                                      AND s.metadata->'cache'->>'exact' = 'true')::int AS exact_hits,
                   COALESCE(SUM((s.metadata->'cache'->>'saved_usd')::float8)
                            FILTER (WHERE s.metadata->'cache'->>'hit' = 'true'), 0)::float8 AS saved_usd
              FROM spans s
             WHERE s.project_id = $1 AND s.started_at >= $2 AND s.metadata ? 'cache'
            """, project_id, since)
        daily = await conn.fetch(
            """
            SELECT date_trunc('day', s.started_at) AS day,
                   COUNT(*) FILTER (WHERE s.metadata->'cache'->>'hit' = 'true')::int  AS hits,
                   COUNT(*) FILTER (WHERE s.metadata->'cache'->>'hit' = 'false')::int AS misses,
                   COALESCE(SUM((s.metadata->'cache'->>'saved_usd')::float8)
                            FILTER (WHERE s.metadata->'cache'->>'hit' = 'true'), 0)::float8 AS saved_usd
              FROM spans s
             WHERE s.project_id = $1 AND s.started_at >= $2 AND s.metadata ? 'cache'
             GROUP BY 1 ORDER BY 1
            """, project_id, since)
    lookups = totals["hits"] + totals["misses"]
    return {
        "hits": totals["hits"], "misses": totals["misses"], "exact_hits": totals["exact_hits"],
        "lookups": lookups, "hit_rate": (totals["hits"] / lookups) if lookups else None,
        "saved_usd": totals["saved_usd"],
        "daily": [{"day": _day(r["day"]), "hits": r["hits"], "misses": r["misses"],
                   "saved_usd": r["saved_usd"]} for r in daily],
    }
