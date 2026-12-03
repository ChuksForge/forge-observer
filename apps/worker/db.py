"""
apps/worker/db.py

Database helper for worker tasks.

Every Celery task here is a sync function that calls asyncio.run(), which creates and
then closes a fresh event loop on each invocation. An asyncpg pool is bound to the loop
that created it, so a pool cached across invocations works once and then fails with
"cannot perform operation: another operation is in progress". Tasks therefore open a
pool for the duration of one run and close it afterwards. The cost (a few connections
per 30-60s tick) is negligible next to the correctness problem it removes.

DATABASE_URL is read at call time, so tests can point tasks at a different database.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

import asyncpg


def database_url() -> str:
    return os.getenv("DATABASE_URL", "postgresql://forge:forge@localhost:5432/forge_obs")


@asynccontextmanager
async def pool_context(min_size: int = 1, max_size: int = 5, command_timeout: int = 30):
    pool = await asyncpg.create_pool(
        database_url(), min_size=min_size, max_size=max_size, command_timeout=command_timeout
    )
    try:
        yield pool
    finally:
        await pool.close()
