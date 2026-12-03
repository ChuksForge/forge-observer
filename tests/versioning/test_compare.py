"""tests/versioning/test_compare.py: version comparison and significance."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.versioning.compare import compare_versions

BASE = dict(n=400, errors=8, scored=400, hallucinated=80, avg_latency_ms=900.0, sd_latency_ms=300.0,
            p50_latency_ms=850.0, p95_latency_ms=1500.0, avg_cost_usd=0.002, sd_cost_usd=0.001,
            avg_tokens=500.0)


def by_name(result):
    return {m["metric"]: m for m in result["metrics"]}


def test_significant_hallucination_improvement_with_summary_sentence():
    cand = dict(BASE, n=380, scored=380, hallucinated=46, errors=6)
    r = compare_versions(BASE, cand, "v2.2", "v2.3")
    m = by_name(r)["hallucination_rate"]
    assert m["verdict"] == "improved" and m["p_value"] < 0.05
    assert abs(m["base"] - 0.2) < 1e-9 and abs(m["rel_delta"] - (-0.395)) < 0.01
    assert r["overall"] == "improved"
    assert r["summary"][0].startswith("v2.3 has 39.5% lower hallucination rate than v2.2")


def test_small_difference_is_not_significant():
    cand = dict(BASE, hallucinated=76)                      # 19% vs 20% on the same n
    r = compare_versions(BASE, cand)
    assert by_name(r)["hallucination_rate"]["verdict"] == "no_significant_change"
    assert r["overall"] == "no_significant_change"
    assert "No statistically significant difference" in r["summary"][0]


def test_regression_detected():
    cand = dict(BASE, hallucinated=150)
    r = compare_versions(BASE, cand, "a", "b")
    assert by_name(r)["hallucination_rate"]["verdict"] == "regressed"
    assert r["overall"] == "regressed" and "higher hallucination rate" in r["summary"][0]


def test_mixed_when_one_metric_improves_and_another_regresses():
    cand = dict(BASE, hallucinated=40, avg_latency_ms=1500.0)
    r = compare_versions(BASE, cand)
    assert r["overall"] == "mixed"


def test_insufficient_data_never_claims_an_improvement():
    small_b = dict(BASE, n=10, scored=10, hallucinated=5)
    small_c = dict(BASE, n=12, scored=12, hallucinated=0)
    r = compare_versions(small_b, small_c)
    assert by_name(r)["hallucination_rate"]["verdict"] == "insufficient_data"
    assert r["overall"] == "insufficient_data" and "Not enough traces" in r["summary"][0]


def test_unscored_traces_do_not_count_toward_hallucination_sample():
    b = dict(BASE, scored=0, hallucinated=0)
    r = compare_versions(b, BASE)
    m = by_name(r)["hallucination_rate"]
    assert m["base"] is None and m["verdict"] == "no_data"


def test_empty_inputs_do_not_crash():
    r = compare_versions({}, {})
    assert r["overall"] == "insufficient_data"


def test_counts_above_denominator_do_not_crash():
    r = compare_versions(dict(BASE, hallucinated=999), BASE)
    assert "overall" in r


def test_latency_regression_uses_welch_test():
    cand = dict(BASE, avg_latency_ms=1100.0)
    m = by_name(compare_versions(BASE, cand))["avg_latency_ms"]
    assert m["verdict"] == "regressed" and m["p_value"] < 0.001


def test_percentiles_are_reported_but_not_tested():
    m = by_name(compare_versions(BASE, dict(BASE, p95_latency_ms=3000.0)))["p95_latency_ms"]
    assert m["verdict"] == "not_tested" and m["abs_delta"] == 1500.0
