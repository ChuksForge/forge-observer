"""
packages/routing/router.py

Rule-based model routing, with cost-optimised choice among candidates using the pricing
table in packages/analytics/pricing_models.py.

Rules are data (a dict or JSON file), not code, so they can change without a deploy:

    {
      "default": {"model": "claude-sonnet-4", "provider": "anthropic"},
      "est_output_tokens": 300,
      "rules": [
        {"name": "short-and-cheap", "when": {"input_tokens_lt": 500},
         "model": "gpt-3.5-turbo", "provider": "openai"},
        {"name": "code", "when": {"prompt_matches": "```|def |class "},
         "cheapest_of": [{"model": "claude-sonnet-4", "provider": "anthropic"},
                         {"model": "gpt-4o", "provider": "openai"}]}
      ]
    }

First matching rule wins; all conditions in a rule must hold. Conditions:
  input_tokens_lt / _lte / _gt / _gte    estimated input tokens (system + prompt)
  prompt_contains                        case-insensitive substring (string or list: any)
  prompt_matches                         regex searched in the prompt
  metadata_equals                        {"key": value, ...} all equal
  requested_model                        the model the caller asked for (string or list)

Token counts are ESTIMATES (tiktoken if installed, else ~4 chars per token), so a threshold of
500 means "about 500". Costs are estimates for the routing decision, not billing.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from packages.analytics.pricing_models import compute_cost, lookup_pricing
from packages.analytics.token_counter import estimate_tokens

_NUMERIC = ("input_tokens_lt", "input_tokens_lte", "input_tokens_gt", "input_tokens_gte")
_CONDITIONS = set(_NUMERIC) | {"prompt_contains", "prompt_matches", "metadata_equals", "requested_model"}


class RoutingConfigError(ValueError):
    """Raised for an invalid routing configuration."""


@dataclass(frozen=True)
class Target:
    model: str
    provider: str = ""


@dataclass
class Rule:
    name: str
    targets: list[Target]
    when: dict[str, Any] = field(default_factory=dict)
    _regex: Optional[re.Pattern] = field(default=None, repr=False, compare=False)


@dataclass
class RouteDecision:
    model: str
    provider: str
    rule: Optional[str]                  # None when the default was used
    reason: str
    est_input_tokens: int
    est_output_tokens: int
    est_cost_usd: Optional[float]
    baseline_model: Optional[str]
    baseline_cost_usd: Optional[float]
    savings_usd: Optional[float]         # baseline - chosen; negative if routing costs more

    def to_metadata(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None}


def _target(raw: Any, where: str) -> Target:
    if not isinstance(raw, dict) or not isinstance(raw.get("model"), str) or not raw["model"]:
        raise RoutingConfigError(f"{where}: needs a non-empty 'model'")
    return Target(raw["model"], str(raw.get("provider", "")))


class Router:
    def __init__(self, rules: list[Rule], default: Target, est_output_tokens: int = 256,
                 estimator: Callable[[str, str], int] = estimate_tokens):
        if est_output_tokens < 0:
            raise RoutingConfigError("est_output_tokens must be >= 0")
        self.rules, self.default = rules, default
        self.est_output_tokens, self._estimate = est_output_tokens, estimator

    # ── construction ──────────────────────────────────────────────────────────

    @classmethod
    def from_config(cls, cfg: dict, **kw) -> "Router":
        if not isinstance(cfg, dict) or "default" not in cfg:
            raise RoutingConfigError("config needs a 'default' target")
        default = _target(cfg["default"], "default")
        rules: list[Rule] = []
        names: set[str] = set()
        for i, raw in enumerate(cfg.get("rules", [])):
            where = f"rules[{i}]"
            name = raw.get("name") or f"rule-{i + 1}"
            if name in names:
                raise RoutingConfigError(f"{where}: duplicate rule name {name!r}")
            names.add(name)
            if ("model" in raw) == ("cheapest_of" in raw):
                raise RoutingConfigError(f"{where}: give exactly one of 'model' or 'cheapest_of'")
            targets = ([_target(raw, where)] if "model" in raw
                       else [_target(t, f"{where}.cheapest_of[{j}]") for j, t in enumerate(raw["cheapest_of"])])
            if not targets:
                raise RoutingConfigError(f"{where}: 'cheapest_of' must not be empty")
            when = raw.get("when", {})
            if not isinstance(when, dict) or not when:
                raise RoutingConfigError(f"{where}: 'when' must be a non-empty object")
            unknown = set(when) - _CONDITIONS
            if unknown:
                raise RoutingConfigError(f"{where}: unknown condition(s) {sorted(unknown)}")
            for k in _NUMERIC:
                if k in when and (not isinstance(when[k], (int, float)) or isinstance(when[k], bool)):
                    raise RoutingConfigError(f"{where}: {k} must be a number")
            rx = None
            if "prompt_matches" in when:
                try:
                    rx = re.compile(when["prompt_matches"], re.I)
                except (re.error, TypeError) as exc:
                    raise RoutingConfigError(f"{where}: bad prompt_matches regex: {exc}")
            if "metadata_equals" in when and not isinstance(when["metadata_equals"], dict):
                raise RoutingConfigError(f"{where}: metadata_equals must be an object")
            rules.append(Rule(name, targets, when, rx))
        return cls(rules, default, int(cfg.get("est_output_tokens", 256)), **kw)

    @classmethod
    def from_file(cls, path: str, **kw) -> "Router":
        with open(path, encoding="utf-8") as fh:
            return cls.from_config(json.load(fh), **kw)

    # ── routing ───────────────────────────────────────────────────────────────

    def route(self, prompt: str, system_prompt: str = "", metadata: Optional[dict] = None,
              requested_model: Optional[str] = None, est_output_tokens: Optional[int] = None,
              annotate: bool = True) -> RouteDecision:
        meta = metadata or {}
        out_tokens = self.est_output_tokens if est_output_tokens is None else est_output_tokens
        in_tokens = self._estimate(f"{system_prompt}\n{prompt}" if system_prompt else prompt,
                                   requested_model or self.default.model)

        chosen: Optional[Target] = None
        rule_name: Optional[str] = None
        reason = "no rule matched; used default"
        for rule in self.rules:
            if self._matches(rule, prompt, meta, in_tokens, requested_model):
                chosen, rule_name = self._pick(rule.targets, in_tokens, out_tokens), rule.name
                reason = f"matched rule {rule.name!r}" + (
                    f" (cheapest of {len(rule.targets)})" if len(rule.targets) > 1 else "")
                break
        if chosen is None:
            chosen = self.default

        baseline = Target(requested_model, "") if requested_model else self.default
        cost = self._cost(chosen, in_tokens, out_tokens)
        base_cost = self._cost(baseline, in_tokens, out_tokens)
        decision = RouteDecision(
            model=chosen.model, provider=chosen.provider, rule=rule_name, reason=reason,
            est_input_tokens=in_tokens, est_output_tokens=out_tokens, est_cost_usd=cost,
            baseline_model=baseline.model, baseline_cost_usd=base_cost,
            savings_usd=None if cost is None or base_cost is None else round(base_cost - cost, 8))
        if annotate:
            _annotate_span(decision)
        return decision

    # ── internals ─────────────────────────────────────────────────────────────

    @staticmethod
    def _matches(rule: Rule, prompt: str, meta: dict, in_tokens: int, requested: Optional[str]) -> bool:
        w = rule.when
        if "input_tokens_lt" in w and not in_tokens < w["input_tokens_lt"]:
            return False
        if "input_tokens_lte" in w and not in_tokens <= w["input_tokens_lte"]:
            return False
        if "input_tokens_gt" in w and not in_tokens > w["input_tokens_gt"]:
            return False
        if "input_tokens_gte" in w and not in_tokens >= w["input_tokens_gte"]:
            return False
        if "prompt_contains" in w:
            needles = w["prompt_contains"] if isinstance(w["prompt_contains"], list) else [w["prompt_contains"]]
            if not any(str(n).lower() in prompt.lower() for n in needles):
                return False
        if rule._regex is not None and not rule._regex.search(prompt):
            return False
        if "metadata_equals" in w and any(meta.get(k) != v for k, v in w["metadata_equals"].items()):
            return False
        if "requested_model" in w:
            allowed = w["requested_model"] if isinstance(w["requested_model"], list) else [w["requested_model"]]
            if requested not in allowed:
                return False
        return True

    def _cost(self, t: Target, in_tokens: int, out_tokens: int) -> Optional[float]:
        if lookup_pricing(t.model, t.provider) is None:
            return None
        return compute_cost(t.model, t.provider, in_tokens, out_tokens)

    def _pick(self, targets: list[Target], in_tokens: int, out_tokens: int) -> Target:
        if len(targets) == 1:
            return targets[0]
        priced = [(c, i, t) for i, t in enumerate(targets) if (c := self._cost(t, in_tokens, out_tokens)) is not None]
        return min(priced)[2] if priced else targets[0]     # unknown pricing everywhere: first listed


def _annotate_span(decision: RouteDecision) -> None:
    try:
        from packages.tracing.tracer import current_span
    except Exception:
        return
    span = current_span()
    if span is not None:
        span.metadata["routing"] = decision.to_metadata()
