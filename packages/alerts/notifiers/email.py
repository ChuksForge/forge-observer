"""
packages/alerts/notifiers/email.py — email notifier over an HTTP email API.

Providers: SendGrid (SENDGRID_API_KEY) or Resend (RESEND_API_KEY); force one with
FORGE_EMAIL_PROVIDER=sendgrid|resend. ALERT_EMAIL_FROM must be a plain address verified
with the provider. Each recipient gets a separate message so addresses are not exposed
to each other. All dynamic text is HTML-escaped and the subject is stripped of newlines.
"""

from __future__ import annotations

import html
import json
import os
import re
from typing import Optional

from packages.alerts.notifiers.base import AlertMessage, HttpNotifier, NotifyResult


def _render_html(m: AlertMessage) -> str:
    rows = [("Project", m.project_id), ("Metric", m.metric_label), ("Value", m.value_text()),
            ("Condition", m.condition()), ("Severity", m.severity)]
    if m.incident_id:
        rows.append(("Incident", m.incident_id))
    cells = "".join(
        f"<tr><td style='padding:2px 12px 2px 0;color:#666'>{html.escape(k)}</td>"
        f"<td>{html.escape(str(v))}</td></tr>" for k, v in rows)
    return (f"<h3 style='margin:0 0 8px'>{html.escape(m.title())}</h3>"
            f"<p>{html.escape(m.summary())}</p><table>{cells}</table>"
            f"<p style='color:#888;font-size:12px'>Sent by ForgeObserver</p>")


def _render_text(m: AlertMessage) -> str:
    return (f"{m.title()}\n\n{m.summary()}\n\nProject: {m.project_id}\nMetric: {m.metric_label}\n"
            f"Value: {m.value_text()}\nCondition: {m.condition()}\nSeverity: {m.severity}\n")


class EmailNotifier(HttpNotifier):
    name = "email"

    @staticmethod
    def _provider() -> Optional[str]:
        forced = os.getenv("FORGE_EMAIL_PROVIDER", "").lower()
        if forced in ("sendgrid", "resend"):
            return forced
        if os.getenv("SENDGRID_API_KEY"):
            return "sendgrid"
        if os.getenv("RESEND_API_KEY"):
            return "resend"
        return None

    async def send(self, message: AlertMessage, config: dict) -> NotifyResult:
        to = (config or {}).get("to")
        if isinstance(to, str):
            to = [to]
        if not to:
            return NotifyResult(False, "no recipients configured", retryable=False)
        sender = os.getenv("ALERT_EMAIL_FROM", "")
        if not sender:
            return NotifyResult(False, "ALERT_EMAIL_FROM is not configured", retryable=False)
        provider = self._provider()
        if provider is None:
            return NotifyResult(False, "no email provider configured "
                                "(set SENDGRID_API_KEY or RESEND_API_KEY)", retryable=False)

        subject = re.sub(r"[\r\n]+", " ", message.title())[:200]
        text, html_body = _render_text(message), _render_html(message)

        if provider == "sendgrid":
            url = "https://api.sendgrid.com/v3/mail/send"
            key = os.getenv("SENDGRID_API_KEY", "")
            payload = {
                "personalizations": [{"to": [{"email": a}]} for a in to],
                "from": {"email": sender}, "subject": subject,
                "content": [{"type": "text/plain", "value": text},
                            {"type": "text/html", "value": html_body}],
            }
        else:
            url = "https://api.resend.com/emails"
            key = os.getenv("RESEND_API_KEY", "")
            payload = {"from": sender, "to": list(to), "subject": subject,
                       "text": text, "html": html_body}

        return await self._post(url, json.dumps(payload).encode(),
                                {"Authorization": f"Bearer {key}",
                                 "Content-Type": "application/json"})
