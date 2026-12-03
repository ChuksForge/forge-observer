"""
apps/api/services/prompt_service.py

Database operations for the prompt registry (prompt_versions) and the trace-side
statistics used to compare versions (spans.prompt_version).

Registration is content-addressed and idempotent: the same content under the same name
always resolves to the same row, whoever registers it and however often. Version numbers
are assigned under a per-(project, name) advisory lock, so concurrent registrations cannot
produce duplicate or skipped numbers.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Optional

import asyncpg

from packages.versioning.registry import (
    MAX_CONTENT_CHARS,
    content_hash,
    extract_variables,
    normalize_content,
    validate_name,
    validate_version_label,
    version_id,
)


class PromptConflict(Exception):
    """The requested version label already exists with different content."""


class PromptRefError(Exception):
    """A referenced version (parent, base, candidate) does not exist."""


_VERSION_COLS = ("pv.id::text AS id, pv.project_id, pv.name, pv.version, pv.version_seq, "
                 "pv.content_hash, pv.parent_id::text AS parent_id, pv.description, "
                 "pv.variables, pv.metadata, pv.created_at")


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False


def _json(raw, default):
    if raw is None:
        return default
    return json.loads(raw) if isinstance(raw, str) else raw


def _clean(row) -> dict:
    out = dict(row)
    for k, v in list(out.items()):
        if isinstance(v, Decimal):
            out[k] = float(v)
    if "variables" in out:
        out["variables"] = _json(out["variables"], [])
    if "metadata" in out:
        out["metadata"] = _json(out["metadata"], {})
    return out


# ── Registration ──────────────────────────────────────────────────────────────

async def register_version(pool: asyncpg.Pool, project_id: str, name: str, content: str,
                           version: Optional[str] = None, parent_version: Optional[str] = None,
                           description: Optional[str] = None,
                           metadata: Optional[dict] = None) -> tuple[dict, bool]:
    """
    Register a prompt version. Returns (row, created).

    Same content under the same name returns the existing row (created=False) even if a
    different label was requested, because the content already has an identity.
    """
    validate_name(name)
    if version is not None:
        validate_version_label(version)
    if not content or not content.strip():
        raise ValueError("content must not be empty")
    if len(content) > MAX_CONTENT_CHARS:
        raise ValueError(f"content exceeds {MAX_CONTENT_CHARS} characters")

    normalized = normalize_content(content)
    chash = content_hash(normalized)
    new_id = version_id(project_id, name, chash)

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                               f"prompt:{project_id}\x00{name}")

            existing = await conn.fetchrow(
                f"SELECT {_VERSION_COLS} FROM prompt_versions pv "
                f"WHERE pv.project_id = $1 AND pv.name = $2 AND pv.content_hash = $3",
                project_id, name, chash)
            if existing:
                return _clean(existing), False

            if version is not None:
                taken = await conn.fetchval(
                    "SELECT 1 FROM prompt_versions WHERE project_id = $1 AND name = $2 "
                    "AND version = $3", project_id, name, version)
                if taken:
                    raise PromptConflict(
                        f"version {version!r} of {name!r} already exists with different content")

            if parent_version is not None:
                parent_id = await _resolve_in_conn(conn, project_id, name, parent_version)
                if parent_id is None:
                    raise PromptRefError(f"parent version {parent_version!r} not found")
            else:
                parent_id = await conn.fetchval(
                    "SELECT id::text FROM prompt_versions WHERE project_id = $1 AND name = $2 "
                    "ORDER BY version_seq DESC LIMIT 1", project_id, name)

            seq = await conn.fetchval(
                "SELECT COALESCE(MAX(version_seq), 0) + 1 FROM prompt_versions "
                "WHERE project_id = $1 AND name = $2", project_id, name)
            label = version or f"v{seq}"
            # An auto label like "v2" may already be taken by a hand-labelled version. Skip
            # ahead on the LABEL only; version_seq stays gapless.
            n = seq
            while version is None and await conn.fetchval(
                    "SELECT 1 FROM prompt_versions WHERE project_id = $1 AND name = $2 "
                    "AND version = $3", project_id, name, label):
                n += 1
                label = f"v{n}"

            await conn.execute(
                "INSERT INTO prompt_versions (id, project_id, name, version, version_seq, "
                "content, content_hash, parent_id, variables, description, metadata) "
                "VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, $8::uuid, $9::jsonb, $10, $11::jsonb)",
                new_id, project_id, name, label, seq, normalized, chash, parent_id,
                json.dumps(extract_variables(normalized)), description,
                json.dumps(metadata or {}))
            row = await conn.fetchrow(
                f"SELECT {_VERSION_COLS} FROM prompt_versions pv WHERE pv.id = $1::uuid", new_id)
    return _clean(row), True


async def _resolve_in_conn(conn, project_id: str, name: str, ref: str) -> Optional[str]:
    """Resolve a version label, UUID or 'latest' to a version id (text)."""
    if ref == "latest":
        return await conn.fetchval(
            "SELECT id::text FROM prompt_versions WHERE project_id = $1 AND name = $2 "
            "ORDER BY version_seq DESC LIMIT 1", project_id, name)
    if _is_uuid(ref):
        return await conn.fetchval(
            "SELECT id::text FROM prompt_versions WHERE project_id = $1 AND name = $2 "
            "AND id = $3::uuid", project_id, name, ref)
    return await conn.fetchval(
        "SELECT id::text FROM prompt_versions WHERE project_id = $1 AND name = $2 "
        "AND version = $3", project_id, name, ref)


async def resolve_ref(pool: asyncpg.Pool, project_id: str, name: str, ref: str) -> Optional[str]:
    async with pool.acquire() as conn:
        return await _resolve_in_conn(conn, project_id, name, ref)


# ── Reads ─────────────────────────────────────────────────────────────────────

async def list_prompts(pool: asyncpg.Pool, project_id: str) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            WITH latest AS (
                SELECT DISTINCT ON (name) name, id::text AS latest_id, version AS latest_version
                  FROM prompt_versions WHERE project_id = $1
                 ORDER BY name, version_seq DESC),
            agg AS (
                SELECT name, COUNT(*) AS version_count, MAX(created_at) AS updated_at
                  FROM prompt_versions WHERE project_id = $1 GROUP BY name),
            usage AS (
                SELECT pv.name, COUNT(s.span_id) AS trace_count, MAX(s.started_at) AS last_used
                  FROM prompt_versions pv
                  JOIN spans s ON s.project_id = pv.project_id
                              AND s.prompt_version = pv.id::text AND s.kind = 'llm'
                 WHERE pv.project_id = $1 GROUP BY pv.name)
            SELECT agg.name, agg.version_count, agg.updated_at, latest.latest_id,
                   latest.latest_version, COALESCE(usage.trace_count, 0) AS trace_count,
                   usage.last_used
              FROM agg JOIN latest USING (name) LEFT JOIN usage USING (name)
             ORDER BY agg.updated_at DESC
            """, project_id)
    return [_clean(r) for r in rows]


async def list_versions(pool: asyncpg.Pool, project_id: str, name: str) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT {_VERSION_COLS}, par.version AS parent_version,
                   COALESCE(u.trace_count, 0) AS trace_count, u.last_used
              FROM prompt_versions pv
              LEFT JOIN prompt_versions par ON par.id = pv.parent_id
              LEFT JOIN (SELECT prompt_version, COUNT(*) AS trace_count,
                                MAX(started_at) AS last_used
                           FROM spans
                          WHERE project_id = $1 AND kind = 'llm'
                            AND prompt_version IN (SELECT id::text FROM prompt_versions
                                                    WHERE project_id = $1 AND name = $2)
                          GROUP BY prompt_version) u ON u.prompt_version = pv.id::text
             WHERE pv.project_id = $1 AND pv.name = $2
             ORDER BY pv.version_seq DESC
            """, project_id, name)
    return [_clean(r) for r in rows]


async def get_version(pool: asyncpg.Pool, version_id_: str, include_content: bool = True) -> Optional[dict]:
    if not _is_uuid(version_id_):
        return None
    cols = _VERSION_COLS + (", pv.content" if include_content else "")
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT {cols}, par.version AS parent_version FROM prompt_versions pv "
            f"LEFT JOIN prompt_versions par ON par.id = pv.parent_id "
            f"WHERE pv.id = $1::uuid", version_id_)
    return _clean(row) if row else None


async def get_content(pool: asyncpg.Pool, version_id_: str) -> Optional[str]:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT content FROM prompt_versions WHERE id = $1::uuid",
                                   version_id_)


async def version_stats(pool: asyncpg.Pool, project_id: str, version_ids: list[str],
                        since: Optional[datetime] = None) -> dict[str, dict]:
    """Per-version aggregates over LLM spans. Hallucination counts use scored spans only."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT prompt_version,
                   COUNT(*)                                          AS n,
                   COUNT(*) FILTER (WHERE status <> 'ok')            AS errors,
                   COUNT(hallucination_score)                        AS scored,
                   COUNT(*) FILTER (WHERE hallucination_score >= 0.5) AS hallucinated,
                   AVG(latency_ms)::float8                           AS avg_latency_ms,
                   STDDEV_SAMP(latency_ms)::float8                   AS sd_latency_ms,
                   (percentile_cont(0.5)  WITHIN GROUP (ORDER BY latency_ms))::float8 AS p50_latency_ms,
                   (percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms))::float8 AS p95_latency_ms,
                   AVG(cost_usd)::float8                             AS avg_cost_usd,
                   STDDEV_SAMP(cost_usd)::float8                     AS sd_cost_usd,
                   SUM(cost_usd)::float8                             AS total_cost_usd,
                   AVG(total_tokens)::float8                         AS avg_tokens,
                   MIN(started_at)                                   AS first_seen,
                   MAX(started_at)                                   AS last_seen
              FROM spans
             WHERE project_id = $1 AND kind = 'llm'
               AND prompt_version = ANY($2::text[])
               AND ($3::timestamptz IS NULL OR started_at >= $3)
             GROUP BY prompt_version
            """, project_id, version_ids, since)
    return {r["prompt_version"]: _clean(r) for r in rows}


async def version_traces(pool: asyncpg.Pool, project_id: str, version_id_: str,
                         limit: int = 50, offset: int = 0) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT span_id, trace_id, model, status, latency_ms, cost_usd, total_tokens,
                   hallucination_score, started_at, error,
                   LEFT(prompt, 300) AS prompt_preview, LEFT(response, 300) AS response_preview
              FROM spans
             WHERE project_id = $1 AND kind = 'llm' AND prompt_version = $2
             ORDER BY started_at DESC
             LIMIT $3 OFFSET $4
            """, project_id, version_id_, limit, offset)
    return [_clean(r) for r in rows]
