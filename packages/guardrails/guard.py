"""
packages/guardrails/guard.py

Composes the detectors into a Guard that runs synchronously around an LLM call.

    guard = Guard(GuardrailConfig(input_pii="redact", injection="block",
                                  output_schema={"type": "object", "required": ["answer"]}))

    @guard.protect                      # checks the prompt before, the reply after
    def ask(prompt: str) -> str: ...

Actions per check: "off", "flag" (record only), "redact" (PII only: replace in place) and
"block" (raise GuardrailViolation; for input checks the LLM is never called).

What gets recorded on the current trace span (span.metadata["guardrails"]) is violation
kinds, stages and actions. Never the text that triggered them.
"""

from __future__ import annotations

import functools
import inspect
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .injection import detect_injection
from .output import ContentPolicy, parse_json_output, validate_schema
from .pii import detect_pii, redact

_PII_ACTIONS = ("off", "flag", "redact", "block")
_FLAG_BLOCK = ("off", "flag", "block")


class GuardrailViolation(Exception):
    """Raised when a check with action 'block' fails."""

    def __init__(self, result: "GuardResult"):
        kinds = ", ".join(sorted({v.kind for v in result.violations if v.action == "block"}))
        super().__init__(f"guardrail blocked ({result.stage}): {kinds}")
        self.result = result


@dataclass(frozen=True)
class Violation:
    kind: str
    action: str                 # flag | redact | block
    stage: str                  # input | output
    detail: str = ""

    def to_dict(self) -> dict:
        return {"kind": self.kind, "action": self.action, "stage": self.stage, "detail": self.detail[:200]}


@dataclass
class GuardResult:
    stage: str
    text: str                                   # possibly redacted
    allowed: bool = True
    violations: list[Violation] = field(default_factory=list)
    parsed: Any = None                          # parsed JSON when an output schema is set

    @property
    def modified(self) -> bool:
        return any(v.action == "redact" for v in self.violations)


@dataclass
class GuardrailConfig:
    input_pii: str = "redact"
    output_pii: str = "redact"
    pii_kinds: Optional[set[str]] = None
    injection: str = "block"
    injection_block_threshold: float = 0.6
    injection_flag_threshold: float = 0.3
    max_input_chars: Optional[int] = None
    output_schema: Optional[dict] = None
    schema_action: str = "block"
    content_policy: Optional[ContentPolicy] = None
    content_action: str = "block"

    def __post_init__(self) -> None:
        for name, allowed in (("input_pii", _PII_ACTIONS), ("output_pii", _PII_ACTIONS),
                              ("injection", _FLAG_BLOCK), ("schema_action", _FLAG_BLOCK),
                              ("content_action", _FLAG_BLOCK)):
            if getattr(self, name) not in allowed:
                raise ValueError(f"{name} must be one of {allowed}, got {getattr(self, name)!r}")
        if not 0 <= self.injection_flag_threshold <= self.injection_block_threshold <= 1:
            raise ValueError("need 0 <= injection_flag_threshold <= injection_block_threshold <= 1")


class Guard:
    def __init__(self, config: Optional[GuardrailConfig] = None,
                 on_result: Optional[Callable[[GuardResult], None]] = None):
        self.config = config or GuardrailConfig()
        self.on_result = on_result

    # ── checks ────────────────────────────────────────────────────────────────

    def check_input(self, text: str) -> GuardResult:
        c, res = self.config, GuardResult("input", text)
        if c.max_input_chars is not None and len(text) > c.max_input_chars:
            res.violations.append(Violation("input_too_long", "block", "input",
                                            f"{len(text)} > {c.max_input_chars}"))
        if c.injection != "off":
            inj = detect_injection(text)
            if inj.score >= c.injection_block_threshold:
                res.violations.append(Violation("prompt_injection",
                                                "block" if c.injection == "block" else "flag", "input",
                                                f"score={inj.score} patterns={','.join(inj.matches)}"))
            elif inj.score >= c.injection_flag_threshold:
                res.violations.append(Violation("prompt_injection_suspected", "flag", "input",
                                                f"score={inj.score} patterns={','.join(inj.matches)}"))
        res.text = self._pii(res, text, c.input_pii, "input")
        return self._finish(res)

    def check_output(self, text: str) -> GuardResult:
        c, res = self.config, GuardResult("output", text)
        if c.content_policy is not None and c.content_action != "off":
            for name in c.content_policy.check(text):
                res.violations.append(Violation("content_policy", c.content_action, "output", name))
        if c.output_schema is not None and c.schema_action != "off":
            parsed, err = parse_json_output(text)
            problems = [err] if err else validate_schema(parsed, c.output_schema)
            if problems:
                for p in problems[:5]:
                    res.violations.append(Violation("schema", c.schema_action, "output", p))
            else:
                res.parsed = parsed
        res.text = self._pii(res, text, c.output_pii, "output")
        return self._finish(res)

    # ── helpers ───────────────────────────────────────────────────────────────

    def _pii(self, res: GuardResult, text: str, action: str, stage: str) -> str:
        if action == "off":
            return text
        findings = detect_pii(text, self.config.pii_kinds)
        if not findings:
            return text
        kinds: dict[str, int] = {}
        for f in findings:
            kinds[f.kind] = kinds.get(f.kind, 0) + 1
        for kind, n in sorted(kinds.items()):
            res.violations.append(Violation(f"pii:{kind}", action, stage, f"{n} found"))
        return redact(text, findings) if action == "redact" else text

    def _finish(self, res: GuardResult) -> GuardResult:
        res.allowed = not any(v.action == "block" for v in res.violations)
        if self.on_result is not None:
            try:
                self.on_result(res)
            except Exception:           # a reporting hook must never break the call
                pass
        return res

    # ── decorator ─────────────────────────────────────────────────────────────

    def protect(self, func: Optional[Callable] = None, *, input_arg: Optional[str] = None):
        """
        Wrap a function that takes a prompt string and returns a reply string.

        `input_arg` names the prompt parameter (default: `prompt`, else the first parameter).
        Blocked input raises GuardrailViolation before the function runs. Redacted input is
        passed on in redacted form. A string result is checked and returned (redacted if
        needed); non-string results are not checked.
        """
        def decorate(fn: Callable) -> Callable:
            params = list(inspect.signature(fn).parameters)
            target = input_arg or ("prompt" if "prompt" in params else (params[0] if params else None))

            def prepare(args: tuple, kwargs: dict):
                if target is None:
                    return args, kwargs, None
                if target in kwargs:
                    if not isinstance(kwargs[target], str):
                        return args, kwargs, None
                    r = self.check_input(kwargs[target])
                    return args, {**kwargs, target: r.text}, r
                idx = params.index(target)
                if idx < len(args) and isinstance(args[idx], str):
                    r = self.check_input(args[idx])
                    return args[:idx] + (r.text,) + args[idx + 1:], kwargs, r
                return args, kwargs, None

            def after(result: Any, in_res: Optional[GuardResult]) -> Any:
                out_res = self.check_output(result) if isinstance(result, str) else None
                _annotate_span(in_res, out_res)
                if out_res is not None:
                    if not out_res.allowed:
                        raise GuardrailViolation(out_res)
                    return out_res.text
                return result

            if inspect.iscoroutinefunction(fn):
                @functools.wraps(fn)
                async def awrapper(*args, **kwargs):
                    args, kwargs, in_res = prepare(args, kwargs)
                    if in_res is not None and not in_res.allowed:
                        _annotate_span(in_res, None)
                        raise GuardrailViolation(in_res)
                    return after(await fn(*args, **kwargs), in_res)
                return awrapper

            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                args, kwargs, in_res = prepare(args, kwargs)
                if in_res is not None and not in_res.allowed:
                    _annotate_span(in_res, None)
                    raise GuardrailViolation(in_res)
                return after(fn(*args, **kwargs), in_res)
            return wrapper

        return decorate(func) if func is not None else decorate


def _annotate_span(in_res: Optional[GuardResult], out_res: Optional[GuardResult]) -> None:
    """Attach violation kinds to the current trace span, if one is open."""
    try:
        from packages.tracing.tracer import current_span
    except Exception:
        return
    span = current_span()
    if span is None:
        return
    vs = [v.to_dict() for r in (in_res, out_res) if r for v in r.violations]
    blocked = any(r is not None and not r.allowed for r in (in_res, out_res))
    if vs or blocked:
        span.metadata["guardrails"] = {"violations": vs, "blocked": blocked}
