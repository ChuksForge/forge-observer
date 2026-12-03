"""
packages/versioning/registry.py

Pure helpers for the prompt registry (no I/O).

Identity rules
  * A prompt version is content-addressed: (project_id, name, content_hash).
  * Its id is a UUIDv5 of that triple, so the SDK can compute it locally and tag traces
    before registration reaches the server. The SDK carries a copy of `version_id`;
    tests/versioning/test_registry.py asserts the two stay identical.

Normalisation is deliberately light: line endings and trailing whitespace at the very end
are ignored, everything else (including internal whitespace and case) is meaningful in a
prompt, so changing it creates a new version.
"""

from __future__ import annotations

import hashlib
import re
import uuid

# Fixed namespace. Changing it would change every prompt version id, so never edit it.
PROMPT_NAMESPACE = uuid.UUID("6f0e5c1a-3b7d-5e2a-9c41-0d6b8a7f2e10")

MAX_CONTENT_CHARS = 100_000
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,255}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+\-]{0,63}$")


class PromptNameError(ValueError):
    """Raised for an invalid prompt name or version label."""


def validate_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise PromptNameError(
            "prompt name must be 1-256 chars of letters, digits, '_', '.', ':' or '-', "
            "and start with a letter or digit"
        )
    return name


def validate_version_label(label: str) -> str:
    if not isinstance(label, str) or not _VERSION_RE.match(label):
        raise PromptNameError(
            "version label must be 1-64 chars of letters, digits, '_', '.', '+' or '-'"
        )
    return label


def normalize_content(content: str) -> str:
    """CRLF/CR -> LF and strip trailing whitespace at the end of the prompt."""
    return content.replace("\r\n", "\n").replace("\r", "\n").rstrip()


def content_hash(content: str) -> str:
    """SHA-256 hex digest of the normalised content."""
    return hashlib.sha256(normalize_content(content).encode("utf-8")).hexdigest()


def version_id(project_id: str, name: str, chash: str) -> str:
    """Deterministic version id (UUIDv5) for a (project, name, content_hash) triple."""
    return str(uuid.uuid5(PROMPT_NAMESPACE, f"{project_id}\x00{name}\x00{chash}"))


# {{ var }}, ${var} and {var}. Single braces only match simple identifiers so JSON
# examples such as {"a": 1} inside a prompt are not mistaken for variables.
_VAR_PATTERNS = (
    re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\}\}"),
    re.compile(r"\$\{\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\}"),
    re.compile(r"(?<![{$])\{([A-Za-z_][A-Za-z0-9_]*)\}(?!\})"),
)


def extract_variables(content: str) -> list[str]:
    """Template variables in first-seen order, de-duplicated."""
    found: list[tuple[int, str]] = []
    for pat in _VAR_PATTERNS:
        found.extend((m.start(), m.group(1)) for m in pat.finditer(content))
    seen: set[str] = set()
    out: list[str] = []
    for _, var in sorted(found):
        if var not in seen:
            seen.add(var)
            out.append(var)
    return out
