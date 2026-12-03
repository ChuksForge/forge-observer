"""
packages/caching/pg.py

PgVectorBackend: the server-side cache (table llm_cache, migration 007). Async, asyncpg.

Lookup order mirrors the in-memory backend: exact prompt-hash match first, then the nearest
neighbour by cosine distance within the same (project, model, system prompt, namespace) scope,
accepted only if similarity >= threshold and the prompts are `compatible` (same numbers and
negations). Hit counters and estimated savings are updated on every hit.

Scale: queries filter on scope and sort by exact distance, which is fine up to roughly 10^5
entries per scope. Beyond that add an HNSW index (see migration 007); note that approximate
indexes interact with the scope filter, so test recall before relying on it.
"""

from __future__ import annotations

import random
from typing import Optional

import asyncpg

from packages.analytics.pricing_models import compute_cost

from .embedders import Embedder, HashingEmbedder, to_pgvector
from .matching import compatible, normalize_prompt, prompt_hash, scope_hash
from .types import CacheHit

MAX_ENTRIES_PER_PROJECT = 50_000
_COLS = "id::text AS id, prompt, response, input_tokens, output_tokens, " \
        "EXTRACT(EPOCH FROM (now() - created_at))::float8 AS age"


class PgVectorBackend:
    def __init__(self, pool: asyncpg.Pool, embedder: Optional[Embedder] = None,
                 max_entries_per_project: int = MAX_ENTRIES_PER_PROJECT):
        self.pool = pool
        self.embedder = embedder or HashingEmbedder()
        self.max_entries = max_entries_per_project

    async def lookup(self, project_id: str, model: str, prompt: str, system_prompt: str = "",
                     namespace: str = "", threshold: float = 0.92) -> Optional[CacheHit]:
        scope, phash = scope_hash(system_prompt, namespace), prompt_hash(prompt)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {_COLS} FROM llm_cache WHERE project_id=$1 AND model=$2 AND scope_hash=$3 "
                f"AND prompt_hash=$4 AND expires_at > now()", project_id, model, scope, phash)
            similarity, exact = 1.0, True
            if row is None:
                exact = False
                vec = to_pgvector(self.embedder.embed(normalize_prompt(prompt)))
                rows = await conn.fetch(
                    f"SELECT {_COLS}, 1 - (embedding <=> $4::vector) AS sim FROM llm_cache "
                    f"WHERE project_id=$1 AND model=$2 AND scope_hash=$3 AND expires_at > now() "
                    f"ORDER BY embedding <=> $4::vector LIMIT 5", project_id, model, scope, vec)
                row = next((r for r in rows if r["sim"] >= threshold and compatible(prompt, r["prompt"])), None)
                if row is None:
                    return None
                similarity = round(float(row["sim"]), 4)
            saved = compute_cost(model, "", row["input_tokens"], row["output_tokens"])
            await conn.execute(
                "UPDATE llm_cache SET hits = hits + 1, last_hit_at = now(), "
                "saved_usd = saved_usd + $2 WHERE id = $1::uuid", row["id"], saved)
        return CacheHit(row["response"], similarity, exact, row["id"], float(row["age"]),
                        row["input_tokens"], row["output_tokens"], saved)

    async def store(self, project_id: str, model: str, prompt: str, response: str, system_prompt: str = "",
                    namespace: str = "", input_tokens: int = 0, output_tokens: int = 0,
                    ttl_seconds: int = 86400) -> None:
        if not response or not response.strip():
            return
        vec = to_pgvector(self.embedder.embed(normalize_prompt(prompt)))
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO llm_cache (project_id, model, scope_hash, prompt_hash, prompt, response, "
                "embedding, input_tokens, output_tokens, expires_at) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7::vector,$8,$9, now() + make_interval(secs => $10)) "
                "ON CONFLICT (project_id, model, scope_hash, prompt_hash) DO UPDATE SET "
                "response = EXCLUDED.response, embedding = EXCLUDED.embedding, "
                "input_tokens = EXCLUDED.input_tokens, output_tokens = EXCLUDED.output_tokens, "
                "created_at = now(), expires_at = EXCLUDED.expires_at",
                project_id, model, scope_hash(system_prompt, namespace), prompt_hash(prompt),
                normalize_prompt(prompt), response, vec, input_tokens, output_tokens, float(ttl_seconds))
            if random.random() < 0.01:            # cheap, occasional housekeeping
                await self._housekeep(conn, project_id)

    async def _housekeep(self, conn, project_id: str) -> None:
        await conn.execute("DELETE FROM llm_cache WHERE expires_at < now()")
        await conn.execute(
            "DELETE FROM llm_cache WHERE id IN (SELECT id FROM llm_cache WHERE project_id=$1 "
            "ORDER BY COALESCE(last_hit_at, created_at) DESC OFFSET $2)", project_id, self.max_entries)

    async def stats(self, project_id: str, model: Optional[str] = None) -> dict:
        async with self.pool.acquire() as conn:
            r = await conn.fetchrow(
                "SELECT COUNT(*) FILTER (WHERE expires_at > now()) AS entries, "
                "COALESCE(SUM(hits), 0) AS hits, COALESCE(SUM(saved_usd), 0)::float8 AS saved_usd, "
                "COUNT(*) FILTER (WHERE hits > 0 AND expires_at > now()) AS entries_with_hits "
                "FROM llm_cache WHERE project_id=$1 AND ($2::text IS NULL OR model=$2)", project_id, model)
        return {k: (float(v) if k == "saved_usd" else int(v)) for k, v in dict(r).items()}

    async def purge(self, project_id: str, model: Optional[str] = None) -> int:
        async with self.pool.acquire() as conn:
            res = await conn.execute(
                "DELETE FROM llm_cache WHERE project_id=$1 AND ($2::text IS NULL OR model=$2)", project_id, model)
        return int(res.split()[-1])
