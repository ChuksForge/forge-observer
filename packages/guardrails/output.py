"""
packages/guardrails/output.py

Output validation: structured-output schema enforcement and content policy.

The schema validator implements the common JSON Schema subset needed for LLM structured
outputs (type, properties, required, additionalProperties, items, enum, min/max, length,
pattern, min/maxItems). It is intentionally small and dependency-free; anything outside
this subset (oneOf, $ref, format, ...) is ignored rather than rejected.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)


def parse_json_output(text: str) -> tuple[Any, Optional[str]]:
    """Parse JSON from model output, tolerating a ```json fence or surrounding prose."""
    candidates = [text.strip()]
    m = _FENCE.search(text)
    if m:
        candidates.insert(0, m.group(1).strip())
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = text.find(opener), text.rfind(closer)
        if 0 <= i < j:
            candidates.append(text[i:j + 1])
    last = "no JSON found"
    for c in candidates:
        try:
            return json.loads(c), None
        except json.JSONDecodeError as exc:
            last = f"invalid JSON: {exc.msg} (line {exc.lineno})"
    return None, last


_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
}


def validate_schema(value: Any, schema: dict, path: str = "$") -> list[str]:
    """Return a list of human-readable violations (empty list means valid)."""
    errs: list[str] = []
    t = schema.get("type")
    if t is not None:
        allowed = t if isinstance(t, list) else [t]
        if not any(_TYPES.get(x, lambda v: True)(value) for x in allowed):
            return [f"{path}: expected {'/'.join(allowed)}, got {type(value).__name__}"]
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{path}: must be one of {schema['enum']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errs.append(f"{path}: {value} < minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errs.append(f"{path}: {value} > maximum {schema['maximum']}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errs.append(f"{path}: shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errs.append(f"{path}: longer than maxLength {schema['maxLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errs.append(f"{path}: does not match pattern {schema['pattern']!r}")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in value:
                errs.append(f"{path}: missing required property {req!r}")
        if schema.get("additionalProperties") is False:
            for extra in value.keys() - props.keys():
                errs.append(f"{path}: unexpected property {extra!r}")
        for k, sub in props.items():
            if k in value:
                errs.extend(validate_schema(value[k], sub, f"{path}.{k}"))
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errs.append(f"{path}: fewer than minItems {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errs.append(f"{path}: more than maxItems {schema['maxItems']}")
        if "items" in schema:
            for i, item in enumerate(value):
                errs.extend(validate_schema(item, schema["items"], f"{path}[{i}]"))
    return errs


@dataclass
class ContentPolicy:
    """Blocklist policy: case-insensitive terms and regexes, plus a length cap."""
    blocked_terms: list[str] = field(default_factory=list)
    blocked_patterns: list[str] = field(default_factory=list)
    max_chars: Optional[int] = None

    def check(self, text: str) -> list[str]:
        """Violation names (never the matched text)."""
        out: list[str] = []
        low = text.lower()
        for term in self.blocked_terms:
            if term.lower() in low:
                out.append(f"blocked_term:{term}")
        for pat in self.blocked_patterns:
            if re.search(pat, text, re.I):
                out.append(f"blocked_pattern:{pat}")
        if self.max_chars is not None and len(text) > self.max_chars:
            out.append(f"too_long:{len(text)}>{self.max_chars}")
        return out
