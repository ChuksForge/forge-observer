"""tests/controls/test_routing.py: rule-based and cost-optimised routing."""

from __future__ import annotations

import json
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.analytics.pricing_models import compute_cost
from packages.routing import Router, RoutingConfigError
from packages.tracing.tracer import Tracer

CFG = {
    "default": {"model": "claude-sonnet-4", "provider": "anthropic"},
    "est_output_tokens": 256,
    "rules": [
        {"name": "short", "when": {"input_tokens_lt": 500}, "model": "gpt-3.5-turbo", "provider": "openai"},
        {"name": "code", "when": {"prompt_contains": ["def ", "class "], "input_tokens_gte": 500},
         "cheapest_of": [{"model": "claude-sonnet-4", "provider": "anthropic"},
                         {"model": "gpt-4o", "provider": "openai"}]},
        {"name": "vip", "when": {"metadata_equals": {"tier": "enterprise"}, "input_tokens_gte": 500},
         "model": "claude-opus-4", "provider": "anthropic"},
    ],
}
LONG = "word " * 2500          # ~3000 tokens by the chars/4 estimate


def router(**kw):
    return Router.from_config(CFG, **kw)


def fixed(n):
    return lambda text, model="": n


def test_short_prompt_routes_to_cheap_model():
    d = router().route("hello there", annotate=False)
    assert (d.model, d.provider, d.rule) == ("gpt-3.5-turbo", "openai", "short")


def test_long_prompt_falls_through_to_default():
    d = router().route(LONG, annotate=False)
    assert d.model == "claude-sonnet-4" and d.rule is None and "default" in d.reason


def test_first_matching_rule_wins_and_thresholds_are_exclusive_inclusive():
    assert router(estimator=fixed(499)).route("x", annotate=False).rule == "short"
    assert router(estimator=fixed(500)).route("x", annotate=False).rule is None


def test_all_conditions_in_a_rule_must_hold():
    r = router(estimator=fixed(800))
    assert r.route("def f(): pass", annotate=False).rule == "code"
    assert r.route("plain text", annotate=False).rule is None


def test_metadata_condition():
    r = router(estimator=fixed(800))
    assert r.route("x", metadata={"tier": "enterprise"}, annotate=False).model == "claude-opus-4"
    assert r.route("x", metadata={"tier": "free"}, annotate=False).rule is None


def test_cheapest_of_picks_lowest_estimated_cost():
    d = router(estimator=fixed(800)).route("def f(): pass", annotate=False)
    costs = {m: compute_cost(m, p, 800, 256) for m, p in (("claude-sonnet-4", "anthropic"), ("gpt-4o", "openai"))}
    assert costs["claude-sonnet-4"] != costs["gpt-4o"]
    assert d.model == min(costs, key=costs.get) and "cheapest of 2" in d.reason


def test_cheapest_of_ignores_models_without_pricing_and_falls_back_to_first():
    cfg = {"default": {"model": "claude-sonnet-4"}, "rules": [
        {"name": "r", "when": {"input_tokens_gte": 0}, "cheapest_of": [{"model": "mystery-a"}, {"model": "gpt-4o"}]},
        ]}
    assert Router.from_config(cfg).route("x", annotate=False).model == "gpt-4o"
    cfg["rules"][0]["cheapest_of"] = [{"model": "mystery-a"}, {"model": "mystery-b"}]
    assert Router.from_config(cfg).route("x", annotate=False).model == "mystery-a"


def test_savings_are_relative_to_requested_model_or_default():
    d = router().route("hello", requested_model="gpt-4o", annotate=False)
    assert d.baseline_model == "gpt-4o" and d.savings_usd > 0
    d2 = router().route("hello", annotate=False)
    assert d2.baseline_model == "claude-sonnet-4" and d2.savings_usd == round(d2.baseline_cost_usd - d2.est_cost_usd, 8)


def test_unknown_model_pricing_gives_no_cost_not_a_crash():
    cfg = {"default": {"model": "mystery"}, "rules": []}
    d = Router.from_config(cfg).route("hi", annotate=False)
    assert d.est_cost_usd is None and d.savings_usd is None


def test_regex_and_requested_model_conditions():
    cfg = {"default": {"model": "claude-sonnet-4"}, "rules": [
        {"name": "sql", "when": {"prompt_matches": r"\bselect\b.*\bfrom\b"}, "model": "gpt-4o"},
        {"name": "pin", "when": {"requested_model": ["o1", "o3-mini"]}, "model": "gpt-4o-mini"}]}
    r = Router.from_config(cfg)
    assert r.route("SELECT a FROM t", annotate=False).rule == "sql"
    assert r.route("hello", requested_model="o1", annotate=False).rule == "pin"
    assert r.route("hello", annotate=False).rule is None


def test_system_prompt_counts_toward_input_tokens():
    seen = []
    Router.from_config(CFG, estimator=lambda text, model="": seen.append(text) or 1).route(
        "user text", system_prompt="system text", annotate=False)
    assert "system text" in seen[0] and "user text" in seen[0]


@pytest.mark.parametrize("bad,fragment", [
    ({}, "default"),
    ({"default": {"model": "m"}, "rules": [{"when": {"input_tokens_lt": 1}}]}, "exactly one of"),
    ({"default": {"model": "m"}, "rules": [{"when": {"input_tokens_lt": 1}, "model": "a", "cheapest_of": [{"model": "b"}]}]}, "exactly one of"),
    ({"default": {"model": "m"}, "rules": [{"when": {"nope": 1}, "model": "a"}]}, "unknown condition"),
    ({"default": {"model": "m"}, "rules": [{"when": {}, "model": "a"}]}, "non-empty"),
    ({"default": {"model": "m"}, "rules": [{"when": {"input_tokens_lt": "5"}, "model": "a"}]}, "must be a number"),
    ({"default": {"model": "m"}, "rules": [{"when": {"prompt_matches": "("}, "model": "a"}]}, "regex"),
    ({"default": {"model": "m"}, "rules": [{"when": {"input_tokens_lt": 1}, "cheapest_of": []}]}, "must not be empty"),
    ({"default": {"model": "m"}, "rules": [{"name": "x", "when": {"input_tokens_lt": 1}, "model": "a"},
                                           {"name": "x", "when": {"input_tokens_lt": 2}, "model": "b"}]}, "duplicate"),
    ({"default": {}}, "model"),
])
def test_invalid_configs_are_rejected_with_a_clear_message(bad, fragment):
    with pytest.raises(RoutingConfigError) as exc:
        Router.from_config(bad)
    assert fragment in str(exc.value)


def test_from_file_roundtrip():
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(CFG, fh)
    try:
        assert Router.from_file(fh.name).route("hi", annotate=False).rule == "short"
    finally:
        os.unlink(fh.name)


def test_decision_is_recorded_on_the_current_span():
    captured = []

    class Cap:
        async def export(self, span):
            captured.append(span)

    tracer = Tracer(project_id="p", exporters=[Cap()])
    with tracer.start_span("llm"):
        router().route("hello")
    meta = captured[0].metadata["routing"]
    assert meta["model"] == "gpt-3.5-turbo" and meta["rule"] == "short" and "savings_usd" in meta
