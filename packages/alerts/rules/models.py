"""packages/alerts/rules/models.py — the AlertRule value object and comparison logic."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field

OPERATORS = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "eq": "=="}
MODES = ("absolute", "relative_change")
SEVERITIES = ("info", "warning", "critical")
CHANNELS = ("slack", "email", "webhook")


def compare(value: float, operator: str, threshold: float) -> bool:
    """True when `value <operator> threshold` holds."""
    if operator == "gt":
        return value > threshold
    if operator == "gte":
        return value >= threshold
    if operator == "lt":
        return value < threshold
    if operator == "lte":
        return value <= threshold
    if operator == "eq":
        return math.isclose(value, threshold, rel_tol=1e-9, abs_tol=1e-9)
    raise ValueError(f"unknown operator {operator!r}")


def _json_obj(raw) -> dict:
    if raw is None:
        return {}
    if isinstance(raw, str):
        raw = json.loads(raw)
    return dict(raw)


@dataclass
class AlertRule:
    id: str
    project_id: str
    name: str
    metric: str
    operator: str
    threshold: float
    window_secs: int
    channel: str
    channel_config: dict = field(default_factory=dict)
    mode: str = "absolute"
    severity: str = "warning"
    min_samples: int = 5
    cooldown_secs: int = 300
    notify_on_resolve: bool = True
    active: bool = True

    @classmethod
    def from_row(cls, row) -> "AlertRule":
        return cls(
            id=str(row["id"]), project_id=row["project_id"], name=row["name"],
            metric=row["metric"], operator=row["operator"],
            threshold=float(row["threshold"]), window_secs=int(row["window_secs"]),
            channel=row["channel"], channel_config=_json_obj(row["channel_config"]),
            mode=row["mode"], severity=row["severity"], min_samples=int(row["min_samples"]),
            cooldown_secs=int(row["cooldown_secs"]),
            notify_on_resolve=bool(row["notify_on_resolve"]), active=bool(row["active"]),
        )
