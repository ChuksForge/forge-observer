"""packages/alerts/notifiers/slack.py — Slack incoming-webhook notifier."""

from __future__ import annotations

import json
import os

from packages.alerts.notifiers.base import AlertMessage, HttpNotifier, NotifyResult

SLACK_PREFIX = "https://hooks.slack.com/"
_COLORS = {"critical": "#d32f2f", "warning": "#f9a825", "info": "#1976d2"}


def _esc(text: str) -> str:
    """Slack treats &, < and > specially in message text."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class SlackNotifier(HttpNotifier):
    name = "slack"

    async def send(self, message: AlertMessage, config: dict) -> NotifyResult:
        url = (config or {}).get("url") or os.getenv("SLACK_WEBHOOK_URL", "")
        if not url:
            return NotifyResult(False, "no slack webhook url configured", retryable=False)
        if not url.startswith(SLACK_PREFIX):
            return NotifyResult(False, f"slack url must start with {SLACK_PREFIX}", retryable=False)

        color = {"resolved": "#2e7d32", "test": "#6a1b9a"}.get(
            message.kind, _COLORS.get(message.severity, "#f9a825"))
        payload = {
            "text": f"*{_esc(message.title())}*\n{_esc(message.summary())}",
            "attachments": [{
                "color": color,
                "fields": [
                    {"title": "Project", "value": _esc(message.project_id), "short": True},
                    {"title": "Metric", "value": _esc(message.metric_label), "short": True},
                    {"title": "Value", "value": _esc(message.value_text()), "short": True},
                    {"title": "Condition", "value": _esc(message.condition()), "short": True},
                ],
                "footer": "ForgeObserver",
            }],
        }
        return await self._post(url, json.dumps(payload).encode(),
                                {"Content-Type": "application/json"})
