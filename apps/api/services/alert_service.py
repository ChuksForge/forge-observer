"""
apps/api/services/alert_service.py

Database operations for alert rules and incidents. Channel configuration holds secrets
(webhook URLs, signing secrets), so public views only ever expose a masked form.
"""

from __future__ import annotations

import json
import uuid
from typing import Optional
from urllib.parse import urlsplit

import asyncpg

_RULE_COLS = ("id::text AS id, project_id, name, metric, operator, threshold, window_secs, "
              "mode, severity, min_samples, cooldown_secs, notify_on_resolve, channel, "
              "channel_config, active, created_at, updated_at")


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False


def _cfg(raw) -> dict:
    if raw is None:
        return {}
    return json.loads(raw) if isinstance(raw, str) else dict(raw)


def mask_channel_config(channel: str, cfg: dict) -> dict:
    """What the API may show about a channel: destination without secrets."""
    if channel == "slack":
        return {"url": "https://hooks.slack.com/…"} if cfg.get("url") else {"url": "(from SLACK_WEBHOOK_URL)"}
    if channel == "email":
        return {"to": cfg.get("to", [])}
    if channel == "webhook":
        host = urlsplit(cfg.get("url", "")).hostname or ""
        return {"url": f"{urlsplit(cfg.get('url', '')).scheme}://{host}/…", "signed": bool(cfg.get("secret"))}
    return {}


def public_rule(row: dict) -> dict:
    out = {k: v for k, v in row.items() if k != "channel_config"}
    out["channel_target"] = mask_channel_config(row["channel"], _cfg(row["channel_config"]))
    return out


async def list_rules(pool: asyncpg.Pool, project_id: str) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(f"SELECT {_RULE_COLS} FROM alert_rules WHERE project_id = $1 "
                                f"ORDER BY created_at DESC", project_id)
    return [dict(r) for r in rows]


async def get_rule(pool: asyncpg.Pool, rule_id: str) -> Optional[dict]:
    if not _is_uuid(rule_id):
        return None
    async with pool.acquire() as conn:
        row = await conn.fetchrow(f"SELECT {_RULE_COLS} FROM alert_rules WHERE id = $1::uuid", rule_id)
    return dict(row) if row else None


async def create_rule(pool: asyncpg.Pool, c: dict) -> dict:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"INSERT INTO alert_rules (id, project_id, name, metric, operator, threshold, "
            f"window_secs, mode, severity, min_samples, cooldown_secs, notify_on_resolve, "
            f"channel, channel_config) "
            f"VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14::jsonb) "
            f"RETURNING {_RULE_COLS}",
            str(uuid.uuid4()), c["project_id"], c["name"], c["metric"], c["operator"],
            c["threshold"], c["window_secs"], c["mode"], c["severity"], c["min_samples"],
            c["cooldown_secs"], c["notify_on_resolve"], c["channel"],
            json.dumps(c["channel_config"]))
    return dict(row)


async def update_rule(pool: asyncpg.Pool, rule_id: str, c: dict) -> Optional[dict]:
    if not _is_uuid(rule_id):
        return None
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"UPDATE alert_rules SET name = $2, metric = $3, operator = $4, threshold = $5, "
            f"window_secs = $6, mode = $7, severity = $8, min_samples = $9, cooldown_secs = $10, "
            f"notify_on_resolve = $11, channel = $12, channel_config = $13::jsonb, "
            f"updated_at = NOW() WHERE id = $1::uuid RETURNING {_RULE_COLS}",
            rule_id, c["name"], c["metric"], c["operator"], c["threshold"], c["window_secs"],
            c["mode"], c["severity"], c["min_samples"], c["cooldown_secs"],
            c["notify_on_resolve"], c["channel"], json.dumps(c["channel_config"]))
    return dict(row) if row else None


async def toggle_rule(pool: asyncpg.Pool, rule_id: str) -> Optional[dict]:
    """Flip active. Pausing a rule closes its open incident so it does not linger forever."""
    if not _is_uuid(rule_id):
        return None
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                f"UPDATE alert_rules SET active = NOT active, updated_at = NOW() "
                f"WHERE id = $1::uuid RETURNING {_RULE_COLS}", rule_id)
            if row and not row["active"]:
                await conn.execute(
                    "UPDATE alert_incidents SET resolved_at = NOW(), resolved_by = 'rule_paused', "
                    "resolve_notified = TRUE WHERE rule_id = $1::uuid AND resolved_at IS NULL",
                    rule_id)
    return dict(row) if row else None


async def delete_rule(pool: asyncpg.Pool, rule_id: str) -> bool:
    """Deleting a rule also deletes its incident history (FK cascade)."""
    if not _is_uuid(rule_id):
        return False
    async with pool.acquire() as conn:
        result = await conn.execute("DELETE FROM alert_rules WHERE id = $1::uuid", rule_id)
    return result == "DELETE 1"


_INCIDENT_COLS = (
    "i.id::text AS id, i.rule_id::text AS rule_id, COALESCE(i.rule_name, r.name) AS rule_name, "
    "i.project_id, COALESCE(i.metric, r.metric) AS metric, "
    "COALESCE(i.operator, r.operator) AS operator, i.mode, i.severity, i.metric_value, "
    "i.peak_value, i.last_value, i.threshold, i.fired_at, i.resolved_at, i.resolved_by, "
    "i.last_evaluated_at, i.notification_sent, i.notification_attempts, i.notification_error, "
    "i.resolve_notified")


async def list_incidents(pool: asyncpg.Pool, project_id: str, status: str = "all",
                         limit: int = 50) -> list[dict]:
    where = "i.project_id = $1"
    if status == "open":
        where += " AND i.resolved_at IS NULL"
    elif status == "resolved":
        where += " AND i.resolved_at IS NOT NULL"
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT {_INCIDENT_COLS} FROM alert_incidents i LEFT JOIN alert_rules r "
            f"ON r.id = i.rule_id WHERE {where} ORDER BY i.fired_at DESC LIMIT $2",
            project_id, limit)
    return [dict(r) for r in rows]


async def resolve_incident(pool: asyncpg.Pool, incident_id: str) -> tuple[str, Optional[dict]]:
    """Manually resolve. Returns ('ok'|'not_found'|'already_resolved', incident)."""
    if not _is_uuid(incident_id):
        return "not_found", None
    async with pool.acquire() as conn:
        updated = await conn.fetchval(
            "UPDATE alert_incidents SET resolved_at = NOW(), resolved_by = 'manual', "
            "resolve_notified = TRUE WHERE id = $1::uuid AND resolved_at IS NULL RETURNING id::text",
            incident_id)
        row = await conn.fetchrow(
            f"SELECT {_INCIDENT_COLS} FROM alert_incidents i LEFT JOIN alert_rules r "
            f"ON r.id = i.rule_id WHERE i.id = $1::uuid", incident_id)
    if row is None:
        return "not_found", None
    return ("ok" if updated else "already_resolved"), dict(row)
