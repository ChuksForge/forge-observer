"""
apps/worker/worker.py

ForgeObserver worker — two processes in one file:

  1. SPAN CONSUMER  (run directly: python -m apps.worker.worker)
     Async loop that polls Redis list "forge:ingest:spans",
     batch-reads up to 50 items, writes to Postgres via asyncpg.
     Runs indefinitely. Restart on crash via Docker restart policy.

  2. CELERY APP     (run via: celery -A apps.worker.worker worker --beat)
     Periodic task scheduler:
       - aggregate_metrics:  every 60s  → updates metrics_hourly
       - denormalize_traces: every 30s  → updates traces table
       - score_hallucination: every 30s
       - evaluate_alerts:    every 60s

Both processes share this module so Celery can import the task functions.
In production, run them as separate Docker services:
  - forge_worker_consumer: python -m apps.worker.worker
  - forge_worker_beat:     celery -A apps.worker.worker beat --loglevel=info
  - forge_worker_celery:   celery -A apps.worker.worker worker --loglevel=info

Architectural invariants inherited from BOS:
  - Beat runs at EXACTLY 1 replica (redbeat locking if needed at scale)
  - No clean ORM — raw asyncpg for all DB writes
  - Money / costs stored as DECIMAL(12,8) in Postgres, float64 in Python
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime

import signal

import asyncpg
from celery import Celery
from packages.ops.logging_setup import configure_logging, init_sentry
from packages.ops.prodcheck import enforce
from packages.ops.queue_consumer import run_consumer
from celery.schedules import crontab

from apps.worker.tasks.aggregation import aggregate_metrics_task, backfill_task
from apps.worker.tasks.traces import denormalize_traces_task
from apps.worker.tasks.hallucination import score_hallucination_task, score_span_now_task
from apps.worker.tasks.evaluation import run_eval_task
from apps.worker.tasks.alerting import evaluate_alerts_task
from apps.worker.tasks.usage import flush_usage_task
from apps.worker.tasks.retention import retention_task

logger = logging.getLogger("forge.worker")

# ── Configuration ─────────────────────────────────────────────────────────────

REDIS_URL    = os.getenv("REDIS_URL",    "redis://localhost:6379/0")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://forge:forge@localhost:5432/forge_obs")

INGEST_QUEUE_KEY  = "forge:ingest:spans"
DEAD_LETTER_KEY   = "forge:ingest:dead_letter"
POLL_BATCH_SIZE   = 50
POLL_INTERVAL_SEC = 0.1   # 100ms — low latency, low CPU at idle


# ── Celery app ────────────────────────────────────────────────────────────────

celery_app = Celery("forge_worker", broker=REDIS_URL, backend=REDIS_URL)

from celery.signals import setup_logging, worker_init, beat_init   # noqa: E402


@setup_logging.connect
def _celery_logging(**_):
    """Replace Celery's own logging setup so output is structured and secret-safe."""
    configure_logging(os.getenv("FORGE_SERVICE_NAME", "celery"))


@worker_init.connect
def _celery_worker_init(**_):
    enforce(os.environ, "worker")
    init_sentry(os.getenv("FORGE_SERVICE_NAME", "celery"))


@beat_init.connect
def _celery_beat_init(**_):
    enforce(os.environ, "beat")
    init_sentry("beat")

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    worker_prefetch_multiplier=1,   # one task at a time per worker thread
    task_acks_late=True,            # ack only after successful processing
    task_reject_on_worker_lost=True,

    # ── Beat schedule ─────────────────────────────────────────────────────────
    beat_schedule={
        # Core: aggregation + trace denorm
        "aggregate-metrics": {
            "task":     "forge.aggregate_metrics",
            "schedule": 60.0,      # every 60 seconds
        },
        "denormalize-traces": {
            "task":     "forge.denormalize_traces",
            "schedule": 30.0,      # every 30 seconds
        },
        # Hallucination scoring
        "score-hallucination": {
            "task":     "forge.score_hallucination",
            "schedule": 30.0,       # every 30 seconds
        },
        "evaluate-alerts": {
            "task":     "forge.evaluate_alerts",
            "schedule": 60.0,
        },
        # Persist per-organization usage counters from Redis
        # Retention: delete telemetry past its retention (does nothing unless FORGE_RETENTION_ENABLED=true)
        "retention": {
            "task":     "forge.retention",
            "schedule": 6 * 3600.0,
        },
        "flush-usage": {
            "task":     "forge.flush_usage",
            "schedule": 60.0,
        },
    },
)

# ── Register tasks ────────────────────────────────────────────────────────────

@celery_app.task(name="forge.aggregate_metrics", bind=True, max_retries=3)
def celery_aggregate_metrics(self):
    """Celery-registered wrapper for aggregate_metrics_task."""
    try:
        return aggregate_metrics_task()
    except Exception as exc:
        raise self.retry(exc=exc, countdown=10)


@celery_app.task(name="forge.denormalize_traces", bind=True, max_retries=3)
def celery_denormalize_traces(self):
    """Celery-registered wrapper for denormalize_traces_task."""
    try:
        return denormalize_traces_task()
    except Exception as exc:
        raise self.retry(exc=exc, countdown=5)


@celery_app.task(name="forge.retention")
def celery_retention():
    """Delete expired spans, traces and cache entries in small batches."""
    return retention_task()


@celery_app.task(name="forge.flush_usage")
def celery_flush_usage():
    """Persist Redis usage counters to usage_monthly."""
    return flush_usage_task()


@celery_app.task(name="forge.evaluate_alerts")
def celery_evaluate_alerts(project_id: str | None = None):
    """Evaluate alert rules (beat: every 60s)."""
    return evaluate_alerts_task(project_id=project_id)


@celery_app.task(name="forge.backfill_metrics")
def celery_backfill_metrics(hours: int = 24, project_id: str | None = None):
    """On-demand backfill — can be triggered via Celery CLI or dashboard."""
    return backfill_task(hours=hours, project_id=project_id)


@celery_app.task(name="forge.score_hallucination", bind=True, max_retries=2)
def celery_score_hallucination(self):
    """Celery-registered hallucination scoring task (runs every 30s via beat)."""
    try:
        return score_hallucination_task()
    except Exception as exc:
        raise self.retry(exc=exc, countdown=10)


@celery_app.task(name="forge.score_span_now")
def celery_score_span_now(span_id: str):
    """On-demand single-span scoring — called from dashboard re-score action."""
    return score_span_now_task(span_id)


@celery_app.task(name="forge.run_eval", bind=True, max_retries=1, time_limit=1800)
def celery_run_eval(self, suite_id: str, project_id: str, **kwargs):
    """Run an evaluation suite — dispatched from the dashboard or CLI."""
    try:
        return run_eval_task(suite_id=suite_id, project_id=project_id, **kwargs)
    except Exception as exc:
        raise self.retry(exc=exc, countdown=30)


# ── Span consumer ─────────────────────────────────────────────────────────────

async def consume_ingest_queue():
    """
    Main span consumer loop.

    Polls Redis INGEST_QUEUE_KEY, batch-reads up to POLL_BATCH_SIZE items,
    deserializes and writes to Postgres. Runs indefinitely.

    Error handling:
    - Individual span parse errors: log and skip (don't crash the batch)
    - Batch DB write errors: log, attempt individual fallback inserts
    - Redis/network errors: log and retry after 1 second
    - Malformed envelopes land in DEAD_LETTER_KEY for inspection
    """
    import redis.asyncio as aioredis

    redis_client = await aioredis.from_url(
        REDIS_URL, decode_responses=True,
        socket_connect_timeout=5, socket_timeout=5,
    )
    db_pool = await asyncpg.create_pool(
        DATABASE_URL, min_size=2, max_size=10, command_timeout=30
    )

    logger.info(
        "Span consumer started | queue=%s | batch=%d | poll=%.1fs",
        INGEST_QUEUE_KEY, POLL_BATCH_SIZE, POLL_INTERVAL_SEC,
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)        # finish the batch in hand, then exit

    await run_consumer(
        redis_client, lambda spans: _write_spans(db_pool, spans),
        queue_key=INGEST_QUEUE_KEY, dead_key=DEAD_LETTER_KEY, batch_size=POLL_BATCH_SIZE,
        poll_interval=POLL_INTERVAL_SEC, stop=stop, transient=TRANSIENT_ERRORS)

    await db_pool.close()
    await redis_client.aclose()


# ── DB writer ─────────────────────────────────────────────────────────────────

_INSERT_SPAN_SQL = """
    INSERT INTO spans (
        span_id, trace_id, parent_span_id, project_id,
        name, kind, status,
        model, provider, prompt, response, system_prompt,
        latency_ms, input_tokens, output_tokens, total_tokens,
        cache_read_tokens, cache_write_tokens, cost_usd,
        prompt_version, error, metadata,
        started_at, ended_at, created_at
    ) VALUES (
        $1,  $2,  $3,  $4,
        $5,  $6,  $7,
        $8,  $9,  $10, $11, $12,
        $13, $14, $15, $16,
        $17, $18, $19,
        $20, $21, $22::jsonb,
        $23, $24, NOW()
    )
    ON CONFLICT (span_id) DO NOTHING
"""


TRANSIENT_ERRORS: tuple = (
    ConnectionError, OSError, asyncio.TimeoutError,
    asyncpg.PostgresConnectionError, asyncpg.CannotConnectNowError, asyncpg.TooManyConnectionsError,
    asyncpg.InterfaceError,
)


async def _write_spans(pool: asyncpg.Pool, spans: list[dict]) -> list[tuple[dict, str]]:
    """
    Batch-insert spans. If the batch fails for a data reason, retry row by row and RETURN the rows
    that still fail (the caller dead-letters them). Connection-level errors propagate so the caller
    can re-queue the whole batch instead of dropping it.
    """
    rows = [_to_row(s) for s in spans]
    async with pool.acquire() as conn:
        try:
            await conn.executemany(_INSERT_SPAN_SQL, rows)
            logger.debug("wrote %d spans to Postgres", len(rows))
            return []
        except TRANSIENT_ERRORS:
            raise
        except Exception as e:
            logger.error("batch insert failed (%d spans): %s; trying individually", len(rows), e)
        failed: list[tuple[dict, str]] = []
        for span, row in zip(spans, rows):
            try:
                await conn.execute(_INSERT_SPAN_SQL, *row)
            except TRANSIENT_ERRORS:
                raise
            except Exception as ie:
                logger.error("span %s could not be written: %s", row[0], ie)
                failed.append((span, str(ie)))
        logger.info("individual fallback: %d ok, %d dead-lettered", len(rows) - len(failed), len(failed))
        return failed


def _to_row(span: dict) -> tuple:
    """Map a validated span dict → asyncpg parameter tuple for _INSERT_SPAN_SQL."""
    tc = span.get("token_counts", {})

    def parse_dt(v):
        if v is None:
            return None
        if isinstance(v, datetime):
            return v
        return datetime.fromisoformat(str(v))

    return (
        span.get("span_id"),
        span.get("trace_id"),
        span.get("parent_span_id"),
        span.get("project_id", ""),
        span.get("name", "llm_call"),
        span.get("kind", "llm"),
        span.get("status", "ok"),
        span.get("model", ""),
        span.get("provider", ""),
        span.get("prompt", ""),
        span.get("response", ""),
        span.get("system_prompt"),
        span.get("latency_ms", 0),
        tc.get("input_tokens", 0),
        tc.get("output_tokens", 0),
        tc.get("total_tokens", 0),
        tc.get("cache_read_tokens"),
        tc.get("cache_write_tokens"),
        span.get("cost_usd", 0.0),
        span.get("prompt_version"),
        span.get("error"),
        json.dumps(span.get("metadata", {})),
        parse_dt(span.get("started_at")),
        parse_dt(span.get("ended_at")),
    )


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    configure_logging("consumer")
    enforce(os.environ, "worker")
    init_sentry("consumer")
    asyncio.run(consume_ingest_queue())
