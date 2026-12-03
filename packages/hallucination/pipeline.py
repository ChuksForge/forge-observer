"""
packages/hallucination/pipeline.py

Hallucination scoring pipeline — orchestrates all detectors.

This is the single entry point called by the Celery task.
It:
  1. Fetches the unscored span from Postgres
  2. Runs all configured detectors (concurrently where safe)
  3. Aggregates results into a HallucinationScore
  4. Writes scores back to spans table
  5. Records full detail in scoring_jobs table

Design decisions:
  - LLM judge always runs (unless API key missing)
  - Self-consistency runs only if FORGE_SELF_CONSISTENCY_ENABLED=true
  - Retrieval check runs only if span has retrieved_chunks in metadata
  - Detectors run concurrently via asyncio.gather
  - Pipeline NEVER raises — errors are caught, span gets score=None, error logged
  - Idempotent: re-running scores an already-scored span (overwrites)

Performance:
  - LLM judge: ~800ms (Haiku, cached prompt)
  - Self-consistency: ~2400ms (3 × 800ms concurrent)
  - Retrieval check: <5ms (pure Python)
  - Total typical latency: ~900ms (judge + retrieval, no self-consistency)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional

import asyncpg

from .scoring import aggregate_detector_results, HallucinationScore
from .detectors.llm_judge       import LLMJudgeDetector
from .detectors.self_consistency import SelfConsistencyDetector
from .detectors.retrieval_check  import RetrievalCheckDetector

logger = logging.getLogger("forge.hallucination.pipeline")

# How many spans to score per pipeline batch call
DEFAULT_BATCH_SIZE = int(os.getenv("FORGE_SCORING_BATCH_SIZE", "10"))


# ── DB queries ────────────────────────────────────────────────────────────────

_FETCH_UNSCORED_SQL = """
    SELECT
        span_id, trace_id, project_id,
        model, provider, prompt, response, system_prompt,
        metadata, started_at
    FROM spans
    WHERE hallucination_score IS NULL
      AND response IS NOT NULL
      AND response != ''
      AND status != 'error'
    ORDER BY started_at DESC
    LIMIT $1
"""

_FETCH_SPAN_BY_ID_SQL = """
    SELECT
        span_id, trace_id, project_id,
        model, provider, prompt, response, system_prompt,
        metadata, started_at
    FROM spans
    WHERE span_id = $1
"""

_WRITE_SCORES_SQL = """
    UPDATE spans SET
        hallucination_score = $2,
        relevance_score     = NULL,
        scored_at           = $3
    WHERE span_id = $1
"""

_UPSERT_SCORING_JOB_SQL = """
    INSERT INTO scoring_jobs (
        span_id, score, severity, reasoning,
        flagged_claims, detector_scores,
        detectors_run, total_latency_ms,
        error, scored_at
    ) VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, $7, $8, $9, $10)
    ON CONFLICT (span_id)
    DO UPDATE SET
        score            = EXCLUDED.score,
        severity         = EXCLUDED.severity,
        reasoning        = EXCLUDED.reasoning,
        flagged_claims   = EXCLUDED.flagged_claims,
        detector_scores  = EXCLUDED.detector_scores,
        detectors_run    = EXCLUDED.detectors_run,
        total_latency_ms = EXCLUDED.total_latency_ms,
        error            = EXCLUDED.error,
        scored_at        = EXCLUDED.scored_at
"""


# ── Pipeline ──────────────────────────────────────────────────────────────────

class HallucinationPipeline:
    """
    Orchestrates hallucination scoring across all detectors.

    Args:
        anthropic_api_key: Override for ANTHROPIC_API_KEY env var
        judge_model:       Override judge model
        enable_self_consistency: Run self-consistency detector
    """

    def __init__(
        self,
        anthropic_api_key: Optional[str] = None,
        judge_model: Optional[str] = None,
        enable_self_consistency: bool = False,
    ):
        api_key = anthropic_api_key or os.getenv("ANTHROPIC_API_KEY", "")

        self.judge = LLMJudgeDetector(
            api_key=api_key,
            model=judge_model or os.getenv("FORGE_JUDGE_MODEL", "claude-haiku-4-5-20251001"),
        )
        self.self_consistency = SelfConsistencyDetector(api_key=api_key)
        self.retrieval_check  = RetrievalCheckDetector()
        self.enable_self_consistency = enable_self_consistency

    async def score_span(
        self,
        span_id:       str,
        prompt:        str,
        response:      str,
        system_prompt: Optional[str] = None,
        metadata:      Optional[dict] = None,
        model:         str = "",
    ) -> HallucinationScore:
        """
        Score a single span. Runs all applicable detectors concurrently.
        Never raises.
        """
        t_start = time.perf_counter()
        meta    = metadata or {}

        # Build detector coroutines
        coros = [
            self.judge.run(
                span_id=span_id,
                prompt=prompt,
                response=response,
                system_prompt=system_prompt,
            ),
            self.retrieval_check.run(
                span_id=span_id,
                prompt=prompt,
                response=response,
                system_prompt=system_prompt,
                metadata=meta,
            ),
        ]

        if self.enable_self_consistency:
            # Use the same model as the original span for consistency
            self.self_consistency.model = model or self.self_consistency.model
            coros.append(
                self.self_consistency.run(
                    span_id=span_id,
                    prompt=prompt,
                    response=response,
                    system_prompt=system_prompt,
                )
            )

        # Run all detectors concurrently
        results = await asyncio.gather(*coros, return_exceptions=True)

        # Convert exceptions to skipped results
        from .scoring import DetectorResult
        clean_results = []
        detector_names = ["llm_judge", "retrieval_check", "self_consistency"]

        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.error("Detector %s raised: %s", detector_names[i], result)
                clean_results.append(DetectorResult(
                    detector=detector_names[i],
                    skipped=True,
                    skip_reason=f"Uncaught exception: {type(result).__name__}",
                ))
            else:
                clean_results.append(result)

        score = aggregate_detector_results(span_id, clean_results)
        score.total_latency_ms = int((time.perf_counter() - t_start) * 1000)
        return score

    async def score_batch(
        self,
        pool:       asyncpg.Pool,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> dict:
        """
        Fetch and score a batch of unscored spans from Postgres.
        Called by the Celery task every N seconds.

        Returns summary dict: {scored, skipped, errors, duration_ms}
        """
        t_start = time.perf_counter()

        async with pool.acquire() as conn:
            rows = await conn.fetch(_FETCH_UNSCORED_SQL, batch_size)

        if not rows:
            return {"scored": 0, "skipped": 0, "errors": 0, "duration_ms": 0}

        scored = skipped = errors = 0

        # Score concurrently but cap parallelism at 5 to avoid rate limits
        sem = asyncio.Semaphore(5)

        async def score_and_write(row):
            nonlocal scored, skipped, errors
            async with sem:
                try:
                    meta = {}
                    if row["metadata"]:
                        try:
                            meta = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else row["metadata"]
                        except Exception:
                            pass

                    hs = await self.score_span(
                        span_id=row["span_id"],
                        prompt=row["prompt"] or "",
                        response=row["response"] or "",
                        system_prompt=row["system_prompt"],
                        metadata=meta,
                        model=row["model"] or "",
                    )

                    if hs.detectors_run == 0:
                        # No detector produced a score (e.g. no API key, judge down).
                        # Leave the span unscored so it is retried, rather than
                        # permanently recording it as clean.
                        skipped += 1
                        return

                    await _persist_score(pool, hs)
                    scored += 1

                except Exception as e:
                    logger.error("Failed to score span %s: %s", row["span_id"], e)
                    errors += 1

        await asyncio.gather(*[score_and_write(row) for row in rows])

        duration_ms = int((time.perf_counter() - t_start) * 1000)
        logger.info(
            "Scoring batch complete | scored=%d skipped=%d errors=%d duration=%dms",
            scored, skipped, errors, duration_ms,
        )
        return {
            "scored":      scored,
            "skipped":     skipped,
            "errors":      errors,
            "duration_ms": duration_ms,
        }

    async def score_span_by_id(
        self,
        pool:    asyncpg.Pool,
        span_id: str,
    ) -> Optional[HallucinationScore]:
        """
        Score a specific span by ID (for on-demand re-scoring from the dashboard).
        Returns None if span not found.
        """
        async with pool.acquire() as conn:
            row = await conn.fetchrow(_FETCH_SPAN_BY_ID_SQL, span_id)

        if not row:
            return None

        meta = {}
        if row["metadata"]:
            try:
                meta = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else row["metadata"]
            except Exception:
                pass

        hs = await self.score_span(
            span_id=row["span_id"],
            prompt=row["prompt"] or "",
            response=row["response"] or "",
            system_prompt=row["system_prompt"],
            metadata=meta,
            model=row["model"] or "",
        )

        if hs.detectors_run == 0:
            return hs        # nothing scored it: leave the span unscored

        await _persist_score(pool, hs)
        return hs


async def _persist_score(pool: asyncpg.Pool, hs: HallucinationScore) -> None:
    """Write score back to spans table and scoring_jobs table."""
    now = datetime.now(timezone.utc)

    async with pool.acquire() as conn:
        # Update spans table
        await conn.execute(_WRITE_SCORES_SQL, hs.span_id, hs.score, now)

        # Upsert full detail to scoring_jobs
        try:
            await conn.execute(
                _UPSERT_SCORING_JOB_SQL,
                hs.span_id,
                hs.score,
                hs.severity.value,
                hs.reasoning[:2000] if hs.reasoning else "",
                json.dumps(hs.flagged_claims),
                json.dumps(hs.detector_scores),
                hs.detectors_run,
                hs.total_latency_ms,
                hs.error,
                now,
            )
        except Exception as e:
            # scoring_jobs table may not exist yet (migration not applied)
            logger.warning("Could not write to scoring_jobs: %s", e)

    logger.debug(
        "Persisted score for span %s | score=%.3f severity=%s",
        hs.span_id, hs.score, hs.severity.value,
    )
