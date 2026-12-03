"""
apps/worker/tasks/usage.py

Copy the per-organization trace counters that ingest keeps in Redis into Postgres
(usage_monthly), once a minute. Counters are cumulative for the period, so the upsert uses
GREATEST and is safe to repeat; Postgres is the durable record and re-seeds Redis if it is lost.
"""

from __future__ import annotations

import asyncio
import logging
import os

import redis.asyncio as aioredis

from apps.worker.db import pool_context
from packages.tenancy import flush_counters

logger = logging.getLogger("forge.worker.usage")

_UPSERT = ("INSERT INTO usage_monthly (org_id, period, traces) VALUES ($1::uuid, $2, $3) "
           "ON CONFLICT (org_id, period) DO UPDATE "
           "SET traces = GREATEST(usage_monthly.traces, EXCLUDED.traces), updated_at = now()")


def flush_usage_task() -> dict:
    return asyncio.run(_run())


async def _run() -> dict:
    client = aioredis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True)
    try:
        keys = [k async for k in client.scan_iter(match="forge:usage:*", count=500)]
        if not keys:
            return {"written": 0}
        async with pool_context() as pool:
            async with pool.acquire() as conn:
                async def upsert(org_id: str, period: str, n: int) -> None:
                    await conn.execute(_UPSERT, org_id, period, n)

                written = await flush_counters(keys, client.get, upsert)
        logger.info("flushed %d usage counters", written)
        return {"written": written}
    finally:
        await client.aclose()
