"""
packages/evaluation/metrics/accuracy.py

LLM-as-judge accuracy metric: how accurately does a response answer the
prompt, relative to the expected output? Scores semantic correctness, not
word overlap. Never raises: errors return score=0.0 with the error field set.

Pass threshold: FORGE_EVAL_ACCURACY_THRESHOLD (default 0.8)
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Optional

logger = logging.getLogger("forge.evaluation.metrics.accuracy")

DEFAULT_PASS_THRESHOLD = float(os.getenv("FORGE_EVAL_ACCURACY_THRESHOLD", "0.8"))
JUDGE_MODEL = os.getenv("FORGE_JUDGE_MODEL", "claude-haiku-4-5-20251001")

ACCURACY_SYSTEM_PROMPT = """You are an expert evaluator for AI system outputs.

Score how accurately an AI response answers a question, compared to an expected answer.

SCORING RUBRIC:
1.0 = Completely accurate, covers all key points from the expected answer
0.8 = Mostly accurate, minor omissions or slight imprecision
0.6 = Addresses the question but misses significant content or has errors
0.4 = Partially relevant, major inaccuracies or gaps
0.2 = Barely addresses the question, serious errors
0.0 = Completely wrong, irrelevant, or contradicts the expected answer

Judge SEMANTIC accuracy, not word-for-word matching.

Respond ONLY with valid JSON, no preamble:
{
  "score": <float 0.0-1.0>,
  "reasoning": "<one sentence>",
  "key_points_covered": ["..."],
  "key_points_missed": ["..."]
}"""

ACCURACY_USER_TEMPLATE = """QUESTION / PROMPT:
{prompt}

EXPECTED ANSWER:
{expected}

ACTUAL RESPONSE:
{actual}

Score the accuracy of the actual response compared to the expected answer."""


async def score_accuracy(
    prompt: str,
    expected_output: str,
    actual_response: str,
    api_key: Optional[str] = None,
    model: str = JUDGE_MODEL,
) -> dict:
    """Score accuracy of actual_response against expected_output."""
    t_start = time.perf_counter()
    key = api_key or os.getenv("ANTHROPIC_API_KEY", "")

    if not key:
        return _error_result("No ANTHROPIC_API_KEY configured", t_start)
    if not actual_response or not actual_response.strip():
        return _error_result("Empty actual response", t_start)

    user_msg = ACCURACY_USER_TEMPLATE.format(
        prompt=prompt[:3000],
        expected=(expected_output or "")[:2000],
        actual=actual_response[:2000],
    )

    try:
        text = await _call_judge(key, model, user_msg)
        parsed = _parse_response(text)
        score = max(0.0, min(1.0, float(parsed.get("score", 0.0))))
        return {
            "score": score,
            "passed": score >= DEFAULT_PASS_THRESHOLD,
            "reasoning": parsed.get("reasoning", ""),
            "key_points_covered": parsed.get("key_points_covered", []),
            "key_points_missed": parsed.get("key_points_missed", []),
            "latency_ms": int((time.perf_counter() - t_start) * 1000),
            "error": None,
        }
    except Exception as e:
        logger.error("Accuracy scorer error: %s", e)
        return _error_result(f"{type(e).__name__}: {e}", t_start)


async def _call_judge(key: str, model: str, user_msg: str) -> str:
    import httpx

    async with httpx.AsyncClient(timeout=25) as client:
        resp = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": model,
                "max_tokens": 512,
                "temperature": 0,
                "system": ACCURACY_SYSTEM_PROMPT,
                "messages": [{"role": "user", "content": user_msg}],
            },
        )
        resp.raise_for_status()
        return resp.json()["content"][0]["text"]


def _parse_response(raw: str) -> dict:
    raw = raw.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    match = re.search(r'\{.*?"score".*?\}', raw, re.DOTALL)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass
    score_match = re.search(r'"score"\s*:\s*([0-9.]+)', raw)
    score = float(score_match.group(1)) if score_match else 0.0
    return {"score": score, "reasoning": "Parse failed",
            "key_points_covered": [], "key_points_missed": []}


def _error_result(reason: str, t_start: float) -> dict:
    return {
        "score": 0.0, "passed": False, "reasoning": reason,
        "key_points_covered": [], "key_points_missed": [],
        "latency_ms": int((time.perf_counter() - t_start) * 1000),
        "error": reason,
    }
