"""
packages/evaluation/metrics/relevance.py

Relevance metric: does the response address what was asked?

Score = coverage of the prompt's key terms in the response, scaled by a length
factor, with a 0.1 floor for any non-empty response. Coverage (not F1) is used on
purpose: F1 against the response's keywords penalises long, detailed answers, which
is the opposite of what a relevance check should do. Very short responses are
penalised by the length factor so echoing the prompt does not score well.

Pure Python, no LLM call, so it adds no eval cost.
Pass threshold: FORGE_EVAL_RELEVANCE_THRESHOLD (default 0.6)
"""

from __future__ import annotations

import os
import re
import time

DEFAULT_PASS_THRESHOLD = float(os.getenv("FORGE_EVAL_RELEVANCE_THRESHOLD", "0.6"))

STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for",
    "of", "with", "by", "from", "is", "are", "was", "were", "be", "been",
    "being", "have", "has", "had", "do", "does", "did", "will", "would",
    "could", "should", "may", "might", "this", "that", "it", "its",
    "what", "how", "why", "when", "where", "which", "who", "i", "you",
    "he", "she", "we", "they", "my", "your", "can", "please", "explain",
    "describe", "tell", "me", "about", "give", "provide", "list",
}


def _content_words(text: str) -> set[str]:
    """All informative words (3+ letters, not stopwords) in the text."""
    return {w for w in re.findall(r"\b[a-z]{3,}\b", text.lower()) if w not in STOPWORDS}


def _length_factor(response: str) -> float:
    n = len(response.split())
    if n < 5:
        return 0.3
    if n < 15:
        return 0.6
    if n < 30:
        return 0.85
    return 1.0


def score_relevance(prompt: str, actual_response: str) -> dict:
    """Score relevance of actual_response to prompt. Pure function."""
    t = time.perf_counter()

    if not actual_response or not actual_response.strip():
        return {"score": 0.0, "passed": False, "reasoning": "Empty response",
                "prompt_keywords": [], "covered_keywords": [],
                "latency_ms": 0, "error": "Empty response"}

    prompt_kw = _content_words(prompt)
    covered = prompt_kw & _content_words(actual_response)
    coverage = len(covered) / len(prompt_kw) if prompt_kw else 1.0

    score = min(1.0, coverage * _length_factor(actual_response) + 0.1)

    if score >= 0.85:
        reasoning = "Response directly addresses the prompt with strong keyword coverage."
    elif score >= 0.6:
        reasoning = "Response is largely on-topic with adequate coverage."
    elif score >= 0.4:
        reasoning = "Response partially addresses the prompt but misses key topics."
    else:
        reasoning = "Response appears off-topic or too brief to be relevant."

    return {
        "score": round(score, 4),
        "passed": score >= DEFAULT_PASS_THRESHOLD,
        "reasoning": reasoning,
        "prompt_keywords": sorted(prompt_kw),
        "covered_keywords": sorted(covered),
        "latency_ms": int((time.perf_counter() - t) * 1000),
        "error": None,
    }
