"""
packages/versioning/diff.py

Semantic diff between two prompt versions.

A plain line diff reports a re-wrapped paragraph or a re-ordered bullet list as a wall of
changes and hides the edit that matters ("must" -> "may"). This diff works on *units*
(sentences and list items) and reports:

  unchanged   same unit
  cosmetic    same words, different case / punctuation / whitespace
  moved       same unit in a different position
  modified    a unit that was reworded (paired by similarity), with a word-level diff
  added / removed
  signals     higher-level findings: instruction strength changes (must -> may),
              negation flips, changed numbers, template variables added or removed

Similarity is lexical by default (pure Python, no model download). Pass `embed_fn`
(texts -> vectors) to pair reworded units by embedding cosine instead, e.g.
`load_default_embedder()` which uses sentence-transformers when
FORGE_VERSIONING_EMBEDDINGS=true and the package is installed.
"""

from __future__ import annotations

import difflib
import math
import os
import re
from typing import Callable, Optional

from .registry import extract_variables, normalize_content

EmbedFn = Callable[[list[str]], list[list[float]]]

PAIR_THRESHOLD = 0.45          # minimum similarity to call two units "the same unit, reworded"
MAX_CHANGES = 500

_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])")
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")
_WORD = re.compile(r"[A-Za-z0-9_']+|[^\sA-Za-z0-9_']")

STRONG = {"must", "never", "always", "required", "only", "shall", "strictly",
          "ensure", "critical", "mandatory", "prohibited", "forbidden"}
WEAK = {"may", "might", "try", "optionally", "consider", "prefer", "ideally",
        "could", "can", "possibly", "if", "possible"}
NEGATIONS = {"not", "no", "never", "don't", "dont", "cannot", "can't", "without", "avoid"}


# ── Units ─────────────────────────────────────────────────────────────────────

def _split_units(text: str) -> list[dict]:
    units: list[dict] = []
    for line_no, line in enumerate(normalize_content(text).split("\n"), start=1):
        if not line.strip():
            continue
        body = _BULLET.sub("", line).strip()
        parts = _SENT_SPLIT.split(body) if len(body) > 120 else [body]
        for part in parts:
            part = part.strip()
            if part:
                units.append({"text": part, "line": line_no, "key": _key(part)})
    return units


def _key(text: str) -> str:
    """Comparison key: lowercase, no punctuation, single spaces."""
    return " ".join(re.findall(r"[a-z0-9_']+", text.lower()))


def _words(text: str) -> list[str]:
    return _WORD.findall(text)


def _lexical_sim(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, _key(a).split(), _key(b).split(),
                                   autojunk=False).ratio()


def _cosine(u: list[float], v: list[float]) -> float:
    dot = sum(x * y for x, y in zip(u, v))
    nu, nv = math.sqrt(sum(x * x for x in u)), math.sqrt(sum(y * y for y in v))
    return dot / (nu * nv) if nu and nv else 0.0


def load_default_embedder() -> Optional[EmbedFn]:
    """sentence-transformers embedder if enabled and installed, else None."""
    if os.getenv("FORGE_VERSIONING_EMBEDDINGS", "false").lower() != "true":
        return None
    try:
        from sentence_transformers import SentenceTransformer
    except Exception:
        return None
    model = SentenceTransformer(os.getenv("FORGE_VERSIONING_MODEL", "all-MiniLM-L6-v2"))
    return lambda texts: model.encode(texts, normalize_embeddings=True).tolist()


# ── Pairing reworded units ────────────────────────────────────────────────────

def _pair_units(olds: list[dict], news: list[dict], embed_fn: Optional[EmbedFn]):
    """Greedy best-first pairing of removed and added units. Returns (pairs, left_o, left_n)."""
    if not olds or not news:
        return [], list(range(len(olds))), list(range(len(news)))

    if embed_fn:
        vecs = embed_fn([u["text"] for u in olds] + [u["text"] for u in news])
        ov, nv = vecs[:len(olds)], vecs[len(olds):]
        sim = lambda i, j: _cosine(ov[i], nv[j])           # noqa: E731
    else:
        sim = lambda i, j: _lexical_sim(olds[i]["text"], news[j]["text"])  # noqa: E731

    scored = sorted(((sim(i, j), i, j) for i in range(len(olds)) for j in range(len(news))),
                    reverse=True)
    used_o: set[int] = set()
    used_n: set[int] = set()
    pairs: list[tuple[int, int, float]] = []
    for s, i, j in scored:
        if s < PAIR_THRESHOLD:
            break
        if i in used_o or j in used_n:
            continue
        used_o.add(i)
        used_n.add(j)
        pairs.append((i, j, s))
    return (pairs,
            [i for i in range(len(olds)) if i not in used_o],
            [j for j in range(len(news)) if j not in used_n])


def _word_diff(old: str, new: str) -> list[dict]:
    a, b = _words(old), _words(new)
    ops = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        ops.append({"op": tag, "old": " ".join(a[i1:i2]), "new": " ".join(b[j1:j2])})
    return ops


# ── Signals ───────────────────────────────────────────────────────────────────

def _token_set(text: str) -> list[str]:
    return [w.lower() for w in re.findall(r"[A-Za-z']+", text)]


def _numbers(text: str) -> list[str]:
    return re.findall(r"\d+(?:\.\d+)?", text)


def _signals_for_pair(old: str, new: str) -> list[dict]:
    out: list[dict] = []
    ot, nt = _token_set(old), _token_set(new)
    o_strong, n_strong = sum(w in STRONG for w in ot), sum(w in STRONG for w in nt)
    o_weak, n_weak = sum(w in WEAK for w in ot), sum(w in WEAK for w in nt)
    if o_strong > n_strong and n_weak >= o_weak:
        out.append({"kind": "instruction_softened", "before": old, "after": new})
    elif n_strong > o_strong and o_weak >= n_weak:
        out.append({"kind": "instruction_strengthened", "before": old, "after": new})
    o_neg, n_neg = sum(w in NEGATIONS for w in ot), sum(w in NEGATIONS for w in nt)
    if o_neg != n_neg:
        out.append({"kind": "negation_changed", "before": old, "after": new})
    if _numbers(old) != _numbers(new):
        out.append({"kind": "numbers_changed", "before": _numbers(old), "after": _numbers(new),
                    "context": new})
    return out


# ── Public API ────────────────────────────────────────────────────────────────

def diff_prompts(old: str, new: str, embed_fn: Optional[EmbedFn] = None) -> dict:
    """Semantic diff of two prompt texts. Pure function."""
    old_n, new_n = normalize_content(old), normalize_content(new)
    old_vars, new_vars = extract_variables(old_n), extract_variables(new_n)
    variables = {"added": [v for v in new_vars if v not in old_vars],
                 "removed": [v for v in old_vars if v not in new_vars]}

    stats = {"unchanged": 0, "cosmetic": 0, "moved": 0, "modified": 0, "added": 0,
             "removed": 0, "chars_old": len(old_n), "chars_new": len(new_n),
             "words_old": len(old_n.split()), "words_new": len(new_n.split())}

    if old_n == new_n:
        return {"identical": True, "change_kind": "identical", "similarity": 1.0,
                "stats": stats, "changes": [], "signals": [], "variables": variables,
                "unified": ""}

    ou, nu = _split_units(old_n), _split_units(new_n)
    changes: list[dict] = []
    signals: list[dict] = []
    sim_total = 0.0

    ok, nk = [u["key"] for u in ou], [u["key"] for u in nu]
    removed_units: list[dict] = []
    added_units: list[dict] = []

    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ok, nk, autojunk=False).get_opcodes():
        if tag == "equal":
            for a, b in zip(ou[i1:i2], nu[j1:j2]):
                if a["text"] != b["text"]:
                    stats["cosmetic"] += 1
                    changes.append({"type": "cosmetic", "old": a["text"], "new": b["text"],
                                    "old_line": a["line"], "new_line": b["line"]})
                else:
                    stats["unchanged"] += 1
                sim_total += 1.0
            continue

        pairs, left_o, left_n = _pair_units(ou[i1:i2], nu[j1:j2], embed_fn)
        for i, j, s in sorted(pairs):
            a, b = ou[i1 + i], nu[j1 + j]
            stats["modified"] += 1
            sim_total += s
            changes.append({"type": "modified", "old": a["text"], "new": b["text"],
                            "old_line": a["line"], "new_line": b["line"],
                            "similarity": round(s, 3), "word_diff": _word_diff(a["text"], b["text"])})
            signals.extend(_signals_for_pair(a["text"], b["text"]))
        removed_units.extend(ou[i1 + i] for i in left_o)
        added_units.extend(nu[j1 + j] for j in left_n)

    # A unit that disappears in one place and reappears elsewhere was moved, not rewritten.
    added_by_key: dict[str, list[dict]] = {}
    for u in added_units:
        added_by_key.setdefault(u["key"], []).append(u)
    still_removed: list[dict] = []
    for u in removed_units:
        match = added_by_key.get(u["key"])
        if match:
            m = match.pop(0)
            stats["moved"] += 1
            sim_total += 1.0
            changes.append({"type": "moved", "old": u["text"], "new": m["text"],
                            "old_line": u["line"], "new_line": m["line"]})
        else:
            still_removed.append(u)
    still_added = [u for lst in added_by_key.values() for u in lst]

    for u in still_removed:
        stats["removed"] += 1
        changes.append({"type": "removed", "old": u["text"], "new": None,
                        "old_line": u["line"], "new_line": None})
    for u in sorted(still_added, key=lambda x: x["line"]):
        stats["added"] += 1
        changes.append({"type": "added", "old": None, "new": u["text"],
                        "old_line": None, "new_line": u["line"]})

    for v in variables["added"]:
        signals.append({"kind": "variable_added", "variable": v})
    for v in variables["removed"]:
        signals.append({"kind": "variable_removed", "variable": v})

    denom = max(len(ou), len(nu)) or 1
    similarity = round(min(1.0, sim_total / denom), 4)

    substantive = stats["modified"] + stats["added"] + stats["removed"]
    if substantive == 0:
        kind = "cosmetic" if stats["cosmetic"] else "reordered"
    elif similarity >= 0.9:
        kind = "minor"
    elif similarity >= 0.6:
        kind = "moderate"
    else:
        kind = "major"

    unified = "\n".join(difflib.unified_diff(old_n.split("\n"), new_n.split("\n"),
                                             "old", "new", lineterm="", n=2))
    order = {"modified": 0, "removed": 1, "added": 2, "moved": 3, "cosmetic": 4}
    changes.sort(key=lambda c: (order[c["type"]], c["new_line"] or c["old_line"] or 0))
    return {"identical": False, "change_kind": kind, "similarity": similarity, "stats": stats,
            "changes": changes[:MAX_CHANGES], "changes_truncated": len(changes) > MAX_CHANGES,
            "signals": signals, "variables": variables, "unified": unified}
