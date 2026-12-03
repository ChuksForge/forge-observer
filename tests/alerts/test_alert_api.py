"""tests/alerts/test_alert_api.py — alerting API routes (service layer mocked)."""

from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from apps.api.routes import alerts as routes
from packages.alerts.evaluators.engine import RunReport
from packages.alerts.notifiers.base import NotifyResult

NOW = datetime.now(timezone.utc)
svc = routes.alert_service


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("FORGE_ALERTS_ALLOW_PRIVATE_WEBHOOKS", raising=False)


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1")
    app.state.db = object()
    return TestClient(app)


def rule_row(**over):
    row = {"id": str(uuid.uuid4()), "project_id": "p", "name": "High errors",
           "metric": "error_rate", "operator": "gt", "threshold": 0.5, "window_secs": 300,
           "mode": "absolute", "severity": "warning", "min_samples": 5, "cooldown_secs": 300,
           "notify_on_resolve": True, "channel": "webhook",
           "channel_config": json.dumps({"url": "https://example.com/secret/path",
                                         "secret": "TOPSECRET"}),
           "active": True, "created_at": NOW, "updated_at": NOW}
    row.update(over)
    return row


def incident_row(**over):
    row = {"id": str(uuid.uuid4()), "rule_id": str(uuid.uuid4()), "rule_name": "High errors",
           "project_id": "p", "metric": "error_rate", "operator": "gt", "mode": "absolute",
           "severity": "warning", "metric_value": 0.8, "peak_value": 0.8, "last_value": 0.8,
           "threshold": 0.5, "fired_at": NOW, "resolved_at": None, "resolved_by": None,
           "last_evaluated_at": NOW, "notification_sent": True, "notification_attempts": 1,
           "notification_error": None, "resolve_notified": False}
    row.update(over)
    return row


CREATE_BODY = {"project_id": "p", "name": "High errors", "metric": "error_rate", "operator": "gt",
               "threshold": 0.5, "channel": "webhook",
               "channel_config": {"url": "https://example.com/secret/path", "secret": "TOPSECRET"}}


class TestRules:
    def test_create_stores_secret_but_never_returns_it(self, client):
        with patch.object(svc, "create_rule", AsyncMock(return_value=rule_row())) as create:
            resp = client.post("/api/v1/alerts/rules", json=CREATE_BODY)
        assert resp.status_code == 201
        assert "TOPSECRET" not in resp.text and "secret/path" not in resp.text
        assert resp.json()["channel_target"] == {"url": "https://example.com/…", "signed": True}
        assert create.call_args.args[1]["channel_config"]["secret"] == "TOPSECRET"

    def test_validation_errors_are_listed(self, client):
        resp = client.post("/api/v1/alerts/rules",
                           json={**CREATE_BODY, "metric": "bogus", "operator": "approx"})
        assert resp.status_code == 422 and len(resp.json()["detail"]["errors"]) >= 2

    def test_unknown_fields_rejected(self, client):
        assert client.post("/api/v1/alerts/rules", json={**CREATE_BODY, "pwn": 1}).status_code == 422

    def test_ssrf_target_rejected_at_creation(self, client):
        body = {**CREATE_BODY, "channel_config": {"url": "http://169.254.169.254/latest/meta-data"}}
        resp = client.post("/api/v1/alerts/rules", json=body)
        assert resp.status_code == 422 and "private" in json.dumps(resp.json())

    def test_list_masks_channel_config(self, client):
        with patch.object(svc, "list_rules", AsyncMock(return_value=[rule_row()])):
            resp = client.get("/api/v1/alerts/rules", params={"project_id": "p"})
        assert resp.status_code == 200 and "TOPSECRET" not in resp.text

    def test_get_404(self, client):
        with patch.object(svc, "get_rule", AsyncMock(return_value=None)):
            assert client.get(f"/api/v1/alerts/rules/{uuid.uuid4()}").status_code == 404

    def test_patch_merges_with_existing_and_revalidates(self, client):
        existing = rule_row()
        with patch.object(svc, "get_rule", AsyncMock(return_value=existing)), \
             patch.object(svc, "update_rule", AsyncMock(return_value=rule_row(threshold=0.7))) as upd:
            resp = client.patch(f"/api/v1/alerts/rules/{existing['id']}", json={"threshold": 0.7})
        assert resp.status_code == 200
        cleaned = upd.call_args.args[2]
        assert cleaned["threshold"] == 0.7 and cleaned["name"] == "High errors"
        assert cleaned["channel_config"] == {"url": "https://example.com/secret/path",
                                             "secret": "TOPSECRET"}

    def test_patch_that_makes_rule_invalid_is_rejected_and_not_saved(self, client):
        existing = rule_row()
        with patch.object(svc, "get_rule", AsyncMock(return_value=existing)), \
             patch.object(svc, "update_rule", AsyncMock()) as upd:
            resp = client.patch(f"/api/v1/alerts/rules/{existing['id']}", json={"channel": "email"})
        assert resp.status_code == 422
        upd.assert_not_called()

    def test_patch_unknown_rule_404(self, client):
        with patch.object(svc, "get_rule", AsyncMock(return_value=None)):
            assert client.patch(f"/api/v1/alerts/rules/{uuid.uuid4()}", json={"name": "x"}).status_code == 404

    def test_toggle_and_delete(self, client):
        rid = str(uuid.uuid4())
        with patch.object(svc, "toggle_rule", AsyncMock(return_value=rule_row(active=False))):
            assert client.patch(f"/api/v1/alerts/rules/{rid}/toggle").json()["active"] is False
        with patch.object(svc, "toggle_rule", AsyncMock(return_value=None)):
            assert client.patch(f"/api/v1/alerts/rules/{rid}/toggle").status_code == 404
        with patch.object(svc, "delete_rule", AsyncMock(return_value=True)):
            assert client.delete(f"/api/v1/alerts/rules/{rid}").status_code == 204
        with patch.object(svc, "delete_rule", AsyncMock(return_value=False)):
            assert client.delete(f"/api/v1/alerts/rules/{rid}").status_code == 404

    def test_test_endpoint_reports_delivery_result(self, client):
        for result, ok in ((NotifyResult(True, "HTTP 200", 200), True),
                           (NotifyResult(False, "HTTP 500", 500), False)):
            with patch.object(svc, "get_rule", AsyncMock(return_value=rule_row())), \
                 patch.object(routes, "send_test", AsyncMock(return_value=result)):
                resp = client.post(f"/api/v1/alerts/rules/{uuid.uuid4()}/test")
            assert resp.status_code == 200 and resp.json()["ok"] is ok

    def test_metric_catalogue(self, client):
        data = client.get("/api/v1/alerts/metrics").json()
        by_name = {m["name"]: m for m in data}
        assert {"hallucination_rate", "error_rate", "eval_accuracy"} <= set(by_name)
        assert by_name["request_count"]["min_samples_applies"] is False
        assert by_name["eval_regression_count"]["supports_relative"] is False


class TestIncidents:
    def test_list_and_status_filter(self, client):
        with patch.object(svc, "list_incidents", AsyncMock(return_value=[incident_row()])) as lst:
            resp = client.get("/api/v1/alerts/incidents", params={"project_id": "p", "status": "open"})
        assert resp.status_code == 200 and lst.call_args.args[2] == "open"
        assert client.get("/api/v1/alerts/incidents",
                          params={"project_id": "p", "status": "weird"}).status_code == 422

    def test_manual_resolve_outcomes(self, client):
        iid = str(uuid.uuid4())
        cases = [(("ok", incident_row(resolved_at=NOW, resolved_by="manual")), 200),
                 (("not_found", None), 404), (("already_resolved", incident_row()), 409)]
        for outcome, code in cases:
            with patch.object(svc, "resolve_incident", AsyncMock(return_value=outcome)):
                assert client.post(f"/api/v1/alerts/incidents/{iid}/resolve").status_code == code


class TestEvaluateNow:
    def test_defaults_to_dry_run(self, client):
        with patch.object(routes, "AlertEngine") as engine_cls:
            engine_cls.return_value.run = AsyncMock(return_value=RunReport(dry_run=True))
            resp = client.post("/api/v1/alerts/evaluate")
            assert resp.status_code == 200 and resp.json()["dry_run"] is True
            assert engine_cls.return_value.run.call_args.kwargs == {"project_id": None, "dry_run": True}

            client.post("/api/v1/alerts/evaluate", params={"dry_run": "false", "project_id": "p"})
            assert engine_cls.return_value.run.call_args.kwargs == {"project_id": "p", "dry_run": False}
