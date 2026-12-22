"""Source adapters and request signing."""
from __future__ import annotations

import io
from datetime import datetime, timezone

from services.common.schema import TransactionIn
from services.common.tokenization import looks_like_pan
from services.ingestion.adapters import ADAPTERS, CsvBatchAdapter, SimulatedCoreBankingAdapter
from services.ingestion.adapters.simulated_core import fake_pan
from services.ingestion.normalize import parse_transaction
from services.ingestion.signing import compute_signature, sign_headers


def test_registry_has_the_three_required_adapters_plus_jsonl():
    assert {"rest", "csv", "simcore", "jsonl"} <= set(ADAPTERS)


def test_csv_adapter_maps_institution_headers_and_drops_blanks():
    data = b"TranID,Member,Acct,When,Amt,Type,Chan,Ignored\nX1,M9,123,2026-10-01T10:00:00-04:00,12.50,ACH,online,zzz\n"
    adapter = CsvBatchAdapter(column_map={"TranID": "transaction_id", "Member": "member_id", "Acct": "account_id",
                                          "When": "timestamp", "Amt": "amount", "Type": "transaction_type", "Chan": "channel"})
    rec = adapter.to_canonical(next(adapter.iter_records(io.BytesIO(data))))
    assert "Ignored" not in rec and "ignored" not in rec
    assert parse_transaction(rec).transaction_type.value == "ach"


def test_jsonl_adapter_reports_bad_lines_instead_of_raising():
    rows = list(ADAPTERS["jsonl"].iter_records(io.BytesIO(b'{"a": 1}\nnot json\n\n[1,2]\n')))
    assert rows[0] == {"a": 1} and "__parse_error__" in rows[1] and "__parse_error__" in rows[2] and len(rows) == 3


def test_simulated_core_round_trip_carries_a_raw_pan_into_validation():
    row = {"transaction_id": "FS-T1", "member_id": "M0000001", "account_id": "FS-ACCT-1", "card_id": "FS-CARD-1",
           "timestamp": datetime(2026, 11, 3, 15, 4, 5, tzinfo=timezone.utc), "amount": 45.99, "currency": "USD",
           "transaction_type": "card_not_present", "channel": "online", "auth_method": "password",
           "merchant_id": "MER7", "merchant_name": "Shop", "mcc": "0742", "merchant_country": "US",
           "payee_account": None, "is_new_payee": None, "label": "fraud", "label_source": "chargeback",
           "label_timestamp": datetime(2026, 11, 20, tzinfo=timezone.utc)}
    wire = SimulatedCoreBankingAdapter.encode(row)
    assert looks_like_pan(wire["cardPan"]) and wire["amtCents"] == 4599 and wire["postDtTm"].endswith("-05:00")
    t: TransactionIn = parse_transaction(ADAPTERS["simcore"].to_canonical(wire))
    assert t.timestamp == row["timestamp"] and str(t.amount) == "45.99" and t.mcc == "0742"   # leading zero kept
    assert t.label.value == "fraud" and t.label_source.value == "chargeback"


def test_fake_pan_is_luhn_valid_and_stable():
    assert looks_like_pan(fake_pan("FS-CARD-1")) and fake_pan("FS-CARD-1") == fake_pan("FS-CARD-1") != fake_pan("FS-CARD-2")


def test_signature_covers_method_path_body_and_timestamp():
    base = compute_signature("s3cret", "1700000000", "POST", "/v1/transactions", b'{"a":1}')
    assert base == compute_signature(b"s3cret", "1700000000", "post", "/v1/transactions", b'{"a":1}')
    for changed in (("s3cret", "1700000001", "POST", "/v1/transactions", b'{"a":1}'),
                    ("s3cret", "1700000000", "GET", "/v1/transactions", b'{"a":1}'),
                    ("s3cret", "1700000000", "POST", "/v1/transactions/batch", b'{"a":1}'),
                    ("s3cret", "1700000000", "POST", "/v1/transactions", b'{"a":2}'),
                    ("other", "1700000000", "POST", "/v1/transactions", b'{"a":1}')):
        assert compute_signature(*changed) != base
    h = sign_headers("tgk_x", "s3cret", "POST", "/v1/transactions", b"{}", now=1700000000)
    assert h["X-TG-Timestamp"] == "1700000000" and len(h["X-TG-Signature"]) == 64
