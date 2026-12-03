"""
packages/guardrails/pii.py

Regex-based PII and secret detection. Pure Python, no dependencies.

Findings never carry the matched value (only a masked preview), so a finding can be logged
or attached to a trace without leaking what it found.

Limits: pattern matching catches well-formed identifiers (emails, validated card numbers,
IBANs, SSNs, common API-key formats, labelled Nigerian BVN/NIN). It does not find names,
addresses or free-text personal details, and phone detection is deliberately conservative.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class PIIFinding:
    kind: str
    start: int
    end: int
    preview: str          # masked, never the raw value


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def _iban_ok(iban: str) -> bool:
    s = iban.replace(" ", "").upper()
    if not 15 <= len(s) <= 34:
        return False
    rearranged = s[4:] + s[:4]
    try:
        return int("".join(str(int(c, 36)) for c in rearranged)) % 97 == 1
    except ValueError:
        return False


def _ssn_ok(value: str) -> bool:
    area, group, serial = value.replace("-", "").replace(" ", "")[:3], value[-7:-5], value[-4:]
    return area not in ("000", "666") and not area.startswith("9") and group != "00" and serial != "0000"


def _mask(value: str) -> str:
    v = value.strip()
    return "*" * len(v) if len(v) <= 4 else v[:2] + "*" * (len(v) - 4) + v[-2:]


_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_CARD = re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])")
_SSN = re.compile(r"(?<![\d-])\d{3}[- ]\d{2}[- ]\d{4}(?![\d-])")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")
# International (+ prefix) or separated national numbers; bare digit runs are not phones.
_PHONE = re.compile(r"(?<![\w+])(?<!\d[ .\-])(?:\+\d{1,3}[ .\-]?)?(?:\(\d{2,4}\)[ .\-]?|\d{2,4}[ .\-])\d{3,4}[ .\-]\d{3,4}(?![ .\-]?\d)(?!\w)"
                    r"|(?<![\w+])\+\d{10,14}(?!\w)")
_IPV4 = re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])")
_NG_ID = re.compile(r"\b(?:BVN|NIN)\b\s*[:#=\-]?\s*(\d{11})\b", re.IGNORECASE)
_SECRETS = [
    ("api_key", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_\-]{20,}\b")),
    ("api_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("api_key", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("api_key", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}\b")),
    ("api_key", re.compile(r"\bfobs_[A-Za-z0-9_]{12,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b")),
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
]

ALL_KINDS = frozenset({"email", "phone", "credit_card", "ssn", "iban", "ipv4", "bvn_nin",
                       "api_key", "jwt", "private_key"})


def detect_pii(text: str, kinds: frozenset[str] | set[str] | None = None) -> list[PIIFinding]:
    """Find PII and secrets. Overlapping matches keep the earlier, more specific one."""
    want = ALL_KINDS if kinds is None else frozenset(kinds)
    found: list[PIIFinding] = []

    def add(kind: str, m: re.Match, group: int = 0) -> None:
        if kind in want:
            found.append(PIIFinding(kind, m.start(group), m.end(group), _mask(m.group(group))))

    for kind, pat in _SECRETS:                 # secrets first: most specific
        for m in pat.finditer(text):
            add(kind, m)
    for m in _EMAIL.finditer(text):
        add("email", m)
    for m in _NG_ID.finditer(text):
        add("bvn_nin", m, 1)
    for m in _IBAN.finditer(text):
        if _iban_ok(m.group()):
            add("iban", m)
    for m in _CARD.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            add("credit_card", m)
    for m in _SSN.finditer(text):
        if _ssn_ok(m.group()):
            add("ssn", m)
    for m in _IPV4.finditer(text):
        add("ipv4", m)
    for m in _PHONE.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if 10 <= len(digits) <= 15:
            add("phone", m)

    found.sort(key=lambda f: (f.start, -(f.end - f.start)))
    out: list[PIIFinding] = []
    for f in found:                            # drop overlaps
        if not out or f.start >= out[-1].end:
            out.append(f)
    return out


def redact(text: str, findings: list[PIIFinding]) -> str:
    """Replace each finding with [REDACTED:kind]."""
    out, pos = [], 0
    for f in sorted(findings, key=lambda f: f.start):
        if f.start < pos:
            continue
        out.append(text[pos:f.start])
        out.append(f"[REDACTED:{f.kind}]")
        pos = f.end
    out.append(text[pos:])
    return "".join(out)
