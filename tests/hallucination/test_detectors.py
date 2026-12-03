"""
tests/hallucination/test_detectors.py

Full test suite for hallucination detection.

All LLM API calls are mocked — no real Anthropic calls, no network.
Tests cover:
  - Scoring data structures and aggregation math
  - LLM judge: JSON parsing strategies, response handling
  - Self-consistency: cosine similarity, score mapping, creative task skip
  - Retrieval check: faithfulness scoring, sentence analysis
  - Pipeline: concurrent detector orchestration, DB write mocking
  - Severity classification

Run: pytest tests/hallucination/test_detectors.py -v
"""

from __future__ import annotations

import asyncio
import json
import sys
import os
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))


# ── Severity classification ───────────────────────────────────────────────────

class TestSeverityClassification:

    def test_low_severity(self):
        from packages.hallucination.scoring import classify_severity, Severity
        assert classify_severity(0.0)  == Severity.LOW
        assert classify_severity(0.15) == Severity.LOW
        assert classify_severity(0.29) == Severity.LOW

    def test_medium_severity(self):
        from packages.hallucination.scoring import classify_severity, Severity
        assert classify_severity(0.30) == Severity.MEDIUM
        assert classify_severity(0.45) == Severity.MEDIUM
        assert classify_severity(0.59) == Severity.MEDIUM

    def test_high_severity(self):
        from packages.hallucination.scoring import classify_severity, Severity
        assert classify_severity(0.60) == Severity.HIGH
        assert classify_severity(0.70) == Severity.HIGH
        assert classify_severity(0.79) == Severity.HIGH

    def test_critical_severity(self):
        from packages.hallucination.scoring import classify_severity, Severity
        assert classify_severity(0.80) == Severity.CRITICAL
        assert classify_severity(0.95) == Severity.CRITICAL
        assert classify_severity(1.00) == Severity.CRITICAL

    def test_score_clamped_above_one(self):
        from packages.hallucination.scoring import classify_severity, Severity
        assert classify_severity(1.5) == Severity.CRITICAL

    def test_score_clamped_below_zero(self):
        from packages.hallucination.scoring import classify_severity, Severity
        assert classify_severity(-0.1) == Severity.LOW


# ── DetectorResult ────────────────────────────────────────────────────────────

class TestDetectorResult:

    def test_score_clamped(self):
        from packages.hallucination.scoring import DetectorResult
        r = DetectorResult(detector="test", score=1.5)
        assert r.score == 1.0
        r2 = DetectorResult(detector="test", score=-0.3)
        assert r2.score == 0.0

    def test_confidence_clamped(self):
        from packages.hallucination.scoring import DetectorResult
        r = DetectorResult(detector="test", confidence=2.0)
        assert r.confidence == 1.0

    def test_skipped_default_false(self):
        from packages.hallucination.scoring import DetectorResult
        r = DetectorResult(detector="test")
        assert r.skipped is False
        assert r.score == 0.0

    def test_flagged_claims_default_empty_list(self):
        from packages.hallucination.scoring import DetectorResult
        r = DetectorResult(detector="test")
        assert r.flagged_claims == []
        r.flagged_claims.append("claim")
        r2 = DetectorResult(detector="test2")
        assert r2.flagged_claims == []    # no shared mutable default


# ── Aggregation math ──────────────────────────────────────────────────────────

class TestAggregation:

    def test_single_detector_result(self):
        from packages.hallucination.scoring import aggregate_detector_results, DetectorResult
        results = [DetectorResult(detector="llm_judge", score=0.7, confidence=1.0)]
        hs = aggregate_detector_results("span_1", results)
        assert abs(hs.score - 0.7) < 1e-6
        assert hs.detectors_run == 1

    def test_all_skipped_returns_zero(self):
        from packages.hallucination.scoring import aggregate_detector_results, DetectorResult
        results = [
            DetectorResult(detector="llm_judge",        skipped=True, skip_reason="no key"),
            DetectorResult(detector="self_consistency",  skipped=True, skip_reason="disabled"),
            DetectorResult(detector="retrieval_check",   skipped=True, skip_reason="no chunks"),
        ]
        hs = aggregate_detector_results("span_2", results)
        assert hs.score == 0.0
        assert hs.detectors_run == 0
        assert "No detectors ran" in hs.reasoning

    def test_weighted_average_with_two_detectors(self):
        from packages.hallucination.scoring import aggregate_detector_results, DetectorResult
        # llm_judge weight=0.60, retrieval_check weight=0.15
        # Both confidence=1.0
        # weighted sum = 0.60*0.8 + 0.15*0.4 = 0.48 + 0.06 = 0.54
        # total weight = 0.60 + 0.15 = 0.75
        # final = 0.54 / 0.75 = 0.72
        results = [
            DetectorResult(detector="llm_judge",      score=0.8, confidence=1.0),
            DetectorResult(detector="retrieval_check", score=0.4, confidence=1.0),
        ]
        hs = aggregate_detector_results("span_3", results)
        assert abs(hs.score - 0.72) < 0.01

    def test_confidence_weights_score(self):
        from packages.hallucination.scoring import aggregate_detector_results, DetectorResult
        # Low-confidence detector should contribute less
        results = [
            DetectorResult(detector="llm_judge",     score=0.8, confidence=1.0),
            DetectorResult(detector="llm_judge_low", score=0.0, confidence=0.1),
        ]
        hs = aggregate_detector_results("span_4", results, weights={"llm_judge": 1.0, "llm_judge_low": 1.0})
        # High confidence detector dominates: score should be closer to 0.8
        assert hs.score > 0.6

    def test_flagged_claims_deduplicated(self):
        from packages.hallucination.scoring import aggregate_detector_results, DetectorResult
        results = [
            DetectorResult(detector="llm_judge",      score=0.5, flagged_claims=["claim A", "claim B"]),
            DetectorResult(detector="retrieval_check", score=0.5, flagged_claims=["claim B", "claim C"]),
        ]
        hs = aggregate_detector_results("span_5", results)
        # "claim B" should appear only once
        assert hs.flagged_claims.count("claim B") == 1
        assert len(hs.flagged_claims) == 3

    def test_to_dict_shape(self):
        from packages.hallucination.scoring import aggregate_detector_results, DetectorResult, HallucinationScore
        results = [DetectorResult(detector="llm_judge", score=0.4)]
        hs = aggregate_detector_results("span_6", results)
        d = hs.to_dict()
        required = {"span_id", "score", "severity", "reasoning", "flagged_claims",
                    "detector_scores", "detectors_run", "total_latency_ms", "error"}
        assert required.issubset(d.keys())
        assert isinstance(d["score"], float)
        assert isinstance(d["flagged_claims"], list)


# ── LLM Judge ────────────────────────────────────────────────────────────────

class TestLLMJudge:

    def _make_judge(self, api_key="test_key"):
        from packages.hallucination.detectors.llm_judge import LLMJudgeDetector
        return LLMJudgeDetector(api_key=api_key)

    @pytest.mark.asyncio
    async def test_skips_when_no_api_key(self):
        from packages.hallucination.detectors.llm_judge import LLMJudgeDetector
        judge = LLMJudgeDetector(api_key="")
        result = await judge.run("span_1", "prompt", "response")
        assert result.skipped is True
        assert "API" in result.skip_reason or "api_key" in result.skip_reason.lower() or "ANTHROPIC" in result.skip_reason

    @pytest.mark.asyncio
    async def test_skips_empty_response(self):
        judge = self._make_judge()
        result = await judge.run("span_1", "prompt", "")
        assert result.skipped is True
        assert "Empty" in result.skip_reason

    @pytest.mark.asyncio
    async def test_successful_score(self):
        judge = self._make_judge()
        mock_json = json.dumps({
            "score": 0.3,
            "reasoning": "Minor imprecision detected",
            "flagged_claims": ["The capital of Australia is Sydney"],
            "confidence": 0.9,
        })
        with patch.object(judge, "_call_judge", AsyncMock(return_value=mock_json)):
            result = await judge.run("span_1", "What is the capital?", "The capital is Sydney.")
        assert result.skipped is False
        assert abs(result.score - 0.3) < 1e-6
        assert result.confidence == 0.9
        assert len(result.flagged_claims) == 1

    @pytest.mark.asyncio
    async def test_handles_api_timeout(self):
        judge = self._make_judge()
        with patch.object(judge, "_call_judge", AsyncMock(side_effect=TimeoutError())):
            result = await judge.run("span_1", "prompt", "response")
        assert result.skipped is True
        assert "timeout" in result.skip_reason.lower()

    @pytest.mark.asyncio
    async def test_api_error_is_skipped_not_scored(self):
        judge = self._make_judge()
        with patch.object(judge, "_call_judge", AsyncMock(side_effect=Exception("Connection refused"))):
            result = await judge.run("span_1", "prompt", "response")
        # A failed judge call must not produce a fabricated score
        assert result.skipped is True
        assert "Connection refused" in result.skip_reason

    def test_parse_valid_json(self):
        judge = self._make_judge()
        raw = '{"score": 0.7, "reasoning": "test", "flagged_claims": [], "confidence": 0.8}'
        parsed = judge._parse_judge_response(raw)
        assert parsed["score"] == 0.7

    def test_parse_json_with_preamble(self):
        judge = self._make_judge()
        raw = 'Sure! Here is my assessment: {"score": 0.5, "reasoning": "ok", "flagged_claims": [], "confidence": 0.9}'
        parsed = judge._parse_judge_response(raw)
        assert parsed["score"] == 0.5

    def test_parse_extracts_score_from_malformed(self):
        judge = self._make_judge()
        raw = 'Based on my analysis, "score": 0.65 seems right here'
        parsed = judge._parse_judge_response(raw)
        assert abs(parsed["score"] - 0.65) < 1e-6
        assert parsed["confidence"] == 0.3

    def test_parse_returns_uncertain_on_garbage(self):
        judge = self._make_judge()
        parsed = judge._parse_judge_response("completely unparseable garbage @@##")
        assert parsed["score"] is None


# ── Self-consistency ──────────────────────────────────────────────────────────

class TestSelfConsistency:

    def test_variance_to_score_mapping(self):
        from packages.hallucination.detectors.self_consistency import _variance_to_score
        assert _variance_to_score(0.97) == 0.05
        assert _variance_to_score(0.90) == 0.20
        assert _variance_to_score(0.77) == 0.45
        assert _variance_to_score(0.60) == 0.65
        assert _variance_to_score(0.40) == 0.85

    def test_cosine_similarity_identical_vectors(self):
        from packages.hallucination.detectors.self_consistency import _cosine_similarity
        v = [1.0, 0.0, 1.0, 0.0]
        assert abs(_cosine_similarity(v, v) - 1.0) < 1e-9

    def test_cosine_similarity_orthogonal(self):
        from packages.hallucination.detectors.self_consistency import _cosine_similarity
        a = [1.0, 0.0]
        b = [0.0, 1.0]
        assert abs(_cosine_similarity(a, b)) < 1e-9

    def test_cosine_similarity_zero_vector(self):
        from packages.hallucination.detectors.self_consistency import _cosine_similarity
        assert _cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0

    def test_creative_task_detection(self):
        from packages.hallucination.detectors.self_consistency import _is_creative_task
        assert _is_creative_task("write a poem about the ocean") is True
        assert _is_creative_task("brainstorm marketing ideas")    is True
        assert _is_creative_task("What is the capital of France?") is False
        assert _is_creative_task("Explain quantum entanglement")   is False

    @pytest.mark.asyncio
    async def test_skips_when_disabled(self):
        from packages.hallucination.detectors.self_consistency import SelfConsistencyDetector
        detector = SelfConsistencyDetector(api_key="test")
        with patch("packages.hallucination.detectors.self_consistency.ENABLED", False):
            result = await detector.run("span_1", "prompt", "response")
        assert result.skipped is True

    @pytest.mark.asyncio
    async def test_skips_creative_task(self):
        from packages.hallucination.detectors.self_consistency import SelfConsistencyDetector
        import packages.hallucination.detectors.self_consistency as sc_mod
        detector = SelfConsistencyDetector(api_key="test")
        with patch.object(sc_mod, "ENABLED", True):
            result = await detector.run("span_1", "write a poem about spring", "Flowers bloom...")
        assert result.skipped is True
        assert "Creative" in result.skip_reason or "creative" in result.skip_reason

    @pytest.mark.asyncio
    async def test_embed_returns_normalized_vector(self):
        from packages.hallucination.detectors.self_consistency import SelfConsistencyDetector
        import math
        detector = SelfConsistencyDetector(api_key="test")
        vec = await detector._embed("hello world this is a test sentence")
        mag = math.sqrt(sum(x * x for x in vec))
        assert abs(mag - 1.0) < 0.01   # L2 normalized


# ── Retrieval check ───────────────────────────────────────────────────────────

class TestRetrievalCheck:

    def test_fully_grounded_response(self):
        from packages.hallucination.detectors.retrieval_check import check_faithfulness
        chunks = [
            "The Eiffel Tower is located in Paris, France. It was built in 1889.",
            "The tower stands 330 meters tall and is made of iron."
        ]
        response = "The Eiffel Tower is located in Paris France. It was built in 1889 and stands tall."
        score, unsupported, reasoning = check_faithfulness(response, chunks)
        assert score < 0.3   # mostly grounded
        assert "Checked" in reasoning

    def test_fully_hallucinated_response(self):
        from packages.hallucination.detectors.retrieval_check import check_faithfulness
        chunks = ["The meeting is scheduled for Tuesday at 3pm in Conference Room B."]
        response = "The quarterly results showed 45% revenue growth. CEO announced layoffs affecting 2000 employees."
        score, unsupported, reasoning = check_faithfulness(response, chunks)
        assert score > 0.5   # mostly unsupported

    def test_empty_chunks_returns_zero(self):
        from packages.hallucination.detectors.retrieval_check import check_faithfulness
        # Either "no substantive sentences" or "no retrieved chunks" is valid —
        # both correctly return score=0 and indicate nothing to check
        score, _, reasoning = check_faithfulness("some response", [])
        assert score == 0.0
        assert "No retrieved chunks" in reasoning or "no substantive" in reasoning.lower()

    def test_empty_response_returns_zero(self):
        from packages.hallucination.detectors.retrieval_check import check_faithfulness
        score, _, _ = check_faithfulness("", ["some chunk"])
        assert score == 0.0

    def test_tokenizer_removes_stopwords(self):
        from packages.hallucination.detectors.retrieval_check import _tokenize
        tokens = _tokenize("The quick brown fox jumped over the lazy dog")
        assert "the" not in tokens
        assert "fox" in tokens
        assert "quick" in tokens

    def test_sentence_splitter(self):
        from packages.hallucination.detectors.retrieval_check import _split_sentences
        text = "Paris is the capital of France. The Eiffel Tower is there. It was built in 1889."
        sentences = _split_sentences(text)
        assert len(sentences) == 3

    def test_short_sentences_filtered(self):
        from packages.hallucination.detectors.retrieval_check import _split_sentences
        text = "Yes. No. The weather in Paris is warm in the summer."
        sentences = _split_sentences(text)
        # "Yes." and "No." should be filtered (< 5 words)
        assert all(len(s.split()) >= 5 for s in sentences)

    @pytest.mark.asyncio
    async def test_skips_without_chunks_in_metadata(self):
        from packages.hallucination.detectors.retrieval_check import RetrievalCheckDetector
        detector = RetrievalCheckDetector()
        result = await detector.run("span_1", "prompt", "response", metadata={})
        assert result.skipped is True
        assert "retrieved_chunks" in result.skip_reason

    @pytest.mark.asyncio
    async def test_runs_with_chunks_in_metadata(self):
        from packages.hallucination.detectors.retrieval_check import RetrievalCheckDetector
        detector = RetrievalCheckDetector()
        meta = {"retrieved_chunks": ["The capital of France is Paris."]}
        result = await detector.run(
            "span_1", "What is the capital?",
            "The capital of France is Paris. It is a beautiful city.",
            metadata=meta,
        )
        assert result.skipped is False
        assert 0.0 <= result.score <= 1.0
        assert result.confidence == 0.65

    @pytest.mark.asyncio
    async def test_handles_string_chunks(self):
        """chunks may be a string instead of list — should handle gracefully."""
        from packages.hallucination.detectors.retrieval_check import RetrievalCheckDetector
        detector = RetrievalCheckDetector()
        meta = {"retrieved_chunks": "The sky is blue."}
        result = await detector.run("span_1", "What color?", "The sky is blue.", metadata=meta)
        assert result.skipped is False


# ── Pipeline orchestration ────────────────────────────────────────────────────

class TestHallucinationPipeline:

    def _make_pipeline(self):
        from packages.hallucination.pipeline import HallucinationPipeline
        return HallucinationPipeline(
            anthropic_api_key="test_key",
            enable_self_consistency=False,
        )

    @pytest.mark.asyncio
    async def test_score_span_returns_hallucination_score(self):
        pipeline = self._make_pipeline()
        mock_result_json = json.dumps({
            "score": 0.25, "reasoning": "Mostly accurate",
            "flagged_claims": [], "confidence": 0.85,
        })
        with patch.object(pipeline.judge, "_call_judge", AsyncMock(return_value=mock_result_json)):
            hs = await pipeline.score_span(
                span_id="span_test",
                prompt="What is 2+2?",
                response="2+2 equals 4.",
            )
        assert hs.span_id == "span_test"
        assert 0.0 <= hs.score <= 1.0
        assert hs.detectors_run >= 1

    @pytest.mark.asyncio
    async def test_pipeline_never_raises(self):
        """Pipeline must never propagate exceptions — always return a score."""
        pipeline = self._make_pipeline()
        with patch.object(pipeline.judge, "run", AsyncMock(side_effect=RuntimeError("network failure"))):
            with patch.object(pipeline.retrieval_check, "run", AsyncMock(side_effect=RuntimeError("disk error"))):
                hs = await pipeline.score_span(
                    span_id="span_err",
                    prompt="test",
                    response="test response",
                )
        # Should return a score even when all detectors fail
        assert isinstance(hs.score, float)
        assert hs.span_id == "span_err"

    @pytest.mark.asyncio
    async def test_retrieval_check_activated_with_metadata(self):
        pipeline = self._make_pipeline()
        mock_judge_json = json.dumps({
            "score": 0.1, "reasoning": "Grounded", "flagged_claims": [], "confidence": 0.9,
        })
        with patch.object(pipeline.judge, "_call_judge", AsyncMock(return_value=mock_judge_json)):
            hs = await pipeline.score_span(
                span_id="span_rag",
                prompt="What is in the document?",
                response="The document discusses LLM observability.",
                metadata={"retrieved_chunks": ["LLM observability is important for production AI."]},
            )
        # retrieval_check should have run (not skipped)
        assert "retrieval_check" in hs.detector_scores

    @pytest.mark.asyncio
    async def test_score_batch_handles_empty_pool(self):
        """score_batch with no unscored spans returns zeros immediately."""
        pipeline = self._make_pipeline()
        mock_pool = MagicMock()
        mock_conn = AsyncMock()
        mock_conn.fetch = AsyncMock(return_value=[])
        mock_pool.acquire = MagicMock(return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_conn),
            __aexit__=AsyncMock(return_value=None),
        ))
        result = await pipeline.score_batch(mock_pool, batch_size=10)
        assert result["scored"] == 0
