"""
tests/integration/test_alerts_postgres.py

The alert engine against a REAL Postgres: incident lifecycle, dedupe, cooldown, sample
guards, relative change, eval metrics, delivery retries, locking and the migration.
Notification channels are replaced by a recorder, except the final end-to-end test which
delivers real signed webhooks to a local HTTP server.

Skipped unless FORGE_TEST_DATABASE_URL is set and migrations 001-005 are applied.
Every test uses a unique project and scopes engine runs to it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

DSN = os.getenv("FORGE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="FORGE_TEST_DATABASE_URL not set")

SEED = Path(__file__).resolve().parents[2] / "data" / "seed"
SLACK = {"url": "https://hooks.slack.com/services/T/B/X"}


class Recorder:
    def __init__(self, results=None):
        self.sent, self.results = [], list(results or [])

    async def send(self, message, config):
        from packages.alerts.notifiers.base import NotifyResult
        self.sent.append(message)
        return self.results.pop(0) if self.results else NotifyResult(True, "ok")

    @property
    def kinds(self):
        return [m.kind for m in self.sent]


def fail(retryable=True):
    from packages.alerts.notifiers.base import NotifyResult
    return NotifyResult(False, "HTTP 500: boom" if retryable else "HTTP 404: gone", 500, retryable)


class Env:
    def __init__(self, pool, rec=None, notifiers=None):
        from packages.alerts.evaluators.engine import AlertEngine
        self.pool = pool
        self.project = f"it-{uuid.uuid4().hex[:8]}"
        self.t0 = datetime.now(timezone.utc)
        self.now = self.t0
        self.rec = rec or Recorder()
        self.engine = AlertEngine(
            pool, now_fn=lambda: self.now,
            notifiers=notifiers if notifiers is not None else
            {"slack": self.rec, "email": self.rec, "webhook": self.rec})

    def at(self, seconds):
        self.now = self.t0 + timedelta(seconds=seconds)

    async def spans(self, n, ago=60, status="ok", latency=300, score=None, cost=0.001):
        when = self.now - timedelta(seconds=ago)
        rows = [(str(uuid.uuid4()), str(uuid.uuid4()), self.project, "llm_call", "llm", status,
                 "m", "x", "p", "r", latency, 10, 5, 15, cost, score, when) for _ in range(n)]
        async with self.pool.acquire() as c:
            await c.executemany(
                "INSERT INTO spans (span_id, trace_id, project_id, name, kind, status, model, "
                "provider, prompt, response, latency_ms, input_tokens, output_tokens, "
                "total_tokens, cost_usd, hallucination_score, started_at) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17)", rows)

    async def rule(self, **over):
        from apps.api.services import alert_service
        from packages.alerts.rules.models import AlertRule
        from packages.alerts.rules.validation import validate_rule
        data = {"project_id": self.project, "name": "R", "metric": "error_rate", "operator": "gt",
                "threshold": 0.5, "window_secs": 300, "min_samples": 5, "cooldown_secs": 600,
                "channel": "slack", "channel_config": SLACK}
        data.update(over)
        return AlertRule.from_row(await alert_service.create_rule(self.pool, validate_rule(data)))

    async def run(self, dry_run=False):
        return await self.engine.run(project_id=self.project, dry_run=dry_run)

    async def incidents(self, rule):
        async with self.pool.acquire() as c:
            return await c.fetch("SELECT * FROM alert_incidents WHERE rule_id = $1::uuid "
                                 "ORDER BY fired_at", rule.id)

    async def breaching(self):
        await self.spans(8, status="error")
        await self.spans(2)


@pytest.fixture
async def env():
    import asyncpg
    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=6)
    yield Env(pool)
    await pool.close()


# ── lifecycle ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_fire_once_dedupe_then_resolve(env):
    rule = await env.rule()
    await env.breaching()

    r1 = await env.run()
    assert (r1.fired, r1.notifications_sent) == (1, 1) and env.rec.kinds == ["fired"]
    inc = (await env.incidents(rule))[0]
    assert inc["resolved_at"] is None and inc["notification_sent"] is True
    assert float(inc["metric_value"]) == pytest.approx(0.8)
    assert env.rec.sent[0].incident_id == str(inc["id"])

    env.at(30)
    r2 = await env.run()                        # still breaching: no second incident or message
    assert (r2.fired, r2.kept_open) == (0, 1) and env.rec.kinds == ["fired"]
    assert len(await env.incidents(rule)) == 1

    env.at(60)
    await env.spans(40, ago=10)                 # healthy traffic brings the error rate to 0.16
    r3 = await env.run()
    assert r3.resolved == 1 and env.rec.kinds == ["fired", "resolved"]
    inc = (await env.incidents(rule))[0]
    assert inc["resolved_by"] == "auto" and inc["resolve_notified"] is True
    assert float(inc["peak_value"]) == pytest.approx(0.8) and float(inc["last_value"]) < 0.5


@pytest.mark.asyncio
async def test_cooldown_suppresses_flapping_then_allows_refire(env):
    rule = await env.rule(cooldown_secs=600)
    await env.breaching()
    await env.run()                                              # fire
    env.at(30); await env.spans(30, ago=10)
    await env.run()                                              # resolve
    assert env.rec.kinds == ["fired", "resolved"]

    env.at(90); await env.spans(60, status="error", ago=5)
    r = await env.run()                                          # breaching again, inside cooldown
    assert r.suppressed == 1 and len(await env.incidents(rule)) == 1

    env.at(1000); await env.spans(10, status="error", ago=20)
    r = await env.run()                                          # cooldown over, still breaching
    assert r.fired == 1 and len(await env.incidents(rule)) == 2
    assert env.rec.kinds == ["fired", "resolved", "fired"]


@pytest.mark.asyncio
async def test_missing_data_holds_state_instead_of_resolving(env):
    rule = await env.rule()
    await env.breaching()
    await env.run()
    env.at(2000)                                                 # traffic stopped; window empty
    r = await env.run()
    assert r.insufficient_data == 1 and r.resolved == 0
    assert (await env.incidents(rule))[0]["resolved_at"] is None and env.rec.kinds == ["fired"]


@pytest.mark.asyncio
async def test_min_samples_guard_blocks_noisy_alerts(env):
    rule = await env.rule(min_samples=5)
    await env.spans(2, status="error", ago=30)                   # 100% errors, but only 2 calls
    r = await env.run()
    assert r.insufficient_data == 1 and await env.incidents(rule) == [] and env.rec.sent == []


@pytest.mark.asyncio
async def test_dry_run_changes_nothing(env):
    rule = await env.rule()
    await env.breaching()
    r = await env.run(dry_run=True)
    assert r.dry_run and r.details[0]["action"] == "fire" and r.fired == 0
    assert await env.incidents(rule) == [] and env.rec.sent == []


# ── metrics ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("current_latency,status", [(200, "breach"), (120, "ok")])
async def test_relative_change_latency(env, current_latency, status):
    await env.rule(metric="avg_latency_ms", mode="relative_change", operator="gt", threshold=50)
    await env.spans(6, ago=400, latency=100)                     # previous window
    await env.spans(6, ago=100, latency=current_latency)         # current window
    d = (await env.run(dry_run=True)).details[0]
    assert d["status"] == status
    assert d["value"] == pytest.approx((current_latency - 100) / 100 * 100)


@pytest.mark.asyncio
async def test_relative_change_without_baseline_is_insufficient(env):
    await env.rule(metric="avg_latency_ms", mode="relative_change", operator="gt", threshold=50)
    await env.spans(6, ago=100, latency=200)
    assert (await env.run(dry_run=True)).details[0]["status"] == "insufficient_data"


@pytest.mark.asyncio
async def test_hallucination_rate_counts_only_scored_spans(env):
    await env.rule(name="min4", metric="hallucination_rate", min_samples=4)
    await env.rule(name="min5", metric="hallucination_rate", min_samples=5)
    for score in (0.9, 0.8, 0.7, 0.1):
        await env.spans(1, score=score)
    await env.spans(6)                                           # unscored: must not dilute the rate
    by = {d["name"]: d for d in (await env.run(dry_run=True)).details}
    assert by["min4"]["status"] == "breach" and by["min4"]["value"] == pytest.approx(0.75)
    assert by["min4"]["samples"] == 4
    assert by["min5"]["status"] == "insufficient_data"


@pytest.mark.asyncio
async def test_cost_and_percentile_metrics(env):
    await env.rule(name="cost", metric="total_cost_usd", operator="gt", threshold=0.5, min_samples=1)
    await env.rule(name="p95", metric="p95_latency_ms", operator="gt", threshold=900, min_samples=5)
    await env.spans(10, cost=0.1, latency=1000)
    by = {d["name"]: d for d in (await env.run(dry_run=True)).details}
    assert by["cost"]["status"] == "breach" and by["cost"]["value"] == pytest.approx(1.0)
    assert by["p95"]["status"] == "breach" and by["p95"]["value"] == pytest.approx(1000)


@pytest.mark.asyncio
async def test_eval_metrics_use_latest_completed_run(env):
    async with env.pool.acquire() as c:
        suite = str(uuid.uuid4())
        await c.execute("INSERT INTO eval_suites (id, project_id, name) VALUES ($1::uuid,$2,'s')",
                        suite, env.project)
        for hours, metrics, regs in (
                (2, {"accuracy": 0.95, "pass_rate": 1.0}, []),
                (1, {"accuracy": 0.70, "pass_rate": 0.9},
                 [{"metric": "accuracy"}, {"metric": "pass_rate"}])):
            done = env.now - timedelta(hours=hours)
            await c.execute(
                "INSERT INTO eval_runs (id, suite_id, project_id, status, total_cases, passed_cases, "
                "metrics, regressions, started_at, completed_at) "
                "VALUES ($1::uuid,$2::uuid,$3,'completed',10,9,$4::jsonb,$5::jsonb,$6,$6)",
                str(uuid.uuid4()), suite, env.project, json.dumps(metrics), json.dumps(regs), done)

    await env.rule(name="abs_acc", metric="eval_accuracy", operator="lt", threshold=0.8, window_secs=60)
    await env.rule(name="rel_acc", metric="eval_accuracy", mode="relative_change", operator="lt", threshold=-20)
    await env.rule(name="rel_loose", metric="eval_accuracy", mode="relative_change", operator="lt", threshold=-30)
    await env.rule(name="regs", metric="eval_regression_count", operator="gt", threshold=0)
    await env.rule(name="pass_ok", metric="eval_pass_rate", operator="lt", threshold=0.5)
    by = {d["name"]: d for d in (await env.run(dry_run=True)).details}
    assert by["abs_acc"]["status"] == "breach" and by["abs_acc"]["value"] == pytest.approx(0.70)
    assert by["rel_acc"]["status"] == "breach" and by["rel_acc"]["value"] == pytest.approx(-26.3, abs=0.1)
    assert by["rel_loose"]["status"] == "ok"
    assert by["regs"]["status"] == "breach" and by["regs"]["value"] == 2
    assert by["pass_ok"]["status"] == "ok"


@pytest.mark.asyncio
async def test_eval_metric_with_no_runs_is_insufficient(env):
    await env.rule(metric="eval_accuracy", operator="lt", threshold=0.8)
    assert (await env.run(dry_run=True)).details[0]["status"] == "insufficient_data"


# ── notification delivery ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_failed_notification_is_retried_until_delivered(env):
    env.rec.results = [fail(), fail()]
    rule = await env.rule()
    await env.breaching()
    await env.run()
    inc = (await env.incidents(rule))[0]
    assert inc["notification_sent"] is False and inc["notification_attempts"] == 1
    assert "boom" in inc["notification_error"]

    env.at(30); await env.run()
    assert (await env.incidents(rule))[0]["notification_attempts"] == 2
    env.at(60); await env.run()
    inc = (await env.incidents(rule))[0]
    assert inc["notification_sent"] is True and inc["notification_attempts"] == 3
    assert inc["notification_error"] is None
    env.at(90); await env.run()
    assert len(env.rec.sent) == 3 and len(await env.incidents(rule)) == 1


@pytest.mark.asyncio
async def test_permanent_failure_is_not_retried(env):
    import packages.alerts.evaluators.engine as eng
    env.rec.results = [fail(retryable=False)]
    rule = await env.rule()
    await env.breaching()
    await env.run()
    env.at(30); await env.run()
    assert len(env.rec.sent) == 1
    assert (await env.incidents(rule))[0]["notification_attempts"] == eng.MAX_NOTIFY_ATTEMPTS


@pytest.mark.asyncio
async def test_retries_stop_at_the_attempt_cap(env, monkeypatch):
    import packages.alerts.evaluators.engine as eng
    monkeypatch.setattr(eng, "MAX_NOTIFY_ATTEMPTS", 3)
    env.rec.results = [fail() for _ in range(10)]
    rule = await env.rule()
    await env.breaching()
    for i in range(6):
        env.at(i * 10)
        await env.run()
    assert len(env.rec.sent) == 3
    assert (await env.incidents(rule))[0]["notification_attempts"] == 3


@pytest.mark.asyncio
async def test_no_resolved_notice_when_the_alert_never_reached_anyone(env):
    env.rec.results = [fail()]
    rule = await env.rule()
    await env.breaching()
    await env.run()                                              # fired, delivery failed
    env.at(30); await env.spans(40, ago=10)
    r = await env.run()                                          # recovers
    assert r.resolved == 1
    env.at(60); await env.run()
    assert env.rec.kinds == ["fired"]                            # no stale fired retry, no orphan resolve


@pytest.mark.asyncio
async def test_scoped_run_never_delivers_another_projects_pending_notifications(env):
    other = Env(env.pool)
    other.rec.results = [fail()]
    await other.rule()
    await other.breaching()
    await other.run()                                            # project B: fired, delivery failed

    await env.rule()
    await env.breaching()
    await env.run()                                              # a run scoped to project A
    assert env.rec.kinds == ["fired"]
    assert all(m.project_id == env.project for m in env.rec.sent)

    other.at(30)
    await other.run()                                            # B's own run retries its notification
    assert other.rec.kinds == ["fired", "fired"]


@pytest.mark.asyncio
async def test_unsupported_channel_fails_permanently(env):
    import packages.alerts.evaluators.engine as eng
    from packages.alerts.evaluators.engine import AlertEngine
    rule = await env.rule()
    await env.breaching()
    engine = AlertEngine(env.pool, notifiers={}, now_fn=lambda: env.now)
    await engine.run(project_id=env.project)
    inc = (await env.incidents(rule))[0]
    assert "unsupported channel" in inc["notification_error"]
    assert inc["notification_attempts"] == eng.MAX_NOTIFY_ATTEMPTS


# ── robustness ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_one_broken_rule_does_not_block_the_others(env):
    async with env.pool.acquire() as c:
        await c.execute(
            "INSERT INTO alert_rules (id, project_id, name, metric, operator, threshold, window_secs, "
            "channel, channel_config) VALUES ($1::uuid,$2,'bad','bogus_metric','gt',1,300,'slack','{}')",
            str(uuid.uuid4()), env.project)
    good = await env.rule(name="good")
    await env.breaching()
    r = await env.run()
    assert r.errors >= 1 and r.fired == 1 and len(await env.incidents(good)) == 1


@pytest.mark.asyncio
async def test_advisory_lock_prevents_overlapping_runs(env):
    import packages.alerts.evaluators.engine as eng
    await env.rule()
    async with env.pool.acquire() as holder:
        await holder.fetchval("SELECT pg_advisory_lock($1)", eng.ADVISORY_LOCK_KEY)
        try:
            r = await env.run()
            assert r.skipped_locked and r.evaluated == 0
        finally:
            await holder.fetchval("SELECT pg_advisory_unlock($1)", eng.ADVISORY_LOCK_KEY)
    r = await env.run()
    assert not r.skipped_locked and r.evaluated == 1


@pytest.mark.asyncio
async def test_database_allows_only_one_open_incident_per_rule(env):
    import asyncpg
    rule = await env.rule()
    sql = "INSERT INTO alert_incidents (rule_id, project_id) VALUES ($1::uuid, $2)"
    async with env.pool.acquire() as c:
        await c.execute(sql, rule.id, env.project)
        with pytest.raises(asyncpg.UniqueViolationError):
            await c.execute(sql, rule.id, env.project)
        skipped = await c.fetchval(
            "INSERT INTO alert_incidents (rule_id, project_id) VALUES ($1::uuid, $2) "
            "ON CONFLICT (rule_id) WHERE resolved_at IS NULL DO NOTHING RETURNING id", rule.id, env.project)
        assert skipped is None


# ── service layer ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_pausing_a_rule_closes_its_incident(env):
    from apps.api.services import alert_service
    rule = await env.rule()
    await env.breaching()
    await env.run()
    row = await alert_service.toggle_rule(env.pool, rule.id)
    assert row["active"] is False
    inc = (await env.incidents(rule))[0]
    assert inc["resolved_by"] == "rule_paused" and inc["resolve_notified"] is True
    assert (await env.run()).evaluated == 0


@pytest.mark.asyncio
async def test_manual_resolve_sends_no_resolved_notice(env):
    from apps.api.services import alert_service
    rule = await env.rule()
    await env.breaching()
    await env.run()
    inc_id = str((await env.incidents(rule))[0]["id"])
    assert (await alert_service.resolve_incident(env.pool, inc_id))[0] == "ok"
    assert (await alert_service.resolve_incident(env.pool, inc_id))[0] == "already_resolved"
    assert (await alert_service.resolve_incident(env.pool, "nope"))[0] == "not_found"
    env.at(30)
    r = await env.run()
    assert env.rec.kinds == ["fired"] and r.suppressed == 1       # cooldown applies after manual resolve


@pytest.mark.asyncio
async def test_rule_crud_roundtrip_keeps_json_config_intact(env):
    """Regression: channel_config used to be written with str(dict) (invalid JSON)."""
    from apps.api.services import alert_service
    from packages.alerts.rules.validation import validate_rule
    cfg = {"url": "https://example.com/hook?token=abc", "secret": "shh"}
    row = await alert_service.create_rule(env.pool, validate_rule({
        "project_id": env.project, "name": "wh", "metric": "error_rate", "operator": "gt",
        "threshold": 0.3, "channel": "webhook", "channel_config": cfg}))
    stored = json.loads(row["channel_config"]) if isinstance(row["channel_config"], str) else row["channel_config"]
    assert stored == cfg
    pub = alert_service.public_rule(row)
    assert pub["channel_target"] == {"url": "https://example.com/…", "signed": True}
    assert "shh" not in str(pub) and "token=abc" not in str(pub)

    updated = await alert_service.update_rule(env.pool, row["id"], validate_rule({
        "project_id": env.project, "name": "renamed", "metric": "p95_latency_ms", "operator": "gt",
        "threshold": 1200, "channel": "email", "channel_config": {"to": ["ops@example.com"]}}))
    assert updated["name"] == "renamed" and updated["channel"] == "email"
    assert [r["id"] for r in await alert_service.list_rules(env.pool, env.project)] == [row["id"]]

    assert await alert_service.delete_rule(env.pool, row["id"]) is True
    assert await alert_service.delete_rule(env.pool, row["id"]) is False
    assert await alert_service.get_rule(env.pool, row["id"]) is None


@pytest.mark.asyncio
async def test_incident_listing_filters_and_snapshots_rule_fields(env):
    from apps.api.services import alert_service
    rule = await env.rule(name="Original name")
    await env.breaching()
    await env.run()
    open_ = await alert_service.list_incidents(env.pool, env.project, "open")
    assert [i["rule_name"] for i in open_] == ["Original name"]
    assert await alert_service.list_incidents(env.pool, env.project, "resolved") == []
    assert len(await alert_service.list_incidents(env.pool, env.project, "all")) == 1


# ── migration 005 ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_migration_005_is_idempotent(env):
    sql = (SEED / "005_phase5_alerts.sql").read_text()
    async with env.pool.acquire() as c:
        await c.execute(sql)
        await c.execute(sql)
        idx = await c.fetchval("SELECT count(*) FROM pg_indexes WHERE indexname = "
                               "'uq_alert_incidents_one_open_per_rule'")
    assert idx == 1


@pytest.mark.asyncio
async def test_migration_005_repairs_mis_scored_spans(env):
    cases = [("no_detector", 0.0, 0, "No detectors ran."),
             ("judge_error", 0.5, 1, "[llm_judge] Judge error: ConnectError"),
             ("legit", 0.2, 1, "[llm_judge] Looks accurate")]
    ids = {}
    async with env.pool.acquire() as c:
        for key, score, detectors, reasoning in cases:
            sid = ids[key] = str(uuid.uuid4())
            await c.execute(
                "INSERT INTO spans (span_id, trace_id, project_id, name, kind, status, model, provider, "
                "prompt, response, started_at, hallucination_score, scored_at) "
                "VALUES ($1,$2,$3,'n','llm','ok','m','x','p','r',$4,$5,$4)",
                sid, str(uuid.uuid4()), env.project, env.now, score)
            await c.execute("INSERT INTO scoring_jobs (span_id, score, severity, reasoning, detectors_run) "
                            "VALUES ($1,$2,'low',$3,$4)", sid, score, reasoning, detectors)

        await c.execute((SEED / "005_phase5_alerts.sql").read_text())

        async def score(key):
            return await c.fetchval("SELECT hallucination_score FROM spans WHERE span_id=$1", ids[key])

        async def job(key):
            return await c.fetchval("SELECT count(*) FROM scoring_jobs WHERE span_id=$1", ids[key])

        assert await score("no_detector") is None and await job("no_detector") == 0
        assert await score("judge_error") is None and await job("judge_error") == 0
        assert float(await score("legit")) == pytest.approx(0.2) and await job("legit") == 1


# ── capstone: real signed webhooks over a real socket ────────────────────────

class _Hook(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.received.append({"body": body, "headers": {k.lower(): v for k, v in self.headers.items()}})
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.mark.asyncio
async def test_end_to_end_signed_webhook_delivery(env, monkeypatch):
    monkeypatch.setenv("FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS", "true")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Hook)
    srv.received = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        from packages.alerts.evaluators.engine import AlertEngine
        real = AlertEngine(env.pool, now_fn=lambda: env.now)         # default (real) notifiers
        url = f"http://127.0.0.1:{srv.server_address[1]}/alerts"
        rule = await env.rule(name="E2E", channel="webhook",
                              channel_config={"url": url, "secret": "topsecret"})
        await env.breaching()
        await real.run(project_id=env.project)
        env.at(30); await env.spans(40, ago=10)
        await real.run(project_id=env.project)

        events = [json.loads(r["body"]) for r in srv.received]
        assert [e["event"] for e in events] == ["alert.fired", "alert.resolved"]
        assert events[0]["incident_id"] == events[1]["incident_id"] == str((await env.incidents(rule))[0]["id"])
        for r in srv.received:
            ts = r["headers"]["x-forge-timestamp"]
            mac = hmac.new(b"topsecret", ts.encode() + b"." + r["body"], hashlib.sha256).hexdigest()
            assert r["headers"]["x-forge-signature"] == f"sha256={mac}"
        inc = (await env.incidents(rule))[0]
        assert inc["notification_sent"] and inc["resolve_notified"]
    finally:
        srv.shutdown()
        srv.server_close()
