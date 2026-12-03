"""
packages/tenancy/keys.py

API key format and hashing.

    fobs_<43 url-safe chars>      (256 bits of randomness)

Keys are high-entropy random strings, so a plain SHA-256 is the right storage hash (a slow
password hash such as bcrypt adds nothing and would put ~100 ms on every ingest request).
Only the hash and a short display prefix are stored; the raw key is shown once at creation.
"""

from __future__ import annotations

import hashlib
import re
import secrets

KEY_PREFIX = "fobs_"
_KEY_RE = re.compile(r"^fobs_[A-Za-z0-9_\-]{32,128}$")
DISPLAY_PREFIX_LEN = 12          # "fobs_" + 7 chars; fits api_keys.key_prefix VARCHAR(16)


def generate_api_key() -> tuple[str, str, str]:
    """Return (raw_key, display_prefix, sha256_hex). The raw key is never stored."""
    raw = KEY_PREFIX + secrets.token_urlsafe(32)
    return raw, raw[:DISPLAY_PREFIX_LEN], hash_key(raw)


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def looks_like_key(raw: str) -> bool:
    """Cheap format check so malformed tokens never reach the cache or database."""
    return bool(_KEY_RE.match(raw or ""))
