"""
apps/api/services/eval_service.py

Database queries for the evaluation API. Keeps route handlers thin and testable.
Ids that must be UUIDs are validated up front so a malformed id yields "not found"
instead of a database cast error.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Optional

import asyncpg

logger = logging.getLogger("forge.api.services.eval")


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False


def _decode_json_fields(row: dict, fields: tuple[str, ...]) -> dict:
    for f in fields:
        if isinstance(row.get(f), str):
            row[f] = json.loads(row[f])
    return row


async def list_suites(pool: asyncpg.Pool, project_id: str) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id::text, project_id, name, description, dataset_path, config, created_at "
            "FROM eval_suites WHERE project_id = $1 ORDER BY created_at DESC", project_id)
    return [dict(r) for r in rows]


async def create_suite(pool: asyncpg.Pool, project_id: str, name: str,
                       description: Optional[str], dataset_path: Optional[str],
                       config: dict) -> dict:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO eval_suites (id, project_id, name, description, dataset_path, config) "
            "VALUES ($1::uuid, $2, $3, $4, $5, $6::jsonb) "
            "RETURNING id::text, project_id, name, description, dataset_path, created_at",
            str(uuid.uuid4()), project_id, name, description, dataset_path, json.dumps(config))
    return dict(row)


async def get_suite(pool: asyncpg.Pool, suite_id: str) -> Optional[dict]:
    if not _is_uuid(suite_id):
        return None
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id::text, project_id, name, description, dataset_path, config, created_at "
            "FROM eval_suites WHERE id = $1::uuid", suite_id)
    return dict(row) if row else None


_RUN_COLUMNS = (
    "r.id::text, r.suite_id::text, s.name AS suite_name, r.project_id, r.prompt_version, "
    "r.status, r.total_cases, r.passed_cases, r.metrics, r.regressions, "
    "r.started_at, r.completed_at, r.created_at"
)


async def list_runs(pool: asyncpg.Pool, project_id: str, suite_id: Optional[str] = None,
                    limit: int = 20) -> list[dict]:
    params: list = [project_id]
    where = "WHERE r.project_id = $1"
    if suite_id:
        if not _is_uuid(suite_id):
            return []
        params.append(suite_id)
        where += f" AND r.suite_id = ${len(params)}::uuid"
    params.append(limit)

    sql = (f"SELECT {_RUN_COLUMNS} FROM eval_runs r JOIN eval_suites s ON s.id = r.suite_id "
           f"{where} ORDER BY r.created_at DESC LIMIT ${len(params)}")
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *params)
    return [_decode_json_fields(dict(r), ("metrics", "regressions")) for r in rows]


async def get_run(pool: asyncpg.Pool, run_id: str) -> Optional[dict]:
    if not _is_uuid(run_id):
        return None
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT {_RUN_COLUMNS} FROM eval_runs r JOIN eval_suites s ON s.id = r.suite_id "
            "WHERE r.id = $1::uuid", run_id)
    if not row:
        return None
    return _decode_json_fields(dict(row), ("metrics", "regressions"))


async def get_run_cases(pool: asyncpg.Pool, run_id: str, limit: int = 200) -> list[dict]:
    if not _is_uuid(run_id):
        return []
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id::text, run_id::text, case_id, passed, latency_ms, cost_usd, "
            "accuracy, relevance, toxicity, error, created_at "
            "FROM eval_cases WHERE run_id = $1::uuid ORDER BY case_id LIMIT $2", run_id, limit)
    return [dict(r) for r in rows]


async def get_regression_report(pool: asyncpg.Pool, run_id: str) -> dict:
    """Compare a run with the most recent completed run before it (same suite)."""
    run = await get_run(pool, run_id)
    if not run:
        return {"error": f"Run {run_id} not found"}

    async with pool.acquire() as conn:
        prev = await conn.fetchrow(
            "SELECT id::text, metrics, completed_at FROM eval_runs "
            "WHERE suite_id = $1::uuid AND status = 'completed' AND id != $2::uuid "
            "AND completed_at < COALESCE($3, NOW()) ORDER BY completed_at DESC LIMIT 1",
            run["suite_id"], run_id, run.get("completed_at"))

    prev_metrics: dict = {}
    if prev and prev["metrics"]:
        pm = prev["metrics"]
        prev_metrics = json.loads(pm) if isinstance(pm, str) else dict(pm)

    metrics = run.get("metrics") or {}
    regressions = run.get("regressions") or []
    return {
        "run_id": run_id,
        "suite_id": run["suite_id"],
        "suite_name": run.get("suite_name"),
        "status": run["status"],
        "total_cases": run["total_cases"],
        "passed_cases": run["passed_cases"],
        "pass_rate": metrics.get("pass_rate"),
        "regressions": regressions,
        "has_regressions": len(regressions) > 0,
        "current_metrics": metrics,
        "previous_metrics": prev_metrics,
        "compared_to": prev["id"] if prev else None,
    }
