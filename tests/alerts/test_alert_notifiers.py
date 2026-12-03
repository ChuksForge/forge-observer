"""
tests/alerts/test_alert_notifiers.py

Notifier behaviour: payloads, retry policy, error scrubbing, the SSRF guard, and a real
local HTTP server for signatures, retries and redirects over an actual socket.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock, patch

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.alerts.notifiers import EmailNotifier, SlackNotifier, WebhookNotifier
from packages.alerts.notifiers import url_guard
from packages.alerts.notifiers.base import AlertMessage
from packages.alerts.notifiers.url_guard import (
    UnsafeURLError, assert_public_destination, check_url_syntax, is_public_ip,
)
from packages.alerts.notifiers.webhook import sign_payload

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)
SLACK_URL = "https://hooks.slack.com/services/T000/B000/SECRETTOKEN"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS", "SLACK_WEBHOOK_URL", "SENDGRID_API_KEY",
              "RESEND_API_KEY", "ALERT_EMAIL_FROM", "FORGE_EMAIL_PROVIDER"):
        monkeypatch.delenv(k, raising=False)


def message(**over) -> AlertMessage:
    base = dict(kind="fired", rule_name="High errors", project_id="p", metric="error_rate",
                operator="gt", threshold=0.5, mode="absolute", severity="warning",
                window_secs=300, value=0.8, samples=10, incident_id="inc-1", fired_at=NOW)
    base.update(over)
    return AlertMessage(**base)


class Recorder:
    """httpx MockTransport handler that records requests and plays back status codes."""
    def __init__(self, *codes, body="ok"):
        self.requests, self.codes, self.body = [], list(codes), body

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        code = self.codes.pop(0) if self.codes else 200
        return httpx.Response(code, text=self.body)

    @property
    def transport(self):
        return httpx.MockTransport(self)


# ── Slack ─────────────────────────────────────────────────────────────────────

class TestSlack:
    @pytest.mark.asyncio
    async def test_posts_formatted_message(self):
        rec = Recorder()
        r = await SlackNotifier(transport=rec.transport).send(message(), {"url": SLACK_URL})
        assert r.ok and len(rec.requests) == 1
        req = rec.requests[0]
        assert str(req.url) == SLACK_URL
        body = json.loads(req.content)
        assert "[WARNING] High errors" in body["text"] and "Error rate is 80.0%" in body["text"]
        assert body["attachments"][0]["fields"][0] == {"title": "Project", "value": "p", "short": True}

    @pytest.mark.asyncio
    async def test_escapes_slack_control_characters(self):
        rec = Recorder()
        await SlackNotifier(transport=rec.transport).send(
            message(rule_name="<!channel> a & b"), {"url": SLACK_URL})
        text = json.loads(rec.requests[0].content)["text"]
        assert "<!channel>" not in text and "&lt;!channel&gt; a &amp; b" in text

    @pytest.mark.asyncio
    async def test_rejects_non_slack_url_without_any_request(self):
        rec = Recorder()
        r = await SlackNotifier(transport=rec.transport).send(message(), {"url": "https://evil.example/x"})
        assert not r.ok and not r.retryable and rec.requests == []

    @pytest.mark.asyncio
    async def test_env_fallback_and_missing_url(self, monkeypatch):
        rec = Recorder()
        n = SlackNotifier(transport=rec.transport)
        assert not (await n.send(message(), {})).ok and rec.requests == []
        monkeypatch.setenv("SLACK_WEBHOOK_URL", SLACK_URL)
        assert (await n.send(message(), {})).ok and str(rec.requests[0].url) == SLACK_URL

    @pytest.mark.asyncio
    async def test_permanent_failure_is_not_retried(self):
        rec = Recorder(404, body="no_service")
        r = await SlackNotifier(transport=rec.transport, retry_delays=(0, 0)).send(message(), {"url": SLACK_URL})
        assert not r.ok and not r.retryable and len(rec.requests) == 1 and "404" in r.detail

    @pytest.mark.asyncio
    async def test_transient_failure_is_retried_until_success(self):
        rec = Recorder(500, 429, 200)
        r = await SlackNotifier(transport=rec.transport, retry_delays=(0, 0)).send(message(), {"url": SLACK_URL})
        assert r.ok and len(rec.requests) == 3

    @pytest.mark.asyncio
    async def test_gives_up_after_retries_and_stays_retryable(self):
        rec = Recorder(503, 503, 503, 503)
        r = await SlackNotifier(transport=rec.transport, retry_delays=(0, 0)).send(message(), {"url": SLACK_URL})
        assert not r.ok and r.retryable and len(rec.requests) == 3

    @pytest.mark.asyncio
    async def test_network_error_detail_never_leaks_the_url(self):
        def boom(request):
            raise httpx.ConnectError(f"cannot connect to {SLACK_URL}")
        r = await SlackNotifier(transport=httpx.MockTransport(boom), retry_delays=()).send(
            message(), {"url": SLACK_URL})
        assert not r.ok and r.retryable and "SECRETTOKEN" not in r.detail and "<url>" in r.detail

    @pytest.mark.asyncio
    async def test_redirects_are_not_followed(self):
        seen = []

        def handler(request):
            seen.append(str(request.url))
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/"})
        r = await SlackNotifier(transport=httpx.MockTransport(handler), retry_delays=()).send(
            message(), {"url": SLACK_URL})
        assert not r.ok and not r.retryable and seen == [SLACK_URL]


# ── Email ─────────────────────────────────────────────────────────────────────

class TestEmail:
    @pytest.fixture
    def sendgrid(self, monkeypatch):
        monkeypatch.setenv("SENDGRID_API_KEY", "SG.testkey")
        monkeypatch.setenv("ALERT_EMAIL_FROM", "alerts@example.com")

    @pytest.mark.asyncio
    async def test_sendgrid_payload(self, sendgrid):
        rec = Recorder(202)
        r = await EmailNotifier(transport=rec.transport).send(
            message(), {"to": ["a@x.com", "b@x.com"]})
        assert r.ok
        req, body = rec.requests[0], json.loads(rec.requests[0].content)
        assert str(req.url) == "https://api.sendgrid.com/v3/mail/send"
        assert req.headers["authorization"] == "Bearer SG.testkey"
        assert [p["to"][0]["email"] for p in body["personalizations"]] == ["a@x.com", "b@x.com"]
        assert body["from"] == {"email": "alerts@example.com"} and body["subject"] == "[WARNING] High errors"
        assert {c["type"] for c in body["content"]} == {"text/plain", "text/html"}

    @pytest.mark.asyncio
    async def test_subject_newlines_stripped_and_html_escaped(self, sendgrid):
        rec = Recorder(202)
        await EmailNotifier(transport=rec.transport).send(
            message(rule_name="x\r\nBcc: evil@x.com <b>hi</b>"), {"to": ["a@x.com"]})
        body = json.loads(rec.requests[0].content)
        assert "\n" not in body["subject"] and "\r" not in body["subject"]
        html_part = next(c["value"] for c in body["content"] if c["type"] == "text/html")
        assert "<b>hi</b>" not in html_part and "&lt;b&gt;hi&lt;/b&gt;" in html_part

    @pytest.mark.asyncio
    async def test_resend_provider(self, monkeypatch):
        monkeypatch.setenv("RESEND_API_KEY", "re_test")
        monkeypatch.setenv("ALERT_EMAIL_FROM", "alerts@example.com")
        rec = Recorder(200)
        r = await EmailNotifier(transport=rec.transport).send(message(), {"to": ["a@x.com"]})
        body = json.loads(rec.requests[0].content)
        assert r.ok and str(rec.requests[0].url) == "https://api.resend.com/emails"
        assert body["to"] == ["a@x.com"] and body["from"] == "alerts@example.com"

    @pytest.mark.asyncio
    async def test_forced_provider_wins(self, sendgrid, monkeypatch):
        monkeypatch.setenv("RESEND_API_KEY", "re_test")
        monkeypatch.setenv("FORGE_EMAIL_PROVIDER", "resend")
        rec = Recorder(200)
        await EmailNotifier(transport=rec.transport).send(message(), {"to": ["a@x.com"]})
        assert "resend.com" in str(rec.requests[0].url)

    @pytest.mark.asyncio
    async def test_misconfiguration_fails_permanently_without_a_request(self, monkeypatch):
        rec = Recorder()
        n = EmailNotifier(transport=rec.transport)
        assert not (await n.send(message(), {"to": ["a@x.com"]})).retryable            # no sender
        monkeypatch.setenv("ALERT_EMAIL_FROM", "alerts@example.com")
        assert not (await n.send(message(), {"to": ["a@x.com"]})).retryable            # no provider
        monkeypatch.setenv("SENDGRID_API_KEY", "SG.k")
        assert not (await n.send(message(), {"to": []})).retryable                     # no recipients
        assert rec.requests == []


# ── Webhook + SSRF ────────────────────────────────────────────────────────────

class TestWebhook:
    @pytest.mark.asyncio
    async def test_signature_is_verifiable(self, monkeypatch):
        monkeypatch.setenv("FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS", "true")
        rec = Recorder()
        r = await WebhookNotifier(transport=rec.transport).send(
            message(), {"url": "http://hooks.test/alert", "secret": "s3cret"})
        assert r.ok
        req = rec.requests[0]
        ts, sig = req.headers["x-forge-timestamp"], req.headers["x-forge-signature"]
        expected = hmac.new(b"s3cret", ts.encode() + b"." + req.content, hashlib.sha256).hexdigest()
        assert sig == f"sha256={expected}" == "sha256=" + sign_payload("s3cret", ts, req.content)
        assert req.headers["x-forge-event"] == "alert.fired"
        assert json.loads(req.content)["incident_id"] == "inc-1"

    @pytest.mark.asyncio
    async def test_no_secret_means_no_signature_header(self, monkeypatch):
        monkeypatch.setenv("FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS", "true")
        rec = Recorder()
        await WebhookNotifier(transport=rec.transport).send(message(), {"url": "http://hooks.test/a"})
        assert "x-forge-signature" not in rec.requests[0].headers

    @pytest.mark.asyncio
    async def test_body_is_deterministic(self, monkeypatch):
        monkeypatch.setenv("FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS", "true")
        rec = Recorder()
        n = WebhookNotifier(transport=rec.transport)
        await n.send(message(), {"url": "http://hooks.test/a"})
        await n.send(message(), {"url": "http://hooks.test/a"})
        assert rec.requests[0].content == rec.requests[1].content

    @pytest.mark.asyncio
    @pytest.mark.parametrize("url", ["http://127.0.0.1:8080/x", "http://localhost/x",
                                     "http://169.254.169.254/latest/meta-data/",
                                     "http://10.1.2.3/x", "http://[::1]/x", "http://[::ffff:127.0.0.1]/x"])
    async def test_internal_destinations_blocked_before_any_request(self, url):
        rec = Recorder()
        r = await WebhookNotifier(transport=rec.transport).send(message(), {"url": url})
        assert not r.ok and not r.retryable and "rejected" in r.detail and rec.requests == []


class TestUrlGuard:
    @pytest.mark.parametrize("ip,public", [
        ("8.8.8.8", True), ("1.1.1.1", True), ("93.184.216.34", True), ("2606:4700:4700::1111", True),
        ("127.0.0.1", False), ("10.0.0.1", False), ("172.16.5.5", False), ("192.168.1.1", False),
        ("169.254.169.254", False), ("100.64.0.1", False), ("0.0.0.0", False), ("224.0.0.1", False),
        ("::1", False), ("fe80::1", False), ("fc00::1", False), ("::ffff:127.0.0.1", False),
        ("::ffff:10.0.0.1", False),
    ])
    def test_ip_classification(self, ip, public):
        import ipaddress
        assert is_public_ip(ipaddress.ip_address(ip)) is public

    @pytest.mark.parametrize("url", ["", "   ", "ftp://x.com/a", "file:///etc/passwd", "http://",
                                     "https://u:p@x.com/", "http://x.com:99999/", "http://x.com/a b",
                                     "https://x.com/" + "a" * 2100])
    def test_syntax_rejections(self, url):
        with pytest.raises(UnsafeURLError):
            check_url_syntax(url)

    @pytest.mark.asyncio
    async def test_public_host_allowed(self):
        with patch.object(url_guard, "_resolve", AsyncMock(return_value=["93.184.216.34"])):
            await assert_public_destination("https://example.com/hook")

    @pytest.mark.asyncio
    async def test_host_resolving_to_private_address_is_rejected(self):
        with patch.object(url_guard, "_resolve", AsyncMock(return_value=["10.0.0.7"])):
            with pytest.raises(UnsafeURLError, match="private"):
                await assert_public_destination("https://innocent.example.com/hook")

    @pytest.mark.asyncio
    async def test_any_private_address_among_several_rejects(self):
        with patch.object(url_guard, "_resolve", AsyncMock(return_value=["93.184.216.34", "127.0.0.1"])):
            with pytest.raises(UnsafeURLError):
                await assert_public_destination("https://mixed.example.com/")

    @pytest.mark.asyncio
    async def test_unresolvable_host_rejected(self):
        with patch.object(url_guard, "_resolve", AsyncMock(side_effect=OSError("nxdomain"))):
            with pytest.raises(UnsafeURLError, match="resolve"):
                await assert_public_destination("https://nope.invalid/")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("url", ["http://2130706433/", "http://0x7f000001/", "http://127.1/", "http://0177.0.0.1/"])
    async def test_obfuscated_loopback_forms_are_rejected(self, url):
        with pytest.raises(UnsafeURLError):
            await assert_public_destination(url)

    @pytest.mark.asyncio
    async def test_dev_override_allows_private(self, monkeypatch):
        monkeypatch.setenv("FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS", "true")
        await assert_public_destination("http://127.0.0.1:9/x")


# ── real HTTP over a real socket ──────────────────────────────────────────────

class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.received.append({"path": self.path, "body": body,
                                     "headers": {k.lower(): v for k, v in self.headers.items()}})
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/after")
            self.end_headers()
            return
        code = self.server.codes.pop(0) if self.server.codes else 200
        self.send_response(code)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.received, srv.codes = [], []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def url_of(srv, path="/hook"):
    return f"http://127.0.0.1:{srv.server_address[1]}{path}"


class TestRealHttp:
    @pytest.mark.asyncio
    async def test_delivery_and_signature_over_a_real_socket(self, server, monkeypatch):
        monkeypatch.setenv("FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS", "true")
        r = await WebhookNotifier().send(message(), {"url": url_of(server), "secret": "s3cret"})
        assert r.ok and len(server.received) == 1
        got = server.received[0]
        ts = got["headers"]["x-forge-timestamp"]
        expected = hmac.new(b"s3cret", ts.encode() + b"." + got["body"], hashlib.sha256).hexdigest()
        assert got["headers"]["x-forge-signature"] == f"sha256={expected}"
        assert json.loads(got["body"])["event"] == "alert.fired"
        assert got["headers"]["content-type"] == "application/json"

    @pytest.mark.asyncio
    async def test_retries_transient_failures(self, server, monkeypatch):
        monkeypatch.setenv("FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS", "true")
        server.codes = [500, 502, 200]
        r = await WebhookNotifier(retry_delays=(0, 0)).send(message(), {"url": url_of(server)})
        assert r.ok and len(server.received) == 3

    @pytest.mark.asyncio
    async def test_permanent_error_is_a_single_attempt(self, server, monkeypatch):
        monkeypatch.setenv("FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS", "true")
        server.codes = [404]
        r = await WebhookNotifier(retry_delays=(0, 0)).send(message(), {"url": url_of(server)})
        assert not r.ok and not r.retryable and len(server.received) == 1

    @pytest.mark.asyncio
    async def test_redirects_are_never_followed(self, server, monkeypatch):
        monkeypatch.setenv("FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS", "true")
        r = await WebhookNotifier(retry_delays=()).send(message(), {"url": url_of(server, "/redirect")})
        assert not r.ok and [g["path"] for g in server.received] == ["/redirect"]

    @pytest.mark.asyncio
    async def test_loopback_target_is_blocked_by_default(self, server):
        r = await WebhookNotifier().send(message(), {"url": url_of(server)})
        assert not r.ok and "rejected" in r.detail and server.received == []
