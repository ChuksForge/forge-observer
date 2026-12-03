"""
tests/alerts/test_alert_logic.py

Pure-logic tests for alerting: comparison, validation, readings -> evaluation,
the incident state machine, and message formatting. No database, no network.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.alerts.evaluators.engine import (
    Action, Evaluation, Status, _worse, decide, judge_readings,
)
from packages.alerts.formatting import format_threshold, format_value, format_window
from packages.alerts.metrics import METRICS, MetricReading
from packages.alerts.notifiers.base import AlertMessage
from packages.alerts.rules.models import AlertRule, compare
from packages.alerts.rules.validation import RuleValidationError, validate_rule

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


def rule(**over) -> AlertRule:
    base = dict(id="r1", project_id="p", name="High errors", metric="error_rate", operator="gt",
                threshold=0.5, window_secs=300, channel="slack", channel_config={},
                min_samples=5, cooldown_secs=300)
    base.update(over)
    return AlertRule(**base)


def valid_input(**over) -> dict:
    base = dict(project_id="p", name="High errors", metric="error_rate", operator="gt",
                threshold=0.5, channel="webhook", channel_config={"url": "https://example.com/hook"})
    base.update(over)
    return base


# ── comparison ────────────────────────────────────────────────────────────────

class TestCompare:
    @pytest.mark.parametrize("op,value,thr,expected", [
        ("gt", 2, 1, True), ("gt", 1, 1, False), ("gte", 1, 1, True), ("gte", 0.9, 1, False),
        ("lt", 0, 1, True), ("lt", 1, 1, False), ("lte", 1, 1, True), ("lte", 1.1, 1, False),
        ("eq", 0.1 + 0.2, 0.3, True), ("eq", 1, 2, False),
    ])
    def test_operators(self, op, value, thr, expected):
        assert compare(value, op, thr) is expected

    def test_unknown_operator(self):
        with pytest.raises(ValueError):
            compare(1, "approx", 1)


# ── validation ────────────────────────────────────────────────────────────────

class TestValidation:
    def test_valid_rule_gets_defaults(self):
        c = validate_rule(valid_input())
        assert c["mode"] == "absolute" and c["severity"] == "warning"
        assert c["window_secs"] == 300 and c["min_samples"] == 5 and c["cooldown_secs"] == 300
        assert c["notify_on_resolve"] is True

    def test_all_errors_reported_together(self):
        with pytest.raises(RuleValidationError) as e:
            validate_rule({"project_id": "", "name": "", "metric": "nope", "operator": "x",
                           "threshold": "high", "channel": "pager"})
        assert len(e.value.errors) >= 6

    @pytest.mark.parametrize("field,value", [
        ("window_secs", 59), ("window_secs", 86_401), ("min_samples", -1),
        ("cooldown_secs", 90_000), ("severity", "fatal"), ("mode", "delta"),
        ("threshold", float("inf")), ("threshold", 1_000_000), ("threshold", True),
        ("window_secs", True), ("notify_on_resolve", "yes"),
    ])
    def test_bad_values_rejected(self, field, value):
        with pytest.raises(RuleValidationError):
            validate_rule(valid_input(**{field: value}))

    def test_relative_mode_needs_supporting_metric(self):
        with pytest.raises(RuleValidationError, match="relative_change"):
            validate_rule(valid_input(metric="eval_regression_count", mode="relative_change"))
        validate_rule(valid_input(metric="eval_accuracy", mode="relative_change", operator="lt",
                                  threshold=-20))

    def test_slack_channel(self):
        validate_rule(valid_input(channel="slack",
                                  channel_config={"url": "https://hooks.slack.com/services/T/B/X"}))
        with pytest.raises(RuleValidationError):
            validate_rule(valid_input(channel="slack", channel_config={"url": "https://evil.example/x"}))

    def test_slack_without_url_needs_env(self, monkeypatch):
        monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
        with pytest.raises(RuleValidationError):
            validate_rule(valid_input(channel="slack", channel_config={}))
        monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/T/B/X")
        assert validate_rule(valid_input(channel="slack", channel_config={}))["channel_config"] == {}

    def test_email_channel(self):
        c = validate_rule(valid_input(channel="email",
                                      channel_config={"to": ["a@x.com", "a@x.com", "b@x.com"]}))
        assert c["channel_config"]["to"] == ["a@x.com", "b@x.com"]          # deduplicated
        assert validate_rule(valid_input(channel="email",
                                         channel_config={"to": "solo@x.com"}))["channel_config"]["to"] == ["solo@x.com"]
        for bad in ({}, {"to": []}, {"to": ["not-an-email"]}, {"to": ["a@x.com\nbcc:evil@x.com"]},
                    {"to": [f"u{i}@x.com" for i in range(11)]}):
            with pytest.raises(RuleValidationError):
                validate_rule(valid_input(channel="email", channel_config=bad))

    @pytest.mark.parametrize("url", [
        "http://127.0.0.1/hook", "http://localhost/hook", "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.5/x", "http://[::1]/x", "ftp://example.com/x", "https://user:pw@example.com/x",
        "", "javascript:alert(1)",
    ])
    def test_webhook_rejects_unsafe_urls(self, url, monkeypatch):
        monkeypatch.delenv("FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS", raising=False)
        with pytest.raises(RuleValidationError):
            validate_rule(valid_input(channel="webhook", channel_config={"url": url}))

    def test_webhook_config_is_cleaned_and_secret_kept(self):
        c = validate_rule(valid_input(channel_config={"url": "https://example.com/h", "secret": "s",
                                                      "junk": "dropped"}))
        assert c["channel_config"] == {"url": "https://example.com/h", "secret": "s"}


# ── readings -> evaluation ────────────────────────────────────────────────────

def reading(value, samples=10):
    return MetricReading(value=value, samples=samples)


class TestJudgeReadings:
    metric = METRICS["error_rate"]

    def test_breach_and_ok(self):
        assert judge_readings(rule(), self.metric, reading(0.6), None).status == Status.BREACH
        assert judge_readings(rule(), self.metric, reading(0.4), None).status == Status.OK

    def test_too_few_samples_is_insufficient_not_ok(self):
        ev = judge_readings(rule(min_samples=5), self.metric, reading(1.0, samples=2), None)
        assert ev.status == Status.INSUFFICIENT_DATA and "2 samples" in ev.reason

    def test_no_data_is_insufficient(self):
        assert judge_readings(rule(), self.metric, reading(None, 0), None).status == Status.INSUFFICIENT_DATA
        assert judge_readings(rule(), self.metric, None, None).status == Status.INSUFFICIENT_DATA

    def test_request_count_ignores_min_samples(self):
        r = rule(metric="request_count", operator="lt", threshold=10, min_samples=5)
        ev = judge_readings(r, METRICS["request_count"], reading(0.0, samples=0), None)
        assert ev.status == Status.BREACH            # zero traffic is exactly what this rule detects

    def test_relative_percentage_change(self):
        r = rule(metric="avg_latency_ms", mode="relative_change", operator="gt", threshold=50)
        m = METRICS["avg_latency_ms"]
        ev = judge_readings(r, m, reading(200.0), reading(100.0))
        assert ev.status == Status.BREACH and ev.value == pytest.approx(100.0)
        ev = judge_readings(r, m, reading(120.0), reading(100.0))
        assert ev.status == Status.OK and ev.value == pytest.approx(20.0)

    def test_relative_drop_uses_negative_threshold(self):
        r = rule(metric="eval_accuracy", mode="relative_change", operator="lt", threshold=-20)
        m = METRICS["eval_accuracy"]
        assert judge_readings(r, m, reading(0.70), reading(0.95)).status == Status.BREACH    # -26%
        assert judge_readings(r, m, reading(0.85), reading(0.95)).status == Status.OK        # -10.5%

    def test_relative_without_baseline(self):
        r = rule(metric="avg_latency_ms", mode="relative_change", operator="gt", threshold=50)
        m = METRICS["avg_latency_ms"]
        assert judge_readings(r, m, reading(200.0), None).status == Status.INSUFFICIENT_DATA
        assert judge_readings(r, m, reading(200.0), reading(0.0)).status == Status.INSUFFICIENT_DATA
        zero = judge_readings(r, m, reading(0.0), reading(0.0))
        assert zero.status == Status.OK and zero.value == 0.0

    def test_relative_requires_samples_in_both_periods(self):
        r = rule(metric="avg_latency_ms", mode="relative_change", operator="gt", threshold=50)
        ev = judge_readings(r, METRICS["avg_latency_ms"], reading(200.0, 10), reading(100.0, 2))
        assert ev.status == Status.INSUFFICIENT_DATA and "previous" in ev.reason


# ── incident state machine ────────────────────────────────────────────────────

def ev(status):
    return Evaluation(status, value=1.0)


class TestDecide:
    def test_fires_on_new_breach(self):
        assert decide(rule(), ev(Status.BREACH), False, None, NOW) == Action.FIRE

    def test_breach_with_open_incident_does_not_refire(self):
        assert decide(rule(), ev(Status.BREACH), True, None, NOW) == Action.KEEP_OPEN

    def test_resolves_when_back_to_ok(self):
        assert decide(rule(), ev(Status.OK), True, None, NOW) == Action.RESOLVE

    def test_ok_without_incident_is_noop(self):
        assert decide(rule(), ev(Status.OK), False, None, NOW) == Action.NONE

    @pytest.mark.parametrize("status", [Status.INSUFFICIENT_DATA, Status.ERROR])
    @pytest.mark.parametrize("has_open", [True, False])
    def test_missing_data_never_acts(self, status, has_open):
        assert decide(rule(), ev(status), has_open, None, NOW) == Action.NONE

    def test_cooldown_suppresses_then_allows(self):
        r = rule(cooldown_secs=600)
        just_resolved = NOW - timedelta(seconds=599)
        assert decide(r, ev(Status.BREACH), False, just_resolved, NOW) == Action.SUPPRESSED
        assert decide(r, ev(Status.BREACH), False, NOW - timedelta(seconds=600), NOW) == Action.FIRE

    def test_zero_cooldown_never_suppresses(self):
        assert decide(rule(cooldown_secs=0), ev(Status.BREACH), False, NOW, NOW) == Action.FIRE

    def test_peak_tracks_the_worse_value(self):
        assert _worse("gt", 0.6, 0.8) == 0.8 and _worse("gt", 0.9, 0.8) == 0.9
        assert _worse("lt", 0.5, 0.3) == 0.3 and _worse("lt", 0.2, 0.3) == 0.2
        assert _worse("gt", None, 0.4) == 0.4


# ── formatting and messages ───────────────────────────────────────────────────

class TestFormatting:
    def test_values_by_unit(self):
        assert format_value("hallucination_rate", 0.34) == "34.0%"
        assert format_value("avg_latency_ms", 1250) == "1,250 ms"
        assert format_value("total_cost_usd", 0.0123) == "$0.0123"
        assert format_value("total_cost_usd", 12.3456) == "$12.35"
        assert format_value("avg_hallucination_score", 0.5) == "0.500"
        assert format_value("request_count", 1500) == "1,500"
        assert format_value("error_rate", 0.1, "relative_change") == "+0.1%"
        assert format_value("error_rate", None) == "n/a"

    def test_thresholds_and_windows(self):
        assert format_threshold("hallucination_rate", "gt", 0.2) == "> 20.0%"
        assert format_threshold("eval_accuracy", "lt", -20, "relative_change") == "< -20.0%"
        assert [format_window(s) for s in (60, 90, 300, 5400, 7200, 9000)] == \
               ["60 s", "90 s", "5 min", "90 min", "2 h", "2.5 h"]


def msg(**over) -> AlertMessage:
    base = dict(kind="fired", rule_name="High hallucination", project_id="prod-chatbot",
                metric="hallucination_rate", operator="gt", threshold=0.2, mode="absolute",
                severity="critical", window_secs=300, value=0.34, samples=40, incident_id="i1",
                fired_at=NOW)
    base.update(over)
    return AlertMessage(**base)


class TestMessages:
    def test_fired(self):
        m = msg()
        assert m.title() == "[CRITICAL] High hallucination"
        assert m.summary() == ("Hallucination rate is 34.0% over the last 5 min "
                               "(alert condition: > 20.0%) in project prod-chatbot.")

    def test_relative(self):
        m = msg(metric="avg_latency_ms", mode="relative_change", operator="gt", threshold=50,
                value=64.3)
        assert "changed +64.3% compared with the previous 5 min" in m.summary()
        assert "> +50.0%" in m.summary()

    def test_eval_metric_scope(self):
        m = msg(metric="eval_accuracy", operator="lt", threshold=0.8, value=0.7)
        assert "in the latest eval run" in m.summary() and "last 5 min" not in m.summary()

    def test_resolved_and_test(self):
        assert msg(kind="resolved", value=0.12).title() == "[RESOLVED] High hallucination"
        assert "back within limits at 12.0%" in msg(kind="resolved", value=0.12).summary()
        assert msg(kind="test").title().startswith("[TEST]")
        assert "No incident was created" in msg(kind="test").summary()

    def test_payload_is_json_safe_and_complete(self):
        import json
        p = msg(resolved_at=NOW).to_payload()
        json.dumps(p)
        assert p["event"] == "alert.fired" and p["incident_id"] == "i1"
        assert p["fired_at"] == NOW.isoformat() and p["metric"] == "hallucination_rate"

    def test_metric_registry_is_consistent(self):
        for m in METRICS.values():
            assert m.unit in {"ratio", "ms", "usd", "count", "score"}
            assert m.source in {"spans", "eval"}
            assert (m.value_sql and m.samples_sql) if m.source == "spans" else (m.eval_key or m.name == "eval_regression_count")
