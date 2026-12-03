"""
apps/api/dependencies/database.py

FastAPI dependency for database connection injection.

Usage in route handlers:
    from apps.api.dependencies.database import get_db

    @router.get("/traces")
    async def list_traces(db: asyncpg.Pool = Depends(get_db)):
        async with db.acquire() as conn:
            rows = await conn.fetch("SELECT ...")

The pool is stored on app.state.db, set during lifespan startup in main.py.
This dependency just provides a clean injection point and keeps route handlers
decoupled from the app state mechanism.
"""

from __future__ import annotations

import asyncpg
from fastapi import Request


async def get_db(request: Request) -> asyncpg.Pool:
    """
    Inject the asyncpg connection pool.
    Raises RuntimeError if the pool was not initialised (startup failure).
    """
    pool = getattr(request.app.state, "db", None)
    if pool is None:
        raise RuntimeError(
            "Database pool not initialised. "
            "Ensure lifespan startup completed without errors."
        )
    return pool
