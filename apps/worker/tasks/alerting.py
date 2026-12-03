"""
apps/worker/tasks/alerting.py

Celery task: evaluate alert rules (beat: every 60s). ENABLE_ALERTING=false pauses it.
Overlapping runs are prevented inside the engine by a Postgres advisory lock.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional

from apps.worker.db import pool_context
from packages.alerts.evaluators.engine import AlertEngine

logger = logging.getLogger("forge.worker.tasks.alerting")


def evaluate_alerts_task(project_id: Optional[str] = None) -> dict:
    """Celery entry point. Returns a summary dict; never raises."""
    if os.getenv("ENABLE_ALERTING", "true").lower() == "false":
        return {"status": "disabled"}
    try:
        report = asyncio.run(_run(project_id))
        summary = {k: v for k, v in report.to_dict().items() if k != "details"}
        if report.fired or report.resolved or report.errors or report.notifications_failed:
            logger.info("Alert evaluation | %s", summary)
        return {"status": "skipped_locked" if report.skipped_locked else "ok", **summary}
    except Exception as exc:
        logger.error("Alert evaluation failed: %s", exc, exc_info=True)
        return {"status": "error", "error": str(exc)}


async def _run(project_id: Optional[str]):
    async with pool_context(max_size=6) as pool:
        return await AlertEngine(pool).run(project_id=project_id)
