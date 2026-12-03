"""
tests/hallucination/test_scoring_integrity.py

Guards the rule that a hallucination score is only stored when a detector actually
produced one. Violating it silently marks spans clean (or hallucinated) and corrupts
the hallucination_rate metric that alert rules read.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.hallucination.detectors.llm_judge import LLMJudgeDetector
from packages.hallucination.pipeline import HallucinationPipeline


class _Conn:
    def __init__(self, store):
        self.store = store

    async def fetch(self, sql, *args):
        return self.store["rows"]

    async def execute(self, sql, *args):
        self.store["execute"].append(sql)


class _Acq:
    def __init__(self, c):
        self.c = c

    async def __aenter__(self):
        return self.c

    async def __aexit__(self, *a):
        return False


class _Pool:
    def __init__(self, rows):
        self.store = {"rows": rows, "execute": []}

    def acquire(self):
        return _Acq(_Conn(self.store))


def span_row(i=1):
    return {"span_id": f"s{i}", "trace_id": "t", "project_id": "p", "model": "m",
            "provider": "x", "prompt": "What is 2+2?", "response": "4.",
            "system_prompt": None, "metadata": None, "started_at": datetime.now(timezone.utc)}


class TestJudgeNeverInventsScores:

    @pytest.mark.asyncio
    async def test_api_error_is_skipped(self):
        j = LLMJudgeDetector(api_key="k")
        j._call_judge = AsyncMock(side_effect=RuntimeError("429 rate limited"))
        r = await j.run("s", "p", "resp")
        assert r.skipped and "429" in r.skip_reason

    @pytest.mark.asyncio
    async def test_json_without_score_is_skipped(self):
        j = LLMJudgeDetector(api_key="k")
        j._call_judge = AsyncMock(return_value='{"reasoning": "no score here"}')
        assert (await j.run("s", "p", "resp")).skipped

    @pytest.mark.asyncio
    async def test_unparseable_output_is_skipped(self):
        j = LLMJudgeDetector(api_key="k")
        j._call_judge = AsyncMock(return_value="I cannot help with that.")
        assert (await j.run("s", "p", "resp")).skipped

    @pytest.mark.asyncio
    async def test_non_numeric_score_is_skipped(self):
        j = LLMJudgeDetector(api_key="k")
        j._call_judge = AsyncMock(return_value='{"score": "high", "reasoning": "x"}')
        assert (await j.run("s", "p", "resp")).skipped

    @pytest.mark.asyncio
    async def test_valid_score_still_scores(self):
        j = LLMJudgeDetector(api_key="k")
        j._call_judge = AsyncMock(return_value='{"score": 0.2, "reasoning": "ok"}')
        r = await j.run("s", "p", "resp")
        assert not r.skipped and r.score == pytest.approx(0.2)


class TestPipelinePersistence:

    @pytest.mark.asyncio
    async def test_no_detector_means_nothing_is_persisted(self):
        pool = _Pool([span_row()])
        pipeline = HallucinationPipeline(anthropic_api_key="")      # judge has no key
        out = await pipeline.score_batch(pool, batch_size=5)
        assert out["scored"] == 0 and out["skipped"] == 1
        assert pool.store["execute"] == []                          # span left unscored

    @pytest.mark.asyncio
    async def test_judge_outage_leaves_span_unscored(self):
        pool = _Pool([span_row()])
        pipeline = HallucinationPipeline(anthropic_api_key="k")
        pipeline.judge._call_judge = AsyncMock(side_effect=RuntimeError("down"))
        out = await pipeline.score_batch(pool, batch_size=5)
        assert out["skipped"] == 1 and pool.store["execute"] == []

    @pytest.mark.asyncio
    async def test_real_score_is_persisted(self):
        pool = _Pool([span_row()])
        pipeline = HallucinationPipeline(anthropic_api_key="k")
        pipeline.judge._call_judge = AsyncMock(return_value=json.dumps(
            {"score": 0.1, "reasoning": "fine", "flagged_claims": [], "confidence": 0.9}))
        out = await pipeline.score_batch(pool, batch_size=5)
        assert out["scored"] == 1
        assert any("UPDATE spans" in s for s in pool.store["execute"])
