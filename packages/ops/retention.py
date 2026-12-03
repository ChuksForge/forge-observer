"""
packages/ops/retention.py

Delete old telemetry in small batches so the database does not grow without bound.

`spans` stores full prompts and responses, so it is by far the largest table. Retention comes from the
plan (Plan.retention_days) or, for plans without one (enterprise, the default org), from
FORGE_DEFAULT_RETENTION_DAYS; with neither, nothing is deleted. The job is OFF unless
FORGE_RETENTION_ENABLED=true, and a retention below MIN_RETENTION_DAYS is ignored, so a bad plan
value can never wipe the table.

Deletes run in batches (default 5,000 rows) with a pause between them and a cap per run, so they do
not hold long locks or starve ingest. scoring_jobs rows go with their span (ON DELETE CASCADE).
Aggregates in metrics_hourly are kept. Expired semantic-cache entries are removed too.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from packages.tenancy.plans import Plan, get_plan

logger = logging.getLogger("forge.retention")

MIN_RETENTION_DAYS = 1

_DELETE_BATCH = ("DELETE FROM {table} WHERE ctid = ANY(ARRAY(SELECT ctid FROM {table} "
                 "WHERE project_id = ANY($1::text[]) AND started_at < $2 LIMIT $3))")
_COUNT_OLD = "SELECT COUNT(*) FROM {table} WHERE project_id = ANY($1::text[]) AND started_at < $2"
_DELETE_CACHE = ("DELETE FROM llm_cache WHERE ctid = ANY(ARRAY(SELECT ctid FROM llm_cache "
                 "WHERE expires_at < now() LIMIT $1))")
_TABLES = ("spans", "traces")


@dataclass
class RetentionResult:
    dry_run: bool = False
    deleted: dict[str, int] = field(default_factory=dict)          # table -> rows (or would-be rows)
    groups: dict[int, int] = field(default_factory=dict)           # retention days -> project count
    skipped_projects: int = 0                                      # no retention configured
    capped: bool = False                                           # hit max_batches: more remains


def _rows_affected(status: str) -> int:
    """asyncpg returns a command tag such as 'DELETE 5000'."""
    try:
        return int(status.split()[-1])
    except (ValueError, IndexError):
        return 0


def group_projects(rows: list[tuple[str, str]], plans: dict[str, Plan],
                   default_days: Optional[int]) -> tuple[dict[int, list[str]], int]:
    """Group project keys by retention days. Returns (groups, number of projects skipped)."""
    groups: dict[int, list[str]] = {}
    skipped = 0
    for key, plan_name in rows:
        days = get_plan(plan_name, plans).retention_days
        if days is None:
            days = default_days
        if days is None or days < MIN_RETENTION_DAYS:
            if days is not None:
                logger.warning("ignoring retention of %s days for plan %r (minimum %d)", days, plan_name, MIN_RETENTION_DAYS)
            skipped += 1
            continue
        groups.setdefault(days, []).append(key)
    return groups, skipped


async def purge(conn, plans: dict[str, Plan], *, default_days: Optional[int] = None, batch_size: int = 5000,
                max_batches: int = 200, dry_run: bool = False, pause_s: float = 0.05,
                now: Optional[datetime] = None) -> RetentionResult:
    """Delete expired spans, traces and cache entries on `conn` (an owner connection)."""
    now = now or datetime.now(timezone.utc)
    result = RetentionResult(dry_run=dry_run)
    rows = [(r["key"], r["plan"]) for r in await conn.fetch(
        "SELECT p.key, o.plan FROM projects p JOIN organizations o ON o.id = p.org_id")]
    groups, result.skipped_projects = group_projects(rows, plans, default_days)
    result.groups = {d: len(k) for d, k in groups.items()}

    batches_left = max_batches
    for days, keys in sorted(groups.items()):
        cutoff = now - timedelta(days=days)
        for table in _TABLES:
            if dry_run:
                n = await conn.fetchval(_COUNT_OLD.format(table=table), keys, cutoff)
                result.deleted[table] = result.deleted.get(table, 0) + int(n)
                continue
            while batches_left > 0:
                n = _rows_affected(await conn.execute(_DELETE_BATCH.format(table=table), keys, cutoff, batch_size))
                batches_left -= 1
                result.deleted[table] = result.deleted.get(table, 0) + n
                if n < batch_size:
                    break
                await asyncio.sleep(pause_s)
            else:
                result.capped = True

    if not dry_run:
        total = 0
        while batches_left > 0:
            n = _rows_affected(await conn.execute(_DELETE_CACHE, batch_size))
            batches_left -= 1
            total += n
            if n < batch_size:
                break
        result.deleted["llm_cache"] = total
        if batches_left <= 0:
            result.capped = True
    return result
