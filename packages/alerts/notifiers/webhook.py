"""
packages/alerts/notifiers/webhook.py — generic signed webhook notifier.

Body: compact JSON with sorted keys (see AlertMessage.to_payload).
Headers: X-Forge-Event, X-Forge-Timestamp (unix seconds) and, when a secret is configured,
X-Forge-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<raw body>">.
Receivers should recompute the HMAC over the raw bytes and reject stale timestamps.

The destination is checked with the SSRF guard on every send; redirects are never followed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time

from packages.alerts.notifiers.base import AlertMessage, HttpNotifier, NotifyResult
from packages.alerts.notifiers.url_guard import UnsafeURLError, assert_public_destination


def sign_payload(secret: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    return mac.hexdigest()


class WebhookNotifier(HttpNotifier):
    name = "webhook"

    async def send(self, message: AlertMessage, config: dict) -> NotifyResult:
        config = config or {}
        url = config.get("url")
        try:
            await assert_public_destination(url)
        except UnsafeURLError as exc:
            return NotifyResult(False, f"webhook url rejected: {exc}", retryable=False)

        body = json.dumps(message.to_payload(), separators=(",", ":"), sort_keys=True).encode()
        ts = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "ForgeObserver-Alerts/1.0",
            "X-Forge-Event": f"alert.{message.kind}",
            "X-Forge-Timestamp": ts,
        }
        secret = config.get("secret")
        if secret:
            headers["X-Forge-Signature"] = "sha256=" + sign_payload(secret, ts, body)
        return await self._post(url, body, headers)
