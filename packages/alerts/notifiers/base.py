"""
packages/alerts/notifiers/base.py

Shared types for notification channels.

Retry policy has two layers: an HttpNotifier retries transient failures (network errors,
429, 5xx) a couple of times within one send, and the engine re-attempts still-undelivered
notifications on later cycles (up to a cap). Permanent failures (bad URL, 4xx) are marked
non-retryable so the engine stops trying.

Error details are truncated and have the destination URL scrubbed: URLs for Slack and
generic webhooks are secrets.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import httpx

from packages.alerts.formatting import (
    format_threshold, format_value, format_window,
)
from packages.alerts.metrics import METRICS


@dataclass
class NotifyResult:
    ok: bool
    detail: str = ""
    status_code: Optional[int] = None
    retryable: bool = True


@dataclass
class AlertMessage:
    kind: str                       # fired | resolved | test
    rule_name: str
    project_id: str
    metric: str
    operator: str
    threshold: float
    mode: str
    severity: str
    window_secs: int
    value: Optional[float] = None
    samples: Optional[int] = None
    incident_id: Optional[str] = None
    fired_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None

    @property
    def metric_label(self) -> str:
        return METRICS[self.metric].label if self.metric in METRICS else self.metric

    def title(self) -> str:
        if self.kind == "resolved":
            return f"[RESOLVED] {self.rule_name}"
        if self.kind == "test":
            return f"[TEST] {self.rule_name}"
        return f"[{self.severity.upper()}] {self.rule_name}"

    def condition(self) -> str:
        return format_threshold(self.metric, self.operator, self.threshold, self.mode)

    def value_text(self) -> str:
        return format_value(self.metric, self.value, self.mode)

    def _scope(self) -> str:
        if self.metric in METRICS and METRICS[self.metric].source == "eval":
            return "in the latest eval run"
        return f"over the last {format_window(self.window_secs)}"

    def summary(self) -> str:
        if self.kind == "test":
            return "This is a test notification from ForgeObserver. No incident was created."
        label, project = self.metric_label, self.project_id
        if self.kind == "resolved":
            return (f"{label} is back within limits at {self.value_text()} "
                    f"(alert condition: {self.condition()}) in project {project}.")
        if self.mode == "relative_change":
            what = (f"{label} changed {self.value_text()} compared with the previous "
                    f"{format_window(self.window_secs)}")
        else:
            what = f"{label} is {self.value_text()} {self._scope()}"
        return f"{what} (alert condition: {self.condition()}) in project {project}."

    def to_payload(self) -> dict:
        def iso(d):
            return d.isoformat() if d else None
        return {
            "event": f"alert.{self.kind}",
            "incident_id": self.incident_id,
            "rule_name": self.rule_name,
            "project_id": self.project_id,
            "metric": self.metric,
            "operator": self.operator,
            "threshold": self.threshold,
            "mode": self.mode,
            "severity": self.severity,
            "window_secs": self.window_secs,
            "value": self.value,
            "samples": self.samples,
            "fired_at": iso(self.fired_at),
            "resolved_at": iso(self.resolved_at),
            "text": f"{self.title()}: {self.summary()}",
        }


class HttpNotifier:
    """Base for notifiers that POST to an HTTP endpoint."""

    name = "http"

    def __init__(self, transport: Optional[httpx.AsyncBaseTransport] = None,
                 retry_delays: tuple = (0.5, 1.0), timeout: float = 10.0):
        self.transport = transport
        self.retry_delays = tuple(retry_delays)
        self.timeout = timeout

    async def send(self, message: AlertMessage, config: dict) -> NotifyResult:
        raise NotImplementedError

    def _interpret(self, resp: httpx.Response) -> NotifyResult:
        code = resp.status_code
        if 200 <= code < 300:
            return NotifyResult(True, f"HTTP {code}", code)
        snippet = (resp.text or "")[:200].strip()
        return NotifyResult(False, f"HTTP {code}: {snippet}".strip(), code,
                            retryable=(code == 429 or code >= 500))

    async def _post(self, url: str, body: bytes, headers: dict) -> NotifyResult:
        attempts = len(self.retry_delays) + 1
        last = NotifyResult(False, "no attempt made")
        for i in range(attempts):
            try:
                async with httpx.AsyncClient(transport=self.transport, timeout=self.timeout,
                                             follow_redirects=False) as client:
                    resp = await client.post(url, content=body, headers=headers)
                result = self._interpret(resp)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                detail = f"network error: {type(exc).__name__}: {exc}".replace(url, "<url>")
                result = NotifyResult(False, detail[:300], retryable=True)
            if result.ok or not result.retryable:
                return result
            last = result
            if i < attempts - 1:
                await asyncio.sleep(self.retry_delays[i])
        return last
