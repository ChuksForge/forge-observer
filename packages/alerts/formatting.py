"""packages/alerts/formatting.py — human-readable rendering of metric values and conditions."""

from __future__ import annotations

from typing import Optional

from packages.alerts.metrics import METRICS

OP_SYMBOL = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "eq": "=="}


def format_value(metric: str, value: Optional[float], mode: str = "absolute") -> str:
    if value is None:
        return "n/a"
    if mode == "relative_change":
        return f"{value:+.1f}%"
    unit = METRICS[metric].unit if metric in METRICS else ""
    if unit == "ratio":
        return f"{value * 100:.1f}%"
    if unit == "ms":
        return f"{value:,.0f} ms"
    if unit == "usd":
        return f"${value:,.4f}" if abs(value) < 1 else f"${value:,.2f}"
    if unit == "score":
        return f"{value:.3f}"
    if unit == "count":
        return f"{value:,.0f}"
    return f"{value:g}"


def format_threshold(metric: str, operator: str, threshold: float, mode: str = "absolute") -> str:
    sym = OP_SYMBOL.get(operator, operator)
    if mode == "relative_change":
        return f"{sym} {threshold:+.1f}%"
    return f"{sym} {format_value(metric, threshold)}"


def format_window(secs: int) -> str:
    if secs < 120:
        return f"{secs} s"
    if secs < 7200:
        mins = secs / 60
        return f"{int(mins)} min" if mins.is_integer() else f"{mins:.1f} min"
    hours = secs / 3600
    return f"{int(hours)} h" if hours.is_integer() else f"{hours:.1f} h"
