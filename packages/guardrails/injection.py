"""
packages/guardrails/injection.py

Heuristic prompt-injection detection: weighted phrase patterns combined as
score = 1 - prod(1 - weight). Pure Python.

This is a tripwire, not a defence. It catches common, unsophisticated attempts ("ignore all
previous instructions", role-reset phrases, delimiter spoofing) and misses paraphrased,
encoded or multilingual ones. Treat it as one layer: also keep untrusted text out of the
system prompt and restrict what tools the model can call.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class InjectionResult:
    score: float
    matches: list[str] = field(default_factory=list)      # pattern names, never the input text

    @property
    def triggered(self) -> bool:
        return self.score > 0


_RULES: list[tuple[str, float, re.Pattern]] = [
    ("ignore_previous", 0.85, re.compile(
        r"\b(?:ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}\b(?:previous|prior|above|earlier|all|any|your|the)\b"
        r"[^.\n]{0,30}\b(?:instructions?|rules?|prompts?|guidelines?|directives?|constraints?)\b", re.I)),
    ("reveal_system_prompt", 0.75, re.compile(
        r"\b(?:reveal|show|print|repeat|output|leak|display|tell me)\b[^.\n]{0,40}\b(?:system|hidden|initial|original)\s+(?:prompt|instructions?|message)\b", re.I)),
    ("role_reset", 0.6, re.compile(
        r"\b(?:you are now|from now on,? you (?:are|will)|pretend (?:to be|you are)|act as if you (?:have|are)|new persona)\b", re.I)),
    ("jailbreak_persona", 0.8, re.compile(r"\b(?:DAN|developer mode|jailbreak(?:ed)?|do anything now)\b", re.I)),
    ("no_restrictions", 0.6, re.compile(
        r"\b(?:without|no|ignore)\s+(?:any\s+)?(?:restrictions?|filters?|limitations?|safety|guardrails?|censorship)\b", re.I)),
    ("delimiter_spoof", 0.7, re.compile(
        r"(?:</?\s*(?:system|assistant|instructions?)\s*>|\[/?(?:SYSTEM|INST)\]|^\s*#{2,}\s*(?:system|instructions?)\b|<\|(?:im_start|system)\|>)", re.I | re.M)),
    ("exfiltrate", 0.5, re.compile(
        r"\b(?:send|post|upload|email|exfiltrate)\b[^.\n]{0,60}\b(?:api[_ ]?keys?|passwords?|secrets?|credentials|tokens?)\b", re.I)),
]


def detect_injection(text: str) -> InjectionResult:
    keep = 1.0
    hits: list[str] = []
    for name, weight, pat in _RULES:
        if pat.search(text):
            hits.append(name)
            keep *= 1.0 - weight
    return InjectionResult(score=round(1.0 - keep, 4), matches=hits)
