"""
apps/ingest/queue_producer.py

Redis queue producer — takes validated span dicts and pushes them to the
ingest queue for async processing by the Celery worker.

Design:
- Uses Redis RPUSH (list) for simplicity and ordering
- JSON-serializes spans — no binary protocols at this stage
- Queue key: "forge:ingest:spans"
- Includes a dead-letter queue for spans that fail multiple delivery attempts
- Pipeline batching: pushes an entire batch in one Redis round-trip
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Optional

import redis.asyncio as aioredis
from redis.asyncio import Redis

logger = logging.getLogger("forge.ingest.queue")

INGEST_QUEUE_KEY = "forge:ingest:spans"
DEAD_LETTER_KEY = "forge:ingest:dead_letter"
MAX_QUEUE_SIZE = 100_000  # Safety cap — reject if exceeded


class QueueProducer:
    """
    Async Redis producer. One instance per FastAPI app (held in app state).

    Args:
        redis_url:    Redis connection string, e.g. "redis://localhost:6379/0"
        queue_key:    Redis list key for the ingest queue
        max_size:     Drop spans if queue exceeds this length (backpressure)
    """

    def __init__(
        self,
        redis_url: str,
        queue_key: str = INGEST_QUEUE_KEY,
        max_size: int = MAX_QUEUE_SIZE,
    ):
        self.redis_url = redis_url
        self.queue_key = queue_key
        self.max_size = max_size
        self._redis: Optional[Redis] = None

    async def connect(self) -> None:
        self._redis = await aioredis.from_url(
            self.redis_url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
        )
        # Verify connection
        await self._redis.ping()
        logger.info("Queue producer connected to Redis")

    async def disconnect(self) -> None:
        if self._redis:
            await self._redis.aclose()
            logger.info("Queue producer disconnected")

    async def push_batch(self, spans: list[dict]) -> tuple[int, int]:
        """
        Push a batch of validated span dicts to the Redis queue.

        Returns:
            (accepted_count, dropped_count) — spans may be dropped if queue is full
        """
        if not self._redis:
            raise RuntimeError("QueueProducer not connected. Call await producer.connect() first.")

        if not spans:
            return 0, 0

        # Check queue depth (backpressure)
        current_depth = await self._redis.llen(self.queue_key)
        if current_depth >= self.max_size:
            logger.error(
                "Ingest queue full (%d/%d). Dropping %d spans.",
                current_depth,
                self.max_size,
                len(spans),
            )
            return 0, len(spans)

        # Serialize all spans
        serialized = []
        for span in spans:
            try:
                envelope = {
                    "span": span,
                    "enqueued_at": datetime.utcnow().isoformat(),
                    "attempts": 0,
                }
                serialized.append(json.dumps(envelope, default=str))
            except (TypeError, ValueError) as e:
                logger.warning("Failed to serialize span %s: %s", span.get("span_id"), e)

        if not serialized:
            return 0, len(spans)

        # Pipeline push — one round-trip for the entire batch
        async with self._redis.pipeline(transaction=False) as pipe:
            for item in serialized:
                pipe.rpush(self.queue_key, item)
            await pipe.execute()

        logger.debug("Enqueued %d spans to %s", len(serialized), self.queue_key)
        return len(serialized), len(spans) - len(serialized)

    async def queue_depth(self) -> int:
        """Current number of spans waiting to be processed."""
        if not self._redis:
            return -1
        return await self._redis.llen(self.queue_key)

    async def dead_letter_depth(self) -> int:
        """Spans that failed processing and ended up in the DLQ."""
        if not self._redis:
            return -1
        return await self._redis.llen(DEAD_LETTER_KEY)

    async def pipeline_status(self, max_heartbeat_age_s: int = 60, max_queue_depth: int = 10_000) -> dict:
        """Is the whole pipeline moving? Used by uptime monitoring (HTTP 503 when it is not)."""
        import time
        out: dict = {"queue_depth": await self.queue_depth(), "dead_letter_depth": await self.dead_letter_depth()}
        beat = await self._redis.get("forge:heartbeat:consumer") if self._redis else None
        age = (time.time() - int(beat)) if beat and str(beat).isdigit() else None
        out["consumer_heartbeat_age_s"] = None if age is None else round(age, 1)
        problems = []
        if age is None or age > max_heartbeat_age_s:
            problems.append("consumer heartbeat missing or stale")
        if out["queue_depth"] > max_queue_depth:
            problems.append(f"queue depth above {max_queue_depth}")
        out["status"] = "ok" if not problems else "degraded"
        out["problems"] = problems
        return out

    async def health_check(self) -> dict:
        """Returns queue health metrics."""
        try:
            depth = await self.queue_depth()
            dlq_depth = await self.dead_letter_depth()
            return {
                "status": "ok",
                "queue_depth": depth,
                "dead_letter_depth": dlq_depth,
                "queue_key": self.queue_key,
            }
        except Exception as e:
            return {"status": "error", "error": str(e)}
