"""
packages/tenancy/pg.py

Small asyncpg/Redis helpers shared by the API and the ingest service.
"""

from __future__ import annotations

import time
from typing import Awaitable, Callable, Optional

from .resolver import KeyRecord


def make_key_fetch(pool) -> Callable[[str], Awaitable[Optional[KeyRecord]]]:
    """KeyResolver `fetch` backed by the forge_lookup_api_key() SQL function (cross-tenant by design)."""

    async def fetch(digest: str) -> Optional[KeyRecord]:
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM forge_lookup_api_key($1)", digest)
        if row is None:
            return None
        exp = row["r_expires_at"]
        return KeyRecord(key_id=str(row["r_key_id"]), org_id=str(row["r_org_id"]),
                         project_id=str(row["r_project_id"]), project_key=row["r_project_key"],
                         plan=row["r_plan"], scopes=tuple(row["r_scopes"] or ()),
                         expires_at=exp.timestamp() if exp else None)

    return fetch


def make_seed(pool) -> Callable[[str, str], Awaitable[int]]:
    """UsageMeter `seed`: the trace count Postgres already has for (org, period)."""

    async def seed(org_id: str, period: str) -> int:
        async with pool.acquire() as conn:
            v = await conn.fetchval(
                "SELECT traces FROM usage_monthly WHERE org_id = $1::uuid AND period = $2", org_id, period)
        return int(v or 0)

    return seed


class MemoryCache:
    """In-process AsyncCache used when Redis is not configured (single-process dev)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._d: dict[str, tuple[str, float]] = {}
        self._clock = clock

    async def get(self, key: str) -> Optional[str]:
        item = self._d.get(key)
        if item is None:
            return None
        value, expires = item
        if self._clock() >= expires:
            del self._d[key]
            return None
        return value

    async def set(self, key: str, value: str, ex: int) -> None:
        self._d[key] = (value, self._clock() + ex)

    async def delete(self, *keys: str) -> None:
        for k in keys:
            self._d.pop(k, None)
