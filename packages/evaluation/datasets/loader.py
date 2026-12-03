"""
packages/evaluation/datasets/loader.py

Evaluation dataset loader. Sources: local JSONL file, inline list of dicts
(eval_suites.config["cases"]).

JSONL case format: {"id", "prompt", "expected_output"?, "tags"?, "difficulty"?,
"system_prompt"?, "metadata"?}. Required: id, prompt. Duplicate ids: first wins.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger("forge.evaluation.datasets.loader")

MAX_CASES = int(os.getenv("FORGE_EVAL_MAX_CASES", "10000"))


@dataclass
class EvalCase:
    id: str
    prompt: str
    expected_output: Optional[str] = None
    tags: list[str] = field(default_factory=list)
    difficulty: str = "medium"
    system_prompt: Optional[str] = None
    metadata: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "prompt": self.prompt,
            "expected_output": self.expected_output, "tags": self.tags,
            "difficulty": self.difficulty, "system_prompt": self.system_prompt,
            "metadata": self.metadata,
        }


@dataclass
class EvalDataset:
    name: str
    cases: list[EvalCase]
    source: str
    total: int = 0

    def __post_init__(self):
        self.total = len(self.cases)

    def filter_by_tags(self, tags: list[str]) -> "EvalDataset":
        if not tags:
            return self
        kept = [c for c in self.cases if any(t in c.tags for t in tags)]
        return EvalDataset(name=self.name, cases=kept, source=self.source)

    def filter_by_difficulty(self, difficulty: str) -> "EvalDataset":
        kept = [c for c in self.cases if c.difficulty == difficulty]
        return EvalDataset(name=self.name, cases=kept, source=self.source)


def load_from_file(path: str | Path) -> EvalDataset:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Dataset file not found: {path}")

    cases: list[EvalCase] = []
    seen: set[str] = set()
    errors: list[str] = []

    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as e:
                errors.append(f"Line {n}: JSON parse error: {e}")
                continue

            case_id, prompt = obj.get("id"), obj.get("prompt")
            if not case_id:
                errors.append(f"Line {n}: missing 'id'")
                continue
            if not prompt:
                errors.append(f"Line {n}: missing 'prompt' (id={case_id!r})")
                continue
            if case_id in seen:
                logger.warning("Duplicate case id %r at line %d, skipping", case_id, n)
                continue

            seen.add(case_id)
            cases.append(EvalCase(
                id=str(case_id), prompt=str(prompt),
                expected_output=obj.get("expected_output"),
                tags=obj.get("tags", []),
                difficulty=obj.get("difficulty", "medium"),
                system_prompt=obj.get("system_prompt"),
                metadata=obj.get("metadata", {}),
            ))
            if len(cases) >= MAX_CASES:
                logger.warning("Dataset truncated at %d cases", MAX_CASES)
                break

    if errors:
        logger.warning("Dataset loaded with %d parse errors: %s", len(errors), errors[:5])
    if not cases:
        raise ValueError(f"No valid cases found in {path}. Errors: {errors[:3]}")

    return EvalDataset(name=path.stem, cases=cases, source=f"file:{path}")


def load_from_list(cases_data: list[dict], name: str = "inline") -> EvalDataset:
    cases: list[EvalCase] = []
    for i, obj in enumerate(cases_data):
        prompt = obj.get("prompt", "")
        if not prompt:
            continue
        cases.append(EvalCase(
            id=str(obj.get("id", f"case_{i:04d}")), prompt=str(prompt),
            expected_output=obj.get("expected_output"),
            tags=obj.get("tags", []),
            difficulty=obj.get("difficulty", "medium"),
            system_prompt=obj.get("system_prompt"),
            metadata=obj.get("metadata", {}),
        ))
    if not cases:
        raise ValueError(f"No valid cases in inline dataset '{name}'")
    return EvalDataset(name=name, cases=cases, source="inline")


def load_dataset(source: str, inline_cases: Optional[list[dict]] = None) -> EvalDataset:
    """Resolve 'inline' | 'file:/path' | bare path to an EvalDataset."""
    if source == "inline" or source.startswith("inline:"):
        if not inline_cases:
            raise ValueError("inline_cases required when source='inline'")
        return load_from_list(inline_cases, name="inline")
    if source.startswith("file:"):
        return load_from_file(source.removeprefix("file:"))
    return load_from_file(source)
