"""
apps/worker/tasks/retention.py: scheduled data retention (see packages/ops/retention.py).

Off unless FORGE_RETENTION_ENABLED=true. FORGE_DEFAULT_RETENTION_DAYS covers plans without their
own retention (enterprise, the default org); leave it unset to keep that data forever.
FORGE_RETENTION_DRY_RUN=true reports what would be deleted without deleting.
"""

from __future__ import annotations

import asyncio
import logging
import os

from apps.worker.db import pool_context
from packages.ops.retention import purge
from packages.tenancy import load_plans

logger = logging.getLogger("forge.worker.retention")


def retention_task() -> dict:
    if os.getenv("FORGE_RETENTION_ENABLED", "false").lower() != "true":
        return {"enabled": False}
    return asyncio.run(_run())


async def _run() -> dict:
    default = os.getenv("FORGE_DEFAULT_RETENTION_DAYS")
    dry = os.getenv("FORGE_RETENTION_DRY_RUN", "false").lower() == "true"
    async with pool_context() as pool:
        async with pool.acquire() as conn:
            res = await purge(conn, load_plans(), default_days=int(default) if default else None,
                              batch_size=int(os.getenv("FORGE_RETENTION_BATCH", "5000")),
                              max_batches=int(os.getenv("FORGE_RETENTION_MAX_BATCHES", "200")), dry_run=dry)
    logger.info("retention %s: %s (groups=%s, skipped=%d, capped=%s)",
                "dry run" if dry else "done", res.deleted, res.groups, res.skipped_projects, res.capped)
    return {"enabled": True, "dry_run": dry, "deleted": res.deleted, "capped": res.capped}
