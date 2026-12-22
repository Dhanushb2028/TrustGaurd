"""PAN detection and keyed tokenization.

TrustGuard must never store a raw card number (PAN) or a full account number.
Two defenses, both applied at the ingestion boundary before anything is persisted,
logged, cached or sent to a model:

  1. Card, account and payee identifiers are ALWAYS replaced by a keyed token
     (HMAC-SHA256 under the tenant's tokenization key). Tokens are deterministic,
     so velocity, device-sharing and mule-ring joins still work, but they cannot be
     reversed and cannot be correlated across tenants (different key per tenant).
  2. Free-text fields (merchant name, user agent, ...) are scanned for anything that
     looks like a PAN (13 to 19 digits passing the Luhn check) and masked.

Why keyed HMAC and not a plain hash: card numbers have little entropy (a known
BIN plus a Luhn digit leaves roughly 10^9 candidates), so an unkeyed SHA-256 can
be brute-forced in seconds. The key makes that attack require the tenant key.
"""
from __future__ import annotations

import hashlib
import hmac
import re

# 13 to 19 digits, optionally separated by single spaces or dashes, not embedded in a longer
# digit run. Deliberately no exception for a neighbouring "." or ",": a card number at the end
# of a sentence must still be caught, and over-masking a long numeric reference costs nothing.
_PAN_CANDIDATE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_SEPARATORS = str.maketrans("", "", " -")

PAN_MASK = "[PAN REDACTED]"

TOKEN_PREFIX = {"card": "card_", "account": "acct_", "payee": "payee_"}


def luhn_valid(digits: str) -> bool:
    """Luhn mod-10 checksum, the check digit scheme used by every payment card network."""
    if not digits.isascii() or not digits.isdigit():
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = ord(ch) - 48
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def looks_like_pan(value: str | None) -> bool:
    """True if the whole value is a plausible PAN (digits with optional separators)."""
    if not value:
        return False
    digits = value.translate(_SEPARATORS)
    return 13 <= len(digits) <= 19 and luhn_valid(digits)


def mask_pans(text: str | None) -> tuple[str | None, int]:
    """Mask every Luhn-valid 13 to 19 digit run inside free text. Returns (text, n_masked)."""
    if not text:
        return text, 0
    count = 0

    def _sub(match: re.Match[str]) -> str:
        nonlocal count
        if luhn_valid(match.group(0).translate(_SEPARATORS)):
            count += 1
            return PAN_MASK
        return match.group(0)

    return _PAN_CANDIDATE.sub(_sub, text), count


class Tokenizer:
    """Deterministic, irreversible, tenant-scoped tokens for sensitive identifiers."""

    def __init__(self, key: bytes):
        if len(key) < 32:
            raise ValueError("tokenization key must be at least 256 bits")
        self._key = key

    def token(self, kind: str, value: str) -> str:
        prefix = TOKEN_PREFIX[kind]
        # Separators are dropped so "4111 1111 1111 1111" and "4111111111111111" map to one token.
        normalized = value.strip().translate(_SEPARATORS) if kind == "card" else value.strip()
        # The kind is part of the MAC input (domain separation): the same digits used as a
        # card number and as an account number never yield linkable tokens.
        mac = hmac.new(self._key, f"{kind}\x00{normalized}".encode(), hashlib.sha256).hexdigest()
        return prefix + mac[:32]
