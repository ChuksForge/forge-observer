"""
apps/worker/tasks/evaluation.py

Celery task wrapper for EvalRunner. Triggered by POST /evals/runs, the CLI
(scripts/run_evals.py), or celery_run_eval.delay(...).
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional

import asyncpg

from packages.evaluation.runner import EvalRunner

logger = logging.getLogger("forge.worker.tasks.evaluation")

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://forge:forge@localhost:5432/forge_obs")


def run_eval_task(suite_id: str, project_id: str, model: Optional[str] = None,
                  system_prompt: Optional[str] = None, prompt_version: Optional[str] = None,
                  tags_filter: Optional[list[str]] = None,
                  dataset_path: Optional[str] = None) -> dict:
    """Synchronous Celery entry point. Returns a run summary dict; never raises."""
    try:
        result = asyncio.run(_run_eval(suite_id, project_id, model, system_prompt,
                                       prompt_version, tags_filter, dataset_path))
        logger.info("Eval run complete | suite=%s run=%s passed=%d/%d regressions=%d",
                    suite_id, result.get("run_id", "?"), result.get("passed_cases", 0),
                    result.get("total_cases", 0), len(result.get("regressions", [])))
        return {"status": "ok", **result}
    except Exception as exc:
        logger.error("Eval task failed for suite %s: %s", suite_id, exc, exc_info=True)
        return {"status": "error", "suite_id": suite_id, "project_id": project_id,
                "error": str(exc)}


async def _run_eval(suite_id: str, project_id: str, model: Optional[str],
                    system_prompt: Optional[str], prompt_version: Optional[str],
                    tags_filter: Optional[list[str]], dataset_path: Optional[str]) -> dict:
    # A fresh pool per run: asyncio.run() creates a new event loop each call, and an
    # asyncpg pool is bound to the loop that created it, so it cannot be cached.
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5, command_timeout=60)
    try:
        runner = EvalRunner(
            pool=pool,
            model=model or os.getenv("FORGE_EVAL_DEFAULT_MODEL", "claude-haiku-4-5-20251001"),
            system_prompt=system_prompt,
        )
        dataset = None
        if dataset_path:
            from packages.evaluation.datasets.loader import load_dataset
            dataset = load_dataset(dataset_path)

        result = await runner.run_suite(suite_id=suite_id, dataset=dataset,
                                        prompt_version=prompt_version, tags_filter=tags_filter)
        return result.to_summary_dict()
    finally:
        await pool.close()
