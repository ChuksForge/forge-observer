"""
packages/tenancy/scope.py

ScopedPool: an asyncpg pool wrapper that scopes every connection to one organization so that
Postgres row-level security applies.

The scope is the session setting `app.org_id`. It is set when a connection is acquired and
cleared before the connection returns to the pool, so a pooled connection can never carry one
tenant's scope into another request. If clearing fails the connection is terminated rather than
reused. The org id is always passed as a bind parameter, never formatted into SQL.

This needs session-level connections: do NOT put the API behind a transaction-mode pooler
(pgbouncer in transaction mode, Supabase's port-6543 pooler). Use a direct or session-mode connection.
"""

from __future__ import annotations

class _ScopedAcquire:
    def __init__(self, pool, org_id: str):
        self._pool, self._org_id, self._conn = pool, org_id, None

    async def __aenter__(self):
        conn = await self._pool.acquire()
        try:
            await conn.execute("SELECT set_config('app.org_id', $1, false)", self._org_id)
        except BaseException:
            await self._pool.release(conn)
            raise
        self._conn = conn
        return conn

    async def __aexit__(self, exc_type, exc, tb):
        conn = self._conn
        try:
            await conn.execute("SELECT set_config('app.org_id', '', false)")
        except Exception:
            conn.terminate()               # never return a connection that may still carry a scope
        finally:
            await self._pool.release(conn)
        return False


class ScopedPool:
    """Drop-in for asyncpg.Pool where services use `acquire()` (or the fetch/execute shortcuts)."""

    def __init__(self, pool, org_id: str):
        self._pool, self.org_id = pool, org_id

    def acquire(self) -> _ScopedAcquire:
        return _ScopedAcquire(self._pool, self.org_id)

    async def fetch(self, query, *args):
        async with self.acquire() as c:
            return await c.fetch(query, *args)

    async def fetchrow(self, query, *args):
        async with self.acquire() as c:
            return await c.fetchrow(query, *args)

    async def fetchval(self, query, *args):
        async with self.acquire() as c:
            return await c.fetchval(query, *args)

    async def execute(self, query, *args):
        async with self.acquire() as c:
            return await c.execute(query, *args)
