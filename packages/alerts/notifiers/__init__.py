"""packages/alerts/notifiers — notification channels and the default channel registry."""

from packages.alerts.notifiers.base import AlertMessage, HttpNotifier, NotifyResult
from packages.alerts.notifiers.email import EmailNotifier
from packages.alerts.notifiers.slack import SlackNotifier
from packages.alerts.notifiers.webhook import WebhookNotifier


def default_notifiers() -> dict:
    return {"slack": SlackNotifier(), "email": EmailNotifier(), "webhook": WebhookNotifier()}


__all__ = ["AlertMessage", "HttpNotifier", "NotifyResult", "SlackNotifier",
           "EmailNotifier", "WebhookNotifier", "default_notifiers"]
