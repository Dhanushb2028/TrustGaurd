"""Canonical schema validation, PAN detection, tokenization and KMS."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from cryptography.exceptions import InvalidTag
from hypothesis import given, strategies as st
from pydantic import ValidationError

from services.common.kms import LocalKms, TenantKeyring
from services.common.schema import Direction, MemberEvent, TransactionIn, TransactionType
from services.common.tokenization import PAN_MASK, Tokenizer, looks_like_pan, luhn_valid, mask_pans
from services.ingestion.pipeline import validation_errors
from tests.conftest import txn


def test_valid_transaction_normalizes_to_utc_and_defaults_direction():
    t = TransactionIn.model_validate(txn(timestamp="2026-10-01T09:30:00-04:00"))
    assert t.timestamp == datetime(2026, 10, 1, 13, 30, tzinfo=timezone.utc)
    assert t.direction is Direction.DEBIT
    assert TransactionIn.model_validate(txn(transaction_type="check_deposit", channel="mobile_app")).direction is Direction.CREDIT


@pytest.mark.parametrize("raw,expected", [("Zelle/P2P", "p2p"), ("ACH", "ach"), ("ATM", "atm"), ("card_present", "card_present")])
def test_source_spellings_map_to_canonical_types(raw, expected):
    assert TransactionIn.model_validate(txn(transaction_type=raw, channel="POS")).transaction_type == TransactionType(expected)


@pytest.mark.parametrize("override", [
    {"timestamp": "2026-10-01T09:30:00"},                       # no UTC offset: ambiguous, so refused
    {"timestamp": (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()},
    {"amount": "0"}, {"amount": "-5"}, {"amount": "12.345"},
    {"mcc": "59"}, {"merchant_country": "USA"}, {"currency": "DOLLARS"},
    {"geo_lat": 39.7},                                           # latitude without longitude
    {"geo_lat": 95.0, "geo_lon": 10.0},
    {"ip_address": "999.1.1.1"},
    {"label_source": "analyst"},                                 # a source with no label
    {"unexpected_field": 1},
    {"member_id": "4111 1111 1111 1111"},                        # a card number in a field we store as-is
])
def test_invalid_transactions_are_rejected(override):
    with pytest.raises(ValidationError):
        TransactionIn.model_validate(txn(**override))


def test_validation_errors_never_echo_submitted_values():
    with pytest.raises(ValidationError) as exc:
        TransactionIn.model_validate(txn(member_id="4111111111111111", amount="-1"))
    rendered = str(validation_errors(exc.value))
    assert "4111111111111111" not in rendered and {"member_id", "amount"} <= {e["field"] for e in validation_errors(exc.value)}


def test_member_event_rounds_home_location_to_about_one_km():
    e = MemberEvent.model_validate({"event_id": "e1", "member_id": "M1", "timestamp": "2026-01-01T00:00:00Z",
                                    "event_type": "ADDRESS_CHANGED", "home_lat": 39.744712, "home_lon": -75.548391})
    assert (e.home_lat, e.home_lon) == (39.74, -75.55)


# ---------------------------------------------------------------- PAN handling
def _with_luhn(body: str) -> str:
    total = 0
    for i, ch in enumerate(reversed(body)):
        d = int(ch) * (2 if i % 2 == 0 else 1)
        total += d - 9 if d > 9 else d
    return body + str((10 - total % 10) % 10)


pans = st.integers(min_value=12, max_value=18).flatmap(
    lambda n: st.text("0123456789", min_size=n, max_size=n)).map(_with_luhn)


def test_luhn_known_values():
    assert luhn_valid("4111111111111111") and luhn_valid("5555555555554444")
    assert not luhn_valid("4111111111111112") and not luhn_valid("")


@given(pans)
def test_every_luhn_valid_pan_is_detected_and_masked(pan):
    assert looks_like_pan(pan)
    spaced = " ".join(pan[i:i + 4] for i in range(0, len(pan), 4))
    for text in (f"ref {pan} end", f"card:{spaced}.", pan):
        masked, n = mask_pans(text)
        assert n == 1 and pan not in masked and spaced not in masked and PAN_MASK in masked


@given(st.text(alphabet="abcdefghij -:/", max_size=60))
def test_text_without_digits_is_never_altered(text):
    assert mask_pans(text) == (text, 0)


@given(pans)
def test_tokens_are_deterministic_irreversible_and_tenant_scoped(pan):
    a, b = Tokenizer(b"a" * 32), Tokenizer(b"b" * 32)
    token = a.token("card", pan)
    assert token == a.token("card", pan) == a.token("card", " ".join(pan))   # separators ignored
    assert token != b.token("card", pan)                                     # another tenant, another token
    assert token != a.token("account", pan).replace("acct_", "card_")        # kinds are domain separated
    assert token.startswith("card_") and len(token) == 37 and pan not in token


# ---------------------------------------------------------------- KMS
def test_data_key_is_bound_to_its_tenant():
    kms = LocalKms.from_b64(LocalKms.new_master_key_b64())
    plain, wrapped = kms.generate_data_key("tenant-a")
    assert kms.decrypt_data_key(wrapped, "tenant-a") == plain and plain not in wrapped
    with pytest.raises(InvalidTag):
        kms.decrypt_data_key(wrapped, "tenant-b")       # a wrapped key copied to another tenant will not open
    with pytest.raises(InvalidTag):
        LocalKms.from_b64(LocalKms.new_master_key_b64()).decrypt_data_key(wrapped, "tenant-a")


def test_field_encryption_round_trip_and_aad():
    ring = TenantKeyring(b"k" * 32)
    ct = ring.encrypt_field(b"secret", aad="tgk_1")
    assert ring.decrypt_field(ct, aad="tgk_1") == b"secret" and b"secret" not in ct
    with pytest.raises(InvalidTag):
        ring.decrypt_field(ct, aad="tgk_2")
