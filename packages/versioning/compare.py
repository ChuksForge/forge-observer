"""
packages/versioning/compare.py

Metric deltas between two prompt versions, with significance testing so a 2-point swing on
12 traces is not reported as an improvement.

Input is one aggregate dict per version (produced by prompt_service.version_stats):

    n, errors, scored, hallucinated,
    avg_latency_ms, sd_latency_ms, p50_latency_ms, p95_latency_ms,
    avg_cost_usd, sd_cost_usd, total_cost_usd, avg_tokens

Tests
  * rates (hallucination, error): two-proportion z-test
  * means (latency, cost):        Welch-style normal approximation: unequal-variance standard
                                  error, p-value from the normal distribution, not a t-test (fine for the
                                  sample sizes needed to pass `min_samples`)
  * p50/p95/tokens:               reported as deltas only (no variance information)

All tracked metrics are "lower is better".
"""

from __future__ import annotations

import math
from typing import Optional

DEFAULT_MIN_SAMPLES = 30
DEFAULT_ALPHA = 0.05


def _norm_sf2(z: float) -> float:
    """Two-sided p-value for a standard normal statistic."""
    return math.erfc(abs(z) / math.sqrt(2.0))


def _two_prop_p(x1: int, n1: int, x2: int, n2: int) -> float:
    x1, x2 = min(x1, n1), min(x2, n2)          # counts can never exceed their denominator
    p1, p2 = x1 / n1, x2 / n2
    pooled = (x1 + x2) / (n1 + n2)
    se = math.sqrt(pooled * (1 - pooled) * (1 / n1 + 1 / n2))
    if se == 0:
        return 1.0
    return _norm_sf2((p2 - p1) / se)


def _welch_p(m1: float, s1: Optional[float], n1: int,
             m2: float, s2: Optional[float], n2: int) -> Optional[float]:
    if s1 is None or s2 is None or n1 < 2 or n2 < 2:
        return None
    se = math.sqrt(s1 * s1 / n1 + s2 * s2 / n2)
    if se == 0:
        return 1.0 if m1 == m2 else 0.0
    return _norm_sf2((m2 - m1) / se)


def _f(v) -> Optional[float]:
    return None if v is None else float(v)


def _rel(base: Optional[float], cand: Optional[float]) -> Optional[float]:
    if base is None or cand is None or base == 0:
        return None
    return (cand - base) / base


def _verdict(delta: Optional[float], p: Optional[float], enough: bool, alpha: float) -> str:
    if delta is None:
        return "no_data"
    if not enough:
        return "insufficient_data"
    if p is None:
        return "not_tested"
    if p >= alpha or delta == 0:
        return "no_significant_change"
    return "improved" if delta < 0 else "regressed"      # lower is better


def _metric(name: str, base, cand, n_base: int, n_cand: int, p: Optional[float],
            min_samples: int, alpha: float, unit: str) -> dict:
    base, cand = _f(base), _f(cand)
    delta = None if base is None or cand is None else cand - base
    enough = n_base >= min_samples and n_cand >= min_samples
    return {"metric": name, "unit": unit, "base": base, "candidate": cand,
            "abs_delta": delta, "rel_delta": _rel(base, cand),
            "n_base": n_base, "n_candidate": n_cand,
            "p_value": None if p is None else round(p, 6),
            "verdict": _verdict(delta, p, enough, alpha)}


def _pct(x: float) -> str:
    return f"{abs(x) * 100:.1f}%"


def _sentence(m: dict, base_label: str, cand_label: str) -> Optional[str]:
    label = {"hallucination_rate": "hallucination rate", "error_rate": "error rate",
             "avg_latency_ms": "average latency", "avg_cost_usd": "average cost per call"}.get(m["metric"])
    if label is None or m["rel_delta"] is None or m["verdict"] not in ("improved", "regressed"):
        return None
    word = "lower" if m["rel_delta"] < 0 else "higher"
    if m["unit"] == "ratio":
        detail = f"{m['base'] * 100:.1f}% -> {m['candidate'] * 100:.1f}%"
    elif m["unit"] == "ms":
        detail = f"{m['base']:.0f} ms -> {m['candidate']:.0f} ms"
    else:
        detail = f"${m['base']:.5f} -> ${m['candidate']:.5f}"
    return f"{cand_label} has {_pct(m['rel_delta'])} {word} {label} than {base_label} ({detail})"


def compare_versions(base: dict, cand: dict, base_label: str = "base",
                     cand_label: str = "candidate",
                     min_samples: int = DEFAULT_MIN_SAMPLES,
                     alpha: float = DEFAULT_ALPHA) -> dict:
    """Compare candidate against base. Pure function."""
    nb, nc = int(base.get("n") or 0), int(cand.get("n") or 0)
    sb, sc = int(base.get("scored") or 0), int(cand.get("scored") or 0)
    hb, hc = int(base.get("hallucinated") or 0), int(cand.get("hallucinated") or 0)
    eb, ec = int(base.get("errors") or 0), int(cand.get("errors") or 0)

    metrics: list[dict] = []

    h_base = hb / sb if sb else None
    h_cand = hc / sc if sc else None
    p = _two_prop_p(hb, sb, hc, sc) if sb and sc else None
    metrics.append(_metric("hallucination_rate", h_base, h_cand, sb, sc, p, min_samples, alpha, "ratio"))

    e_base = eb / nb if nb else None
    e_cand = ec / nc if nc else None
    p = _two_prop_p(eb, nb, ec, nc) if nb and nc else None
    metrics.append(_metric("error_rate", e_base, e_cand, nb, nc, p, min_samples, alpha, "ratio"))

    p = _welch_p(_f(base.get("avg_latency_ms")) or 0, _f(base.get("sd_latency_ms")), nb,
                 _f(cand.get("avg_latency_ms")) or 0, _f(cand.get("sd_latency_ms")), nc)
    metrics.append(_metric("avg_latency_ms", base.get("avg_latency_ms"), cand.get("avg_latency_ms"),
                           nb, nc, p, min_samples, alpha, "ms"))

    p = _welch_p(_f(base.get("avg_cost_usd")) or 0, _f(base.get("sd_cost_usd")), nb,
                 _f(cand.get("avg_cost_usd")) or 0, _f(cand.get("sd_cost_usd")), nc)
    metrics.append(_metric("avg_cost_usd", base.get("avg_cost_usd"), cand.get("avg_cost_usd"),
                           nb, nc, p, min_samples, alpha, "usd"))

    for name, unit in (("p50_latency_ms", "ms"), ("p95_latency_ms", "ms"), ("avg_tokens", "tokens")):
        metrics.append(_metric(name, base.get(name), cand.get(name), nb, nc, None,
                               min_samples, alpha, unit))

    verdicts = {m["verdict"] for m in metrics if m["metric"] in
                ("hallucination_rate", "error_rate", "avg_latency_ms", "avg_cost_usd")}
    if "improved" in verdicts and "regressed" in verdicts:
        overall = "mixed"
    elif "regressed" in verdicts:
        overall = "regressed"
    elif "improved" in verdicts:
        overall = "improved"
    elif nb < min_samples or nc < min_samples:
        overall = "insufficient_data"
    else:
        overall = "no_significant_change"

    summary = [s for s in (_sentence(m, base_label, cand_label) for m in metrics) if s]
    if not summary:
        if overall == "insufficient_data":
            summary = [f"Not enough traces to compare {cand_label} with {base_label} "
                       f"({nc} vs {nb}; need at least {min_samples} each)."]
        else:
            summary = [f"No statistically significant difference between {cand_label} and {base_label}."]

    return {"base_label": base_label, "candidate_label": cand_label,
            "base_traces": nb, "candidate_traces": nc,
            "min_samples": min_samples, "alpha": alpha,
            "overall": overall, "summary": summary, "metrics": metrics}
