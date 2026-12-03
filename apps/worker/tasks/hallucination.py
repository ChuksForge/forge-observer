"""
apps/worker/tasks/hallucination.py

Celery tasks for hallucination scoring (beat: every 30s) plus an on-demand single-span
task. The pipeline object holds no event-loop-bound resources and is cached; the
database pool is opened per run (see apps/worker/db.py).
"""

from __future__ import annotations

import asyncio
import logging
import os

from apps.worker.db import pool_context
from packages.hallucination.pipeline import HallucinationPipeline

logger = logging.getLogger("forge.worker.tasks.hallucination")

_pipeline: HallucinationPipeline | None = None


def _get_pipeline() -> HallucinationPipeline:
    global _pipeline
    if _pipeline is None:
        _pipeline = HallucinationPipeline(
            enable_self_consistency=(
                os.getenv("FORGE_SELF_CONSISTENCY_ENABLED", "false").lower() == "true"
            )
        )
    return _pipeline


def score_hallucination_task() -> dict:
    """Celery entry point. Scores a batch of unscored spans; never raises."""
    try:
        result = asyncio.run(_run_scoring_batch())
        logger.info("Hallucination scoring | scored=%d skipped=%d errors=%d duration=%dms",
                    result.get("scored", 0), result.get("skipped", 0),
                    result.get("errors", 0), result.get("duration_ms", 0))
        return {"status": "ok", **result}
    except Exception as exc:
        logger.error("Hallucination scoring task failed: %s", exc, exc_info=True)
        return {"status": "error", "error": str(exc)}


async def _run_scoring_batch() -> dict:
    async with pool_context() as pool:
        return await _get_pipeline().score_batch(pool)


def score_span_now_task(span_id: str) -> dict:
    """On-demand: score one span (dashboard re-score action)."""
    try:
        result = asyncio.run(_score_one(span_id))
        if result is None:
            return {"status": "not_found", "span_id": span_id}
        if result.detectors_run == 0:
            return {"status": "unscored", "span_id": span_id, "reason": result.reasoning}
        return {"status": "ok", "span_id": span_id, "score": result.score,
                "severity": result.severity.value}
    except Exception as exc:
        logger.error("On-demand scoring failed for span %s: %s", span_id, exc)
        return {"status": "error", "span_id": span_id, "error": str(exc)}


async def _score_one(span_id: str):
    async with pool_context() as pool:
        return await _get_pipeline().score_span_by_id(pool, span_id)
