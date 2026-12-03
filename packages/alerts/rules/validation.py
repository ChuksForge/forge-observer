"""
packages/alerts/rules/validation.py

Validation and normalisation of alert-rule input. Returns a cleaned dict containing only
known fields; collects every problem so the API can report them together.
"""

from __future__ import annotations

import math
import os
import re

from packages.alerts.metrics import METRICS
from packages.alerts.notifiers.url_guard import (
    UnsafeURLError, check_literal_host, check_url_syntax,
)
from packages.alerts.rules.models import CHANNELS, MODES, OPERATORS, SEVERITIES

MAX_ABS_THRESHOLD = 999_999.0          # alert_rules.threshold is DECIMAL(12,6)
SLACK_PREFIX = "https://hooks.slack.com/"
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class RuleValidationError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _int_in(data, key, lo, hi, errors, default):
    v = data.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int):
        errors.append(f"{key} must be an integer")
        return default
    if not lo <= v <= hi:
        errors.append(f"{key} must be between {lo} and {hi}")
    return v


def _clean_channel_config(channel: str, cfg, errors: list[str]) -> dict:
    if not isinstance(cfg, dict):
        errors.append("channel_config must be an object")
        return {}

    if channel == "slack":
        url = cfg.get("url")
        if url is None or url == "":
            if not os.getenv("SLACK_WEBHOOK_URL"):
                errors.append("slack channel needs channel_config.url (or SLACK_WEBHOOK_URL set)")
            return {}
        if not isinstance(url, str) or not url.startswith(SLACK_PREFIX):
            errors.append(f"slack url must start with {SLACK_PREFIX}")
            return {}
        return {"url": url}

    if channel == "email":
        to = cfg.get("to")
        if isinstance(to, str):
            to = [to]
        if not isinstance(to, list) or not to:
            errors.append("email channel needs channel_config.to (one or more addresses)")
            return {}
        if len(to) > 10:
            errors.append("email channel supports at most 10 recipients")
        bad = [a for a in to if not isinstance(a, str) or len(a) > 254 or not _EMAIL.match(a)]
        if bad:
            errors.append("invalid email address in channel_config.to")
            return {}
        return {"to": list(dict.fromkeys(to))}

    if channel == "webhook":
        url, out = cfg.get("url"), {}
        try:
            parts = check_url_syntax(url)
            check_literal_host(parts.hostname)
            out["url"] = url
        except UnsafeURLError as e:
            errors.append(f"webhook url: {e}")
        secret = cfg.get("secret")
        if secret is not None:
            if not isinstance(secret, str) or len(secret) > 256:
                errors.append("webhook secret must be a string of at most 256 characters")
            elif secret:
                out["secret"] = secret
        return out
    return {}


def validate_rule(data: dict) -> dict:
    """Validate a full rule definition. Raises RuleValidationError listing every problem."""
    errors: list[str] = []

    project_id = data.get("project_id")
    if not isinstance(project_id, str) or not 1 <= len(project_id) <= 128:
        errors.append("project_id is required (1-128 characters)")

    name = data.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 256:
        errors.append("name is required (1-256 characters)")

    metric_name = data.get("metric")
    metric = METRICS.get(metric_name) if isinstance(metric_name, str) else None
    if metric is None:
        errors.append(f"metric must be one of: {', '.join(sorted(METRICS))}")

    operator = data.get("operator")
    if operator not in OPERATORS:
        errors.append(f"operator must be one of: {', '.join(OPERATORS)}")

    mode = data.get("mode", "absolute")
    if mode not in MODES:
        errors.append(f"mode must be one of: {', '.join(MODES)}")
    elif mode == "relative_change" and metric is not None and not metric.supports_relative:
        errors.append(f"metric {metric.name} does not support relative_change mode")

    threshold = data.get("threshold")
    if not _is_number(threshold):
        errors.append("threshold must be a finite number")
    elif abs(threshold) > MAX_ABS_THRESHOLD:
        errors.append(f"threshold must be between -{int(MAX_ABS_THRESHOLD)} and {int(MAX_ABS_THRESHOLD)}")

    severity = data.get("severity", "warning")
    if severity not in SEVERITIES:
        errors.append(f"severity must be one of: {', '.join(SEVERITIES)}")

    window_secs = _int_in(data, "window_secs", 60, 86_400, errors, 300)
    min_samples = _int_in(data, "min_samples", 0, 100_000, errors, 5)
    cooldown_secs = _int_in(data, "cooldown_secs", 0, 86_400, errors, 300)

    notify_on_resolve = data.get("notify_on_resolve", True)
    if not isinstance(notify_on_resolve, bool):
        errors.append("notify_on_resolve must be true or false")

    channel = data.get("channel", "slack")
    channel_config: dict = {}
    if channel not in CHANNELS:
        errors.append(f"channel must be one of: {', '.join(CHANNELS)}")
    else:
        channel_config = _clean_channel_config(channel, data.get("channel_config", {}), errors)

    if errors:
        raise RuleValidationError(errors)

    return {
        "project_id": project_id, "name": name.strip(), "metric": metric_name,
        "operator": operator, "threshold": float(threshold), "window_secs": window_secs,
        "mode": mode, "severity": severity, "min_samples": min_samples,
        "cooldown_secs": cooldown_secs, "notify_on_resolve": notify_on_resolve,
        "channel": channel, "channel_config": channel_config,
    }
