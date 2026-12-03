"""
scripts/score_backfill.py

Scores one batch (50) of unscored spans directly, without Docker or Celery.

Usage:
    make score-backfill
    # or: PYTHONPATH=. python3 scripts/score_backfill.py

Needs DATABASE_URL (defaults to the local docker-compose Postgres) and the same
hallucination-scoring settings as the worker (see .env.example).
"""

from __future__ import annotations

import asyncio
import os
import sys

import asyncpg

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from packages.hallucination.pipeline import HallucinationPipeline  # noqa: E402

DEFAULT_URL = "postgresql://forge:forge@localhost:5432/forge_obs"
BATCH_SIZE = 50


async def run() -> None:
    pool = await asyncpg.create_pool(os.getenv("DATABASE_URL", DEFAULT_URL), min_size=1, max_size=3)
    try:
        result = await HallucinationPipeline().score_batch(pool, batch_size=BATCH_SIZE)
        print(result)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(run())
