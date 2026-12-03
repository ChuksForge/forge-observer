"""
packages/tenancy/plans.py

Plan limits, kept as data (override with a JSON file via FORGE_PLANS_FILE) so changing a limit
does not need a deploy. A limit of None means unlimited.

Unknown plan names fall back to the most restrictive plan ("free"), never to unlimited, so a
typo or a missing row cannot grant free capacity.

Free tier: 10,000 traces per month (from the build plan). The eval-run, project, member and
retention (free 14 days, pro 90) numbers are placeholders chosen here; adjust them in the plans file.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional


@dataclass(frozen=True)
class Plan:
    name: str
    traces_per_month: Optional[int]
    eval_runs_per_month: Optional[int]
    max_projects: Optional[int]
    max_members: Optional[int]
    retention_days: Optional[int] = None      # how long spans are kept; None = the deployment default


DEFAULT_PLANS: dict[str, Plan] = {
    "free": Plan("free", 10_000, 100, 3, 3, 14),
    "pro": Plan("pro", 1_000_000, 5_000, None, None, 90),
    "enterprise": Plan("enterprise", None, None, None, None),
}
FALLBACK_PLAN = "free"
_FIELDS = ("traces_per_month", "eval_runs_per_month", "max_projects", "max_members", "retention_days")


def load_plans(path: Optional[str] = None) -> dict[str, Plan]:
    """Defaults, overridden per plan by an optional JSON file. Raises ValueError if invalid."""
    plans = dict(DEFAULT_PLANS)
    path = path or os.getenv("FORGE_PLANS_FILE")
    if not path:
        return plans
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise ValueError("plans file must be an object of plan name -> limits")
    for name, limits in raw.items():
        if not isinstance(limits, dict):
            raise ValueError(f"plan {name!r}: limits must be an object")
        unknown = set(limits) - set(_FIELDS)
        if unknown:
            raise ValueError(f"plan {name!r}: unknown limit(s) {sorted(unknown)}")
        base = plans.get(name, Plan(name, None, None, None, None))
        merged = {f: limits.get(f, getattr(base, f)) for f in _FIELDS}
        for f, v in merged.items():
            if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 0):
                raise ValueError(f"plan {name!r}: {f} must be a non-negative integer or null")
        plans[name] = Plan(name, **merged)
    if FALLBACK_PLAN not in plans:
        raise ValueError(f"plans must include {FALLBACK_PLAN!r}")
    return plans


def get_plan(name: Optional[str], plans: Optional[dict[str, Plan]] = None) -> Plan:
    plans = plans or DEFAULT_PLANS
    return plans.get(name or "", plans[FALLBACK_PLAN])


def period_key(now: Optional[datetime] = None) -> str:
    """Billing period (UTC calendar month) as YYYYMM."""
    now = now or datetime.now(timezone.utc)
    return f"{now.year:04d}{now.month:02d}"


def next_period_start(now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    return datetime(year, month, 1, tzinfo=timezone.utc)
