"""
packages/alerts/evaluators/engine.py

The alert evaluation engine. Run it on a schedule (beat: every 60s) or on demand.

Per run, for every active rule:
  1. compute the metric over the rule's window (judge_readings is pure and unit-tested)
  2. decide an action from the evaluation plus incident state (decide is pure)
  3. apply it: open an incident, update it, or resolve it, and queue notifications

Rules the engine enforces:
  * Missing or insufficient data never fires and never resolves anything: state is held.
  * One open incident per rule (partial unique index); repeat breaches do not re-notify.
  * After an incident resolves, a new breach inside cooldown_secs is suppressed (flapping).
  * The incident row is written BEFORE any notification is attempted. Undelivered
    notifications are retried on later runs, up to MAX_NOTIFY_ATTEMPTS; permanent failures
    stop immediately. A resolve notice is only sent if the fired notice was delivered.
  * A Postgres advisory lock stops overlapping runs from double-evaluating.
  * One failing rule or channel never stops the others.

dry_run evaluates and reports without locking, writing or notifying.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Callable, Optional

import asyncpg

from packages.alerts.metrics import (
    METRICS, MetricDef, MetricReading, fetch_eval_readings, fetch_span_metric,
)
from packages.alerts.notifiers import default_notifiers
from packages.alerts.notifiers.base import AlertMessage, NotifyResult
from packages.alerts.rules.models import AlertRule, compare

logger = logging.getLogger("forge.alerts.engine")

ADVISORY_LOCK_KEY = 7_450_001
MAX_NOTIFY_ATTEMPTS = int(os.getenv("FORGE_ALERTS_MAX_NOTIFY_ATTEMPTS", "5"))
SEND_CONCURRENCY = 5
SEND_TIMEOUT_SECS = 30
RETRY_BATCH = 50
VALUE_CLAMP = 999_999.0


class Status(str, Enum):
    BREACH = "breach"
    OK = "ok"
    INSUFFICIENT_DATA = "insufficient_data"
    ERROR = "error"


class Action(str, Enum):
    FIRE = "fire"
    KEEP_OPEN = "keep_open"
    RESOLVE = "resolve"
    NONE = "none"
    SUPPRESSED = "suppressed"


@dataclass
class Evaluation:
    status: Status
    value: Optional[float] = None          # the number compared with the threshold
    current: Optional[float] = None
    previous: Optional[float] = None
    samples: Optional[int] = None
    reason: str = ""


# ── pure logic ────────────────────────────────────────────────────────────────

def _usable(metric: MetricDef, rule: AlertRule, reading: Optional[MetricReading],
            what: str = "current period") -> tuple[bool, str]:
    if reading is None or reading.value is None:
        return False, f"no data for the {what}"
    if metric.needs_samples and reading.samples < rule.min_samples:
        return False, (f"only {reading.samples} samples in the {what} "
                       f"(need {rule.min_samples})")
    return True, ""


def judge_readings(rule: AlertRule, metric: MetricDef, current: Optional[MetricReading],
                   previous: Optional[MetricReading]) -> Evaluation:
    ok, why = _usable(metric, rule, current)
    if not ok:
        return Evaluation(Status.INSUFFICIENT_DATA, reason=why,
                          samples=current.samples if current else None)

    if rule.mode == "relative_change":
        ok_prev, why_prev = _usable(metric, rule, previous, "previous period")
        if not ok_prev:
            return Evaluation(Status.INSUFFICIENT_DATA, current=current.value,
                              samples=current.samples, reason=why_prev)
        if previous.value == 0:
            if current.value != 0:
                return Evaluation(Status.INSUFFICIENT_DATA, current=current.value,
                                  previous=0.0, samples=current.samples,
                                  reason="no baseline: the previous period's value was 0")
            value = 0.0
        else:
            value = (current.value - previous.value) / abs(previous.value) * 100.0
    else:
        value = current.value

    status = Status.BREACH if compare(value, rule.operator, rule.threshold) else Status.OK
    return Evaluation(status, value=value, current=current.value,
                      previous=previous.value if previous else None,
                      samples=current.samples)


def decide(rule: AlertRule, ev: Evaluation, has_open_incident: bool,
           last_resolved_at: Optional[datetime], now: datetime) -> Action:
    if ev.status in (Status.INSUFFICIENT_DATA, Status.ERROR):
        return Action.NONE                      # hold state; never act on missing data
    if ev.status == Status.BREACH:
        if has_open_incident:
            return Action.KEEP_OPEN
        if last_resolved_at is not None and \
                (now - last_resolved_at).total_seconds() < rule.cooldown_secs:
            return Action.SUPPRESSED
        return Action.FIRE
    return Action.RESOLVE if has_open_incident else Action.NONE


def _clamp(v: Optional[float]) -> Optional[float]:
    if v is None:
        return None
    return max(-VALUE_CLAMP, min(VALUE_CLAMP, float(v)))


def _worse(operator: str, a: Optional[float], b: float) -> float:
    if a is None:
        return b
    if operator in ("gt", "gte"):
        return max(a, b)
    if operator in ("lt", "lte"):
        return min(a, b)
    return a


def build_message(rule: AlertRule, kind: str, value: Optional[float] = None,
                  samples: Optional[int] = None, incident_id: Optional[str] = None,
                  fired_at: Optional[datetime] = None,
                  resolved_at: Optional[datetime] = None) -> AlertMessage:
    return AlertMessage(kind=kind, rule_name=rule.name, project_id=rule.project_id,
                        metric=rule.metric, operator=rule.operator, threshold=rule.threshold,
                        mode=rule.mode, severity=rule.severity, window_secs=rule.window_secs,
                        value=value, samples=samples, incident_id=incident_id,
                        fired_at=fired_at, resolved_at=resolved_at)


async def send_test(rule: AlertRule, notifiers: Optional[dict] = None) -> NotifyResult:
    """Send a test notification through the rule's channel. Creates no incident."""
    notifiers = notifiers if notifiers is not None else default_notifiers()
    notifier = notifiers.get(rule.channel)
    if notifier is None:
        return NotifyResult(False, f"unsupported channel {rule.channel!r}", retryable=False)
    try:
        return await asyncio.wait_for(
            notifier.send(build_message(rule, "test"), rule.channel_config), SEND_TIMEOUT_SECS)
    except Exception as exc:
        return NotifyResult(False, f"{type(exc).__name__}: {exc}"[:300])


async def evaluate_rule(pool: asyncpg.Pool, rule: AlertRule, now: datetime) -> Evaluation:
    metric = METRICS.get(rule.metric)
    if metric is None:
        return Evaluation(Status.ERROR, reason=f"unknown metric {rule.metric!r}")
    if rule.mode == "relative_change" and not metric.supports_relative:
        return Evaluation(Status.ERROR, reason=f"{metric.name} does not support relative_change")

    window = timedelta(seconds=rule.window_secs)
    async with pool.acquire() as conn:
        if metric.source == "eval":
            current, previous = await fetch_eval_readings(conn, rule.project_id, metric)
        else:
            current = await fetch_span_metric(conn, rule.project_id, metric, now - window, now)
            previous = None
            if rule.mode == "relative_change":
                previous = await fetch_span_metric(conn, rule.project_id, metric,
                                                   now - 2 * window, now - window)
    return judge_readings(rule, metric, current, previous)


# ── run report ────────────────────────────────────────────────────────────────

@dataclass
class SendJob:
    incident_id: str
    kind: str                     # fired | resolved
    rule: AlertRule
    message: AlertMessage


@dataclass
class RunReport:
    dry_run: bool = False
    skipped_locked: bool = False
    evaluated: int = 0
    fired: int = 0
    resolved: int = 0
    kept_open: int = 0
    suppressed: int = 0
    insufficient_data: int = 0
    errors: int = 0
    notifications_sent: int = 0
    notifications_failed: int = 0
    retried: int = 0
    details: list = field(default_factory=list)

    def add(self, rule: AlertRule, ev: Evaluation, action: Action) -> None:
        self.evaluated += 1
        if ev.status == Status.INSUFFICIENT_DATA:
            self.insufficient_data += 1
        elif ev.status == Status.ERROR:
            self.errors += 1
        if action == Action.SUPPRESSED:
            self.suppressed += 1
        self.details.append({
            "rule_id": rule.id, "name": rule.name, "metric": rule.metric,
            "status": ev.status.value, "action": action.value, "value": ev.value,
            "samples": ev.samples, "reason": ev.reason or None,
        })

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in (
            "dry_run", "skipped_locked", "evaluated", "fired", "resolved", "kept_open",
            "suppressed", "insufficient_data", "errors", "notifications_sent",
            "notifications_failed", "retried", "details")}


# ── engine ────────────────────────────────────────────────────────────────────

_RULE_COLS = ("id::text AS id, project_id, name, metric, operator, threshold, window_secs, "
              "mode, severity, min_samples, cooldown_secs, notify_on_resolve, channel, "
              "channel_config, active")
_JOINED_RULE_COLS = ("r.id::text AS id, r.project_id, r.name, r.metric, r.operator, "
                     "r.threshold, r.window_secs, r.mode, r.severity, r.min_samples, "
                     "r.cooldown_secs, r.notify_on_resolve, r.channel, r.channel_config, "
                     "r.active")


class AlertEngine:
    def __init__(self, pool: asyncpg.Pool, notifiers: Optional[dict] = None,
                 now_fn: Optional[Callable[[], datetime]] = None):
        self.pool = pool
        self.notifiers = notifiers if notifiers is not None else default_notifiers()
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    async def run(self, project_id: Optional[str] = None, dry_run: bool = False) -> RunReport:
        report = RunReport(dry_run=dry_run)
        if dry_run:
            await self._run_locked(report, project_id)
            return report

        async with self.pool.acquire() as lock_conn:
            got = await lock_conn.fetchval("SELECT pg_try_advisory_lock($1)", ADVISORY_LOCK_KEY)
            if not got:
                report.skipped_locked = True
                logger.info("Alert evaluation skipped: another run holds the lock")
                return report
            try:
                await self._run_locked(report, project_id)
            finally:
                await lock_conn.fetchval("SELECT pg_advisory_unlock($1)", ADVISORY_LOCK_KEY)
        return report

    async def _run_locked(self, report: RunReport, project_id: Optional[str]) -> None:
        now = self.now_fn()
        rules = await self._load_rules(project_id, report)
        open_by_rule, last_resolved = await self._load_state(rules)
        jobs: list[SendJob] = []

        for rule in rules:
            try:
                ev = await evaluate_rule(self.pool, rule, now)
            except Exception as exc:
                logger.error("Evaluating rule %s failed: %s", rule.id, exc, exc_info=True)
                ev = Evaluation(Status.ERROR, reason=f"{type(exc).__name__}: {exc}"[:300])

            open_inc = open_by_rule.get(rule.id)
            action = decide(rule, ev, open_inc is not None, last_resolved.get(rule.id), now)
            report.add(rule, ev, action)
            if report.dry_run or action in (Action.NONE, Action.SUPPRESSED):
                continue

            try:
                if action == Action.FIRE:
                    job = await self._fire(rule, ev, now)
                    if job:
                        report.fired += 1
                        jobs.append(job)
                    else:
                        report.kept_open += 1       # lost a race: someone else already fired
                elif action == Action.KEEP_OPEN:
                    await self._touch(rule, ev, open_inc, now)
                    report.kept_open += 1
                elif action == Action.RESOLVE:
                    report.resolved += 1
                    job = await self._resolve(rule, ev, open_inc, now)
                    if job:
                        jobs.append(job)
            except Exception as exc:
                report.errors += 1
                logger.error("Applying %s for rule %s failed: %s", action.value, rule.id, exc,
                             exc_info=True)

        if report.dry_run:
            return
        await self._send_all(jobs, report)
        await self._retry_unsent(report, exclude={j.incident_id for j in jobs}, project_id=project_id)

    # ── loading ─────────────────────────────────────────────────────────────

    async def _load_rules(self, project_id: Optional[str], report: RunReport) -> list[AlertRule]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {_RULE_COLS} FROM alert_rules WHERE active "
                f"AND ($1::text IS NULL OR project_id = $1) ORDER BY created_at", project_id)
        rules = []
        for row in rows:
            try:
                rules.append(AlertRule.from_row(row))
            except Exception as exc:
                report.errors += 1
                logger.error("Skipping unreadable rule %s: %s", row["id"], exc)
        return rules

    async def _load_state(self, rules: list[AlertRule]):
        if not rules:
            return {}, {}
        ids = [r.id for r in rules]
        async with self.pool.acquire() as conn:
            open_rows = await conn.fetch(
                "SELECT id::text AS id, rule_id::text AS rule_id, peak_value "
                "FROM alert_incidents WHERE resolved_at IS NULL AND rule_id = ANY($1::uuid[])", ids)
            resolved_rows = await conn.fetch(
                "SELECT rule_id::text AS rule_id, MAX(resolved_at) AS last_resolved "
                "FROM alert_incidents WHERE resolved_at IS NOT NULL "
                "AND rule_id = ANY($1::uuid[]) GROUP BY rule_id", ids)
        open_by_rule = {r["rule_id"]: {"id": r["id"],
                                       "peak": float(r["peak_value"]) if r["peak_value"] is not None else None}
                        for r in open_rows}
        last_resolved = {r["rule_id"]: r["last_resolved"] for r in resolved_rows}
        return open_by_rule, last_resolved

    # ── state transitions ───────────────────────────────────────────────────

    async def _fire(self, rule: AlertRule, ev: Evaluation, now: datetime) -> Optional[SendJob]:
        value = _clamp(ev.value)
        async with self.pool.acquire() as conn:
            incident_id = await conn.fetchval(
                "INSERT INTO alert_incidents (rule_id, project_id, rule_name, metric, operator, "
                "mode, severity, metric_value, threshold, peak_value, last_value, fired_at, "
                "last_evaluated_at) "
                "VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, $8, $9, $8, $8, $10, $10) "
                "ON CONFLICT (rule_id) WHERE resolved_at IS NULL DO NOTHING RETURNING id::text",
                rule.id, rule.project_id, rule.name, rule.metric, rule.operator, rule.mode,
                rule.severity, value, _clamp(rule.threshold), now)
        if not incident_id:
            return None
        msg = build_message(rule, "fired", value=ev.value, samples=ev.samples,
                            incident_id=incident_id, fired_at=now)
        return SendJob(incident_id, "fired", rule, msg)

    async def _touch(self, rule: AlertRule, ev: Evaluation, open_inc: dict, now: datetime) -> None:
        value = _clamp(ev.value)
        peak = _worse(rule.operator, open_inc.get("peak"), value)
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE alert_incidents SET last_value = $2, peak_value = $3, "
                "last_evaluated_at = $4 WHERE id = $1::uuid AND resolved_at IS NULL",
                open_inc["id"], value, peak, now)

    async def _resolve(self, rule: AlertRule, ev: Evaluation, open_inc: dict,
                       now: datetime) -> Optional[SendJob]:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE alert_incidents SET resolved_at = $2, resolved_by = 'auto', "
                "last_value = $3, last_evaluated_at = $2 "
                "WHERE id = $1::uuid AND resolved_at IS NULL "
                "RETURNING id::text, fired_at, notification_sent",
                open_inc["id"], now, _clamp(ev.value))
        if not row or not rule.notify_on_resolve or not row["notification_sent"]:
            return None             # never send "resolved" for an alert nobody was told about
        msg = build_message(rule, "resolved", value=ev.value, samples=ev.samples,
                            incident_id=row["id"], fired_at=row["fired_at"], resolved_at=now)
        return SendJob(row["id"], "resolved", rule, msg)

    # ── delivery ────────────────────────────────────────────────────────────

    async def _send_all(self, jobs: list[SendJob], report: RunReport) -> None:
        if not jobs:
            return
        sem = asyncio.Semaphore(SEND_CONCURRENCY)

        async def one(job: SendJob) -> None:
            async with sem:
                try:
                    ok = await self._deliver(job)
                except Exception as exc:
                    logger.error("Delivery bookkeeping failed for %s: %s", job.incident_id, exc)
                    ok = False
                if ok:
                    report.notifications_sent += 1
                else:
                    report.notifications_failed += 1

        await asyncio.gather(*(one(j) for j in jobs))

    async def _deliver(self, job: SendJob) -> bool:
        notifier = self.notifiers.get(job.rule.channel)
        if notifier is None:
            result = NotifyResult(False, f"unsupported channel {job.rule.channel!r}",
                                  retryable=False)
        else:
            try:
                result = await asyncio.wait_for(
                    notifier.send(job.message, job.rule.channel_config), SEND_TIMEOUT_SECS)
            except asyncio.TimeoutError:
                result = NotifyResult(False, "notification timed out", retryable=True)
            except Exception as exc:
                result = NotifyResult(False, f"{type(exc).__name__}: {exc}"[:300], retryable=True)

        floor = MAX_NOTIFY_ATTEMPTS if (not result.ok and not result.retryable) else 0
        error = None if result.ok else result.detail[:500]
        async with self.pool.acquire() as conn:
            if job.kind == "fired":
                await conn.execute(
                    "UPDATE alert_incidents SET "
                    "notification_attempts = GREATEST(notification_attempts + 1, $4), "
                    "notification_sent = $2, notification_error = $3 WHERE id = $1::uuid",
                    job.incident_id, result.ok, error, floor)
            else:
                await conn.execute(
                    "UPDATE alert_incidents SET "
                    "resolve_notification_attempts = GREATEST(resolve_notification_attempts + 1, $4), "
                    "resolve_notified = $2, "
                    "notification_error = CASE WHEN $2 THEN notification_error ELSE $3 END "
                    "WHERE id = $1::uuid",
                    job.incident_id, result.ok, error, floor)
        if not result.ok:
            logger.warning("Alert notification failed | incident=%s kind=%s channel=%s: %s",
                           job.incident_id, job.kind, job.rule.channel, result.detail)
        return result.ok

    async def _retry_unsent(self, report: RunReport, exclude: set,
                            project_id: Optional[str] = None) -> None:
        """Re-attempt notifications that never succeeded (open incidents only for 'fired').

        Honours the same project filter as the run, so a run scoped to one project never
        delivers another project's pending notifications."""
        async with self.pool.acquire() as conn:
            fired_rows = await conn.fetch(
                f"SELECT i.id::text AS incident_id, i.fired_at, i.last_value, i.metric_value, "
                f"{_JOINED_RULE_COLS} FROM alert_incidents i JOIN alert_rules r ON r.id = i.rule_id "
                f"WHERE i.resolved_at IS NULL AND i.notification_sent = FALSE "
                f"AND i.notification_attempts < $1 AND r.active "
                f"AND ($2::text IS NULL OR i.project_id = $2) "
                f"ORDER BY i.fired_at LIMIT {RETRY_BATCH}", MAX_NOTIFY_ATTEMPTS, project_id)
            resolved_rows = await conn.fetch(
                f"SELECT i.id::text AS incident_id, i.fired_at, i.resolved_at, i.last_value, "
                f"i.metric_value, {_JOINED_RULE_COLS} FROM alert_incidents i "
                f"JOIN alert_rules r ON r.id = i.rule_id "
                f"WHERE i.resolved_at IS NOT NULL AND i.notification_sent = TRUE "
                f"AND i.resolve_notified = FALSE AND i.resolve_notification_attempts < $1 "
                f"AND r.notify_on_resolve AND r.active "
                f"AND ($2::text IS NULL OR i.project_id = $2) "
                f"ORDER BY i.resolved_at LIMIT {RETRY_BATCH}", MAX_NOTIFY_ATTEMPTS, project_id)

        jobs: list[SendJob] = []
        for kind, rows in (("fired", fired_rows), ("resolved", resolved_rows)):
            for row in rows:
                if row["incident_id"] in exclude:
                    continue
                try:
                    rule = AlertRule.from_row(row)
                except Exception as exc:
                    logger.error("Cannot retry incident %s: %s", row["incident_id"], exc)
                    continue
                raw = row["last_value"] if row["last_value"] is not None else row["metric_value"]
                msg = build_message(
                    rule, kind, value=float(raw) if raw is not None else None,
                    incident_id=row["incident_id"], fired_at=row["fired_at"],
                    resolved_at=row["resolved_at"] if kind == "resolved" else None)
                jobs.append(SendJob(row["incident_id"], kind, rule, msg))

        report.retried += len(jobs)
        await self._send_all(jobs, report)
