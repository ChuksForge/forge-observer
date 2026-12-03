"""
apps/api/routes/alerts.py

Alerting API.

  GET    /alerts/metrics                       metrics a rule can watch
  GET    /alerts/rules?project_id=             list rules (secrets masked)
  POST   /alerts/rules                         create (validated)
  GET    /alerts/rules/{id}
  PATCH  /alerts/rules/{id}                    partial update (re-validated as a whole)
  PATCH  /alerts/rules/{id}/toggle             pause/resume (pausing closes the open incident)
  DELETE /alerts/rules/{id}                    also deletes the rule's incident history
  POST   /alerts/rules/{id}/test               send a test notification, no incident
  GET    /alerts/incidents?project_id=&status= open | resolved | all
  POST   /alerts/incidents/{id}/resolve        manual resolve
  POST   /alerts/evaluate?project_id=&dry_run= evaluate now (dry run by default)

Note: per-project authorisation is provided by the tenancy layer (see docs/runbooks/tenancy.md).
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request
from apps.api.dependencies.auth import auth_mode
from apps.api.dependencies.tenancy import ensure_project, principal_of, scoped_db
from pydantic import BaseModel, ConfigDict, Field

from apps.api.services import alert_service
from packages.alerts.evaluators.engine import AlertEngine, send_test
from packages.alerts.metrics import METRICS
from packages.alerts.rules.models import AlertRule
from packages.alerts.rules.validation import RuleValidationError, validate_rule

router = APIRouter()


class RuleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str
    name: str
    metric: str
    operator: str
    threshold: float
    window_secs: int = 300
    mode: str = "absolute"
    severity: str = "warning"
    min_samples: int = 5
    cooldown_secs: int = 300
    notify_on_resolve: bool = True
    channel: str = "slack"
    channel_config: dict = Field(default_factory=dict)


class RulePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Optional[str] = None
    metric: Optional[str] = None
    operator: Optional[str] = None
    threshold: Optional[float] = None
    window_secs: Optional[int] = None
    mode: Optional[str] = None
    severity: Optional[str] = None
    min_samples: Optional[int] = None
    cooldown_secs: Optional[int] = None
    notify_on_resolve: Optional[bool] = None
    channel: Optional[str] = None
    channel_config: Optional[dict] = None


class RuleOut(BaseModel):
    id: str
    project_id: str
    name: str
    metric: str
    operator: str
    threshold: float
    window_secs: int
    mode: str
    severity: str
    min_samples: int
    cooldown_secs: int
    notify_on_resolve: bool
    channel: str
    channel_target: dict
    active: bool
    created_at: datetime
    updated_at: datetime


class IncidentOut(BaseModel):
    id: str
    rule_id: str
    rule_name: Optional[str]
    project_id: str
    metric: Optional[str]
    operator: Optional[str]
    mode: str
    severity: str
    metric_value: Optional[float]
    peak_value: Optional[float]
    last_value: Optional[float]
    threshold: Optional[float]
    fired_at: datetime
    resolved_at: Optional[datetime]
    resolved_by: Optional[str]
    last_evaluated_at: Optional[datetime]
    notification_sent: bool
    notification_attempts: int
    notification_error: Optional[str]
    resolve_notified: bool


def _invalid(exc: RuleValidationError) -> HTTPException:
    return HTTPException(status_code=422, detail={"errors": exc.errors})


def _rule_out(row: dict) -> RuleOut:
    return RuleOut(**alert_service.public_rule(row))


@router.get("/alerts/metrics")
async def list_metrics():
    return [{"name": m.name, "label": m.label, "description": m.description, "unit": m.unit,
             "source": m.source, "supports_relative": m.supports_relative,
             "min_samples_applies": m.needs_samples} for m in METRICS.values()]


@router.get("/alerts/rules", response_model=list[RuleOut])
async def list_rules(request: Request, project_id: str = Query(...)):
    return [_rule_out(r) for r in await alert_service.list_rules(scoped_db(request), project_id)]


@router.post("/alerts/rules", response_model=RuleOut, status_code=201)
async def create_rule(payload: RuleCreate, request: Request):
    await ensure_project(request, payload.project_id)
    try:
        cleaned = validate_rule(payload.model_dump())
    except RuleValidationError as exc:
        raise _invalid(exc)
    return _rule_out(await alert_service.create_rule(scoped_db(request), cleaned))


@router.get("/alerts/rules/{rule_id}", response_model=RuleOut)
async def get_rule(rule_id: str, request: Request):
    row = await alert_service.get_rule(scoped_db(request), rule_id)
    if not row:
        raise HTTPException(status_code=404, detail=f"Alert rule {rule_id} not found")
    return _rule_out(row)


@router.patch("/alerts/rules/{rule_id}/toggle", response_model=RuleOut)
async def toggle_rule(rule_id: str, request: Request):
    row = await alert_service.toggle_rule(scoped_db(request), rule_id)
    if not row:
        raise HTTPException(status_code=404, detail=f"Alert rule {rule_id} not found")
    return _rule_out(row)


@router.patch("/alerts/rules/{rule_id}", response_model=RuleOut)
async def update_rule(rule_id: str, payload: RulePatch, request: Request):
    db = scoped_db(request)
    existing = await alert_service.get_rule(db, rule_id)
    if not existing:
        raise HTTPException(status_code=404, detail=f"Alert rule {rule_id} not found")

    merged = {k: existing[k] for k in (
        "project_id", "name", "metric", "operator", "threshold", "window_secs", "mode",
        "severity", "min_samples", "cooldown_secs", "notify_on_resolve", "channel")}
    merged["channel_config"] = alert_service._cfg(existing["channel_config"])
    merged["threshold"] = float(merged["threshold"])
    merged.update(payload.model_dump(exclude_unset=True))
    try:
        cleaned = validate_rule(merged)
    except RuleValidationError as exc:
        raise _invalid(exc)
    return _rule_out(await alert_service.update_rule(db, rule_id, cleaned))


@router.delete("/alerts/rules/{rule_id}", status_code=204)
async def delete_rule(rule_id: str, request: Request):
    if not await alert_service.delete_rule(scoped_db(request), rule_id):
        raise HTTPException(status_code=404, detail=f"Alert rule {rule_id} not found")


@router.post("/alerts/rules/{rule_id}/test")
async def test_rule(rule_id: str, request: Request):
    """Send a test notification through the rule's channel. Always 200; see `ok`."""
    row = await alert_service.get_rule(scoped_db(request), rule_id)
    if not row:
        raise HTTPException(status_code=404, detail=f"Alert rule {rule_id} not found")
    result = await send_test(AlertRule.from_row(row))
    return {"ok": result.ok, "detail": result.detail, "status_code": result.status_code}


@router.get("/alerts/incidents", response_model=list[IncidentOut])
async def list_incidents(request: Request, project_id: str = Query(...),
                         status: str = Query("all", pattern="^(open|resolved|all)$"),
                         limit: int = Query(50, ge=1, le=200)):
    rows = await alert_service.list_incidents(scoped_db(request), project_id, status, limit)
    return [IncidentOut(**r) for r in rows]


@router.post("/alerts/incidents/{incident_id}/resolve", response_model=IncidentOut)
async def resolve_incident(incident_id: str, request: Request):
    outcome, row = await alert_service.resolve_incident(scoped_db(request), incident_id)
    if outcome == "not_found":
        raise HTTPException(status_code=404, detail=f"Incident {incident_id} not found")
    if outcome == "already_resolved":
        raise HTTPException(status_code=409, detail="Incident is already resolved")
    return IncidentOut(**row)


@router.post("/alerts/evaluate")
async def evaluate_now(request: Request, project_id: Optional[str] = Query(None),
                       dry_run: bool = Query(True)):
    """Evaluate rules now. Dry run (default) reports what would happen and changes nothing;
    with dry_run=false it opens/resolves incidents and sends notifications."""
    if project_id is None and auth_mode() == "enforced":
        raise HTTPException(status_code=400, detail="project_id is required")
    report = await AlertEngine(scoped_db(request)).run(project_id=project_id, dry_run=dry_run)
    return report.to_dict()
