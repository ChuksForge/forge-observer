"""tests/versioning/test_diff.py: semantic prompt diff."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from packages.versioning.diff import diff_prompts

BASE = """You are a support assistant.
- Always cite the policy document.
- Keep answers under 100 words.
Answer in {language}."""


def kinds(d):
    return [c["type"] for c in d["changes"]]


def test_identical():
    d = diff_prompts(BASE, BASE + "\n\n")
    assert d["identical"] and d["change_kind"] == "identical" and d["similarity"] == 1.0
    assert d["changes"] == []


def test_cosmetic_only_changes_are_not_substantive():
    d = diff_prompts("Be concise.  Cite sources.", "be concise. cite sources")
    assert d["change_kind"] == "cosmetic"
    assert d["stats"]["modified"] == d["stats"]["added"] == d["stats"]["removed"] == 0


def test_reordered_bullets_are_moves_not_rewrites():
    a = "Intro line.\n- Alpha rule applies here.\n- Beta rule applies here.\n- Gamma rule applies here."
    b = "Intro line.\n- Gamma rule applies here.\n- Alpha rule applies here.\n- Beta rule applies here."
    d = diff_prompts(a, b)
    assert d["stats"]["added"] == d["stats"]["removed"] == d["stats"]["modified"] == 0
    assert d["stats"]["moved"] >= 1
    assert d["change_kind"] == "reordered"


def test_reworded_unit_is_modified_with_word_diff_and_softening_signal():
    new = BASE.replace("Always cite", "You may cite")
    d = diff_prompts(BASE, new)
    mod = [c for c in d["changes"] if c["type"] == "modified"]
    assert len(mod) == 1 and "Always" in mod[0]["old"] and "may" in mod[0]["new"]
    assert mod[0]["word_diff"][0]["old"] == "Always"
    assert any(s["kind"] == "instruction_softened" for s in d["signals"])


def test_strengthening_signal():
    d = diff_prompts("You may refuse unsafe requests.", "You must refuse unsafe requests.")
    assert any(s["kind"] == "instruction_strengthened" for s in d["signals"])


def test_negation_and_number_signals():
    d = diff_prompts("Keep answers under 100 words.", "Do not keep answers under 150 words.")
    sig = {s["kind"] for s in d["signals"]}
    assert "negation_changed" in sig and "numbers_changed" in sig


def test_added_and_removed_units():
    d = diff_prompts("Rule one stays.\nRule two goes away entirely.",
                     "Rule one stays.\nA completely different brand new requirement.")
    assert "removed" in kinds(d) and "added" in kinds(d)


def test_variable_changes_reported():
    d = diff_prompts("Answer in {language}.", "Answer in {language} for {audience}.")
    assert d["variables"] == {"added": ["audience"], "removed": []}
    assert any(s == {"kind": "variable_added", "variable": "audience"} for s in d["signals"])


def test_similarity_orders_with_size_of_change():
    small = diff_prompts(BASE, BASE.replace("100", "120"))
    large = diff_prompts(BASE, "Completely unrelated text about cooking pasta.\nBoil water.")
    assert 0.9 <= small["similarity"] < 1.0
    assert large["similarity"] < 0.3 and large["change_kind"] == "major"


def test_embedding_pairing_hook_pairs_paraphrases():
    old = "Respond politely to every customer."
    new = "Always be courteous when replying to buyers."
    lexical = diff_prompts(old, new)
    assert kinds(lexical) == ["removed", "added"]          # little word overlap

    vecs = {old: [1.0, 0.0], new: [0.95, 0.31]}            # near-parallel vectors
    d = diff_prompts(old, new, embed_fn=lambda texts: [vecs[t] for t in texts])
    assert kinds(d) == ["modified"]


def test_long_paragraph_is_split_into_sentences():
    a = ("First sentence is about tone and style. Second sentence is about citing sources "
         "carefully. Third sentence is about refusing unsafe requests politely.")
    b = a.replace("citing sources carefully", "citing every source")
    d = diff_prompts(a, b)
    assert d["stats"]["modified"] == 1 and d["stats"]["unchanged"] == 2


def test_unified_diff_present_for_changes():
    d = diff_prompts("a\nb", "a\nc")
    assert "-b" in d["unified"] and "+c" in d["unified"]
