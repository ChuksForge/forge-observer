"""tests/versioning/test_registry.py: content hashing, ids, variables, name validation."""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.versioning.registry import (
    PromptNameError, content_hash, extract_variables, normalize_content,
    validate_name, validate_version_label, version_id,
)


def test_hash_ignores_line_endings_and_trailing_whitespace():
    assert content_hash("a\nb") == content_hash("a\r\nb\r\n") == content_hash("a\nb  \n\n")


def test_hash_is_sensitive_to_case_and_inner_whitespace():
    assert content_hash("Be brief") != content_hash("be brief")
    assert content_hash("Be  brief") != content_hash("Be brief")


def test_normalize_keeps_leading_whitespace():
    assert normalize_content("  indented\r\n") == "  indented"


def test_version_id_is_deterministic_and_scoped():
    h = content_hash("hello")
    assert version_id("p", "n", h) == version_id("p", "n", h)
    assert version_id("p", "n", h) != version_id("q", "n", h)
    assert version_id("p", "n", h) != version_id("p", "m", h)
    assert version_id("p", "n", h) != version_id("p", "n", content_hash("other"))


def test_extract_variables_all_styles_in_order_without_duplicates():
    text = "Hi {{ user }}, about {topic}: ${price} and again {{user}} {topic}"
    assert extract_variables(text) == ["user", "topic", "price"]


def test_json_examples_are_not_variables():
    assert extract_variables('Return {"a": 1, "b": [1,2]} for {name}') == ["name"]


def test_double_brace_is_not_also_counted_as_single():
    assert extract_variables("{{x}}") == ["x"]


@pytest.mark.parametrize("name", ["support-bot", "a", "rag.answer:v2", "A_b-c.1"])
def test_valid_names(name):
    assert validate_name(name) == name


@pytest.mark.parametrize("name", ["", " ", "-lead", "has space", "a/b", "x" * 257, None])
def test_invalid_names(name):
    with pytest.raises(PromptNameError):
        validate_name(name)


def test_version_labels():
    assert validate_version_label("2.3") == "2.3"
    assert validate_version_label("v1-rc.1+build") == "v1-rc.1+build"
    with pytest.raises(PromptNameError):
        validate_version_label("bad label")
