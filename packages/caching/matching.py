"""
packages/caching/matching.py

Rules that decide whether a cached response may answer a new prompt.

A semantic cache's failure mode is a confident wrong answer: "refund 500 naira" and
"refund 5000 naira" embed almost identically. So beyond similarity, a candidate must be
*compatible*: same numbers and same negation words. This cuts the most common wrong hits; it
does not make semantic caching safe for prompts where small wording changes matter. Keep the
threshold high and do not cache prompts that carry user-specific or time-sensitive facts.
"""

from __future__ import annotations

import hashlib
import re

_NUM = re.compile(r"\d+(?:[.,]\d+)*")
_NEG = re.compile(r"\b(?:not|no|never|without|cannot|can't|don't|doesn't|won't|isn't|aren't|except|unless)\b", re.I)


def normalize_prompt(text: str) -> str:
    return " ".join(text.split())


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def prompt_hash(prompt: str) -> str:
    return sha(normalize_prompt(prompt))


def scope_hash(system_prompt: str = "", namespace: str = "") -> str:
    """Entries only answer prompts with the same system prompt and namespace."""
    return sha(f"{normalize_prompt(system_prompt)}\x00{namespace}")


def numbers(text: str) -> list[str]:
    return sorted(n.replace(",", "") for n in _NUM.findall(text))


def negations(text: str) -> list[str]:
    return sorted(m.lower() for m in _NEG.findall(text))


def compatible(a: str, b: str) -> bool:
    """True if two prompts share the same numbers and the same negation words."""
    return numbers(a) == numbers(b) and negations(a) == negations(b)
