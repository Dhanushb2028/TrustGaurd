"""PII redaction for anything that leaves for a language model.

Two layers, both applied to every prompt (Tier 2 and Tier 3):

1. Construction: prompts are built from aggregates and feature values only. The
   builders never read names, member numbers, tokens, IPs or free text.
2. Enforcement: before a prompt is sent, `assert_no_pii` scans the exact text that
   would go out. If anything that looks like an identifier slipped in, the call is
   refused (not silently cleaned): a builder that leaks is a bug to fix, and the
   refusal is logged and tested.

`redact` exists for display and logging paths where masking is the right response.
"""
from __future__ import annotations

import re

from services.common.tokenization import mask_pans

PATTERNS: dict[str, re.Pattern[str]] = {
    "token": re.compile(r"\b(?:acct|card|payee)_[a-f0-9]{32}\b"),
    "member_id": re.compile(r"\bM\d{6,}\b"),
    "synthetic_id": re.compile(r"\b[A-Z]{2}-(?:T|E|ACCT|CARD|DEV|F)[-A-Za-z0-9]*\d{4,}"),
    "email": re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    "ipv4": re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
    "ipv6": re.compile(r"\b(?:[0-9a-f]{1,4}:){4,7}[0-9a-f]{1,4}\b", re.I),
    "ssn": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    "phone": re.compile(r"(?<![\d.])(?:\+?1[ -]?)?\(?\d{3}\)?[ -]\d{3}-\d{4}\b"),
    "long_digits": re.compile(r"(?<![\d.])\d{9,}(?![\d.])"),
}


class PiiLeak(ValueError):
    def __init__(self, kinds: list[str]):
        super().__init__(f"refusing to send text containing possible PII: {', '.join(sorted(set(kinds)))}")
        self.kinds = kinds


def find_pii(text: str) -> list[str]:
    kinds = [k for k, p in PATTERNS.items() if p.search(text)]
    if mask_pans(text)[1]:
        kinds.append("pan")
    return kinds


def assert_no_pii(text: str) -> None:
    kinds = find_pii(text)
    if kinds:
        raise PiiLeak(kinds)


def redact(text: str) -> str:
    text = mask_pans(text)[0] or ""
    for kind, p in PATTERNS.items():
        text = p.sub(f"[{kind}]", text)
    return text
