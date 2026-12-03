"""
packages/ops/queue_consumer.py

The span consumer loop, written so a deploy or a database outage does not lose telemetry.

Spans are popped from Redis before they are written, so the old loop lost a batch whenever the
process was killed mid-write or Postgres was briefly unavailable (the per-row fallback failed for
every row and the spans were only logged). This version:

  * re-queues the whole batch at the FRONT of the queue (order preserved) on an infrastructure error
    such as a dropped connection or timeout, backs off, and retries;
  * sends spans that fail for non-infrastructure reasons (bad data) to the dead-letter list WITH the
    error, instead of dropping them, so they can be inspected and replayed;
  * on SIGTERM/SIGINT finishes the batch in hand and exits, so a deploy loses nothing as long as the
    platform's drain window (RAILWAY_DEPLOYMENT_DRAINING_SECONDS) covers one batch;
  * publishes a heartbeat so a hung consumer is detectable from outside.

Remaining risk: a hard kill (SIGKILL after the drain window, OOM) between pop and commit still loses
that one batch. Closing it needs a processing list (LMOVE) with recovery; see docs/runbooks/incidents.md.

Redis, the writer and the clock are injected, so this module has no I/O dependencies of its own.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Awaitable, Callable, Iterable, Optional

logger = logging.getLogger("forge.consumer")

HEARTBEAT_KEY = "forge:heartbeat:consumer"
HEARTBEAT_EVERY_S = 5.0
HEARTBEAT_TTL_S = 90


class TransientError(Exception):
    """Infrastructure problem (database or network). The batch was re-queued; retry later."""


# write(spans) -> list of (span, error_message) that could not be written for non-transient reasons
Writer = Callable[[list[dict]], Awaitable[list[tuple[dict, str]]]]


async def process_batch(redis, items: list[str], write: Writer, *, queue_key: str, dead_key: str,
                        transient: tuple[type[BaseException], ...]) -> dict:
    """Parse and write one popped batch. Raises TransientError after re-queueing on infra failure."""
    spans: list[dict] = []
    dead: list[str] = []
    for item in items:
        try:
            spans.append(json.loads(item)["span"])
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            logger.warning("malformed queue item sent to dead letter: %s", exc)
            dead.append(json.dumps({"raw": item[:2000], "error": f"malformed: {exc}"}))

    failed: list[tuple[dict, str]] = []
    if spans:
        try:
            failed = await write(spans)
        except transient as exc:
            await _requeue(redis, items, queue_key)
            raise TransientError(str(exc)) from exc
        except Exception as exc:
            # Not an outage: a bug or unexpected data. Keep the spans (dead letter) rather than drop them.
            logger.error("writer raised unexpectedly; dead-lettering %d spans: %s", len(spans), exc, exc_info=True)
            failed = [(s, f"writer error: {type(exc).__name__}: {exc}") for s in spans]

    for span, err in failed:
        dead.append(json.dumps({"span": span, "error": err[:500]}, default=str))
    if dead:
        await redis.rpush(dead_key, *dead)
    return {"written": len(spans) - len(failed), "dead": len(dead)}


async def _requeue(redis, items: Iterable[str], queue_key: str) -> None:
    """Put popped items back at the head of the queue, preserving their original order."""
    items = list(items)
    try:
        await redis.lpush(queue_key, *reversed(items))
    except Exception:
        logger.critical("could not re-queue %d spans after a write failure: they are lost", len(items))


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


async def run_consumer(redis, write: Writer, *, queue_key: str, dead_key: str, batch_size: int,
                       poll_interval: float, stop: asyncio.Event,
                       transient: tuple[type[BaseException], ...],
                       clock: Callable[[], float] = time.monotonic, backoff_max: float = 10.0,
                       backoff_base: float = 0.5) -> None:
    """Run until `stop` is set; the batch in progress is always finished first."""
    last_beat = -1e9
    failures = 0
    while not stop.is_set():
        now = clock()
        if now - last_beat >= HEARTBEAT_EVERY_S:
            try:
                await redis.set(HEARTBEAT_KEY, str(int(time.time())), ex=HEARTBEAT_TTL_S)
                last_beat = now
            except Exception as exc:
                logger.warning("heartbeat failed: %s", exc)
        try:
            items = await redis.lpop(queue_key, batch_size)
            if not items:
                failures = 0
                await _wait(stop, poll_interval)
                continue
            await process_batch(redis, items, write, queue_key=queue_key, dead_key=dead_key, transient=transient)
            failures = 0
        except TransientError as exc:
            failures += 1
            delay = min(backoff_max, backoff_base * (2 ** min(failures, 6)))
            logger.error("write failed (%s); batch re-queued, retry in %.1fs (attempt %d)", exc, delay, failures)
            await _wait(stop, delay)
        except (ConnectionError, OSError, asyncio.TimeoutError) as exc:
            failures += 1
            logger.error("redis error: %s; retrying", exc)
            await _wait(stop, min(backoff_max, backoff_base * (2 ** min(failures, 6))))
        except Exception as exc:                      # a bug, not an outage: keep the loop alive
            failures += 1
            logger.error("consumer loop error: %s", exc, exc_info=True)
            await _wait(stop, 1.0)
    logger.info("consumer stopped cleanly")
