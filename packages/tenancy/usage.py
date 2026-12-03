"""
packages/tenancy/usage.py

Usage metering and plan-limit enforcement for ingest.

A "trace" for billing is a span with no parent (a root span), so one traced request counts once
however many child spans it has. Counters live in Redis (one atomic INCRBY per batch, cheap
enough for the ingest path) and are flushed to Postgres usage_monthly every minute; the flush
uses GREATEST so it is idempotent, and a missing counter is re-seeded from Postgres so a Redis
restart does not hand out a fresh allowance.

Enforcement is a hard cap only where the plan has a limit (free tier). A batch that starts under
the cap is accepted whole, so the cap can be exceeded by less than one batch. A refused batch is
not counted. Paid plans have a limit of None (or a high one) and are never refused here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable, Iterable, Optional, Protocol

from .plans import Plan, next_period_start, period_key

COUNTER_TTL = 40 * 24 * 3600          # outlives the month it counts
_KEY_RE = re.compile(r"^forge:usage:([0-9a-f\-]{36}):(\d{6}):(traces)$")


class Counters(Protocol):
    async def incrby(self, key: str, n: int) -> int: ...
    async def get(self, key: str) -> Optional[str]: ...
    async def expire(self, key: str, seconds: int) -> None: ...


@dataclass(frozen=True)
class Decision:
    allowed: bool
    used: int                 # count after this batch if allowed, else the count that blocked it
    limit: Optional[int]
    resets_at: datetime
    retry_after_seconds: int

    @property
    def remaining(self) -> Optional[int]:
        return None if self.limit is None else max(0, self.limit - self.used)


def usage_key(org_id: str, period: str, metric: str = "traces") -> str:
    return f"forge:usage:{org_id}:{period}:{metric}"


def parse_usage_key(key: str) -> Optional[tuple[str, str, str]]:
    m = _KEY_RE.match(key)
    return (m.group(1), m.group(2), m.group(3)) if m else None


def count_traces(spans: Iterable[dict]) -> int:
    """Root spans (no parent) in a batch."""
    return sum(1 for s in spans if not s.get("parent_span_id"))


class UsageMeter:
    def __init__(self, counters: Counters,
                 seed: Optional[Callable[[str, str], Awaitable[int]]] = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        """`seed(org_id, period)` returns the count stored in Postgres, used when Redis has none."""
        self._c, self._seed, self._clock = counters, seed, clock

    async def check_and_incr(self, org_id: str, plan: Plan, n: int) -> Decision:
        now = self._clock()
        resets = next_period_start(now)
        retry = max(1, int((resets - now).total_seconds()))
        if n <= 0:
            used = await self.current(org_id)
            return Decision(True, used, plan.traces_per_month, resets, retry)

        period = period_key(now)
        key = usage_key(org_id, period)
        new = await self._c.incrby(key, n)
        if new == n:                                   # counter was just created: seed and set TTL
            await self._c.expire(key, COUNTER_TTL)
            if self._seed is not None:
                seeded = await self._seed(org_id, period)
                if seeded > 0:
                    new = await self._c.incrby(key, seeded)

        limit = plan.traces_per_month
        if limit is not None and (new - n) >= limit:
            await self._c.incrby(key, -n)              # refused batches do not count
            return Decision(False, new - n, limit, resets, retry)
        return Decision(True, new, limit, resets, retry)

    async def current(self, org_id: str) -> int:
        raw = await self._c.get(usage_key(org_id, period_key(self._clock())))
        return int(raw) if raw else 0


async def flush_counters(keys: Iterable[str], get: Callable[[str], Awaitable[Optional[str]]],
                         upsert: Callable[[str, str, int], Awaitable[None]]) -> int:
    """Copy Redis counters into Postgres. Returns the number of counters written."""
    written = 0
    for key in keys:
        parsed = parse_usage_key(key)
        if parsed is None:
            continue
        org_id, period, _ = parsed
        raw = await get(key)
        if raw is None:
            continue
        await upsert(org_id, period, int(raw))
        written += 1
    return written
