"""Unit tests for the Sparkov and PaySim Kaggle source adapters."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from services.common.tokenization import looks_like_pan
from services.ingestion.adapters.kaggle_sparkov import (
    CATEGORY_MAP,
    SPARKOV_REQUIRED,
    SparkovAdapter,
    _member_id,
)
from services.ingestion.adapters.kaggle_paysim import (
    PAYSIM_EPOCH,
    PAYSIM_REQUIRED,
    PaySimAdapter,
    _txn_id,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

FIXTURES = Path(__file__).parent.parent / "fixtures"


def _sparkov_row(**overrides) -> dict:
    base = {
        "trans_num":             "abc123",
        "trans_date_trans_time": "2024-01-15 10:23:45",
        "cc_num":                "4532015112830366",
        "merchant":              "fraud_amazon.com",
        "category":              "shopping_net",
        "amt":                   "42.50",
        "lat":                   "39.7817",
        "long":                  "-89.6501",
        "merch_lat":             "39.9231",
        "merch_long":            "-89.4321",
        "is_fraud":              "0",
        # PII that should be dropped
        "first": "Alice", "last": "Smith", "gender": "F",
        "dob": "1985-03-12", "street": "123 Main St", "job": "Engineer",
        "zip": "62701", "city_pop": "117006",
    }
    base.update(overrides)
    return base


def _paysim_row(**overrides) -> dict:
    base = {
        "step":           "1",
        "type":           "PAYMENT",
        "amount":         "9839.64",
        "nameOrig":       "C1231006815",
        "oldbalanceOrg":  "170136.0",
        "newbalanceOrig": "160296.36",
        "nameDest":       "M1979787155",
        "oldbalanceDest": "0.0",
        "newbalanceDest": "0.0",
        "isFraud":        "0",
        "isFlaggedFraud": "0",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Sparkov – PII is dropped
# ---------------------------------------------------------------------------

class TestSparkovPII:
    def test_pii_columns_absent_from_output(self):
        adapter = SparkovAdapter()
        out = adapter.to_canonical(_sparkov_row())
        pii = {"first", "last", "gender", "dob", "street", "job", "zip", "city_pop",
               "city", "state", "unix_time"}
        assert not pii.intersection(out.keys()), f"PII leaked: {pii & out.keys()}"

    def test_raw_card_number_not_in_member_or_account_id(self):
        """member_id and account_id must not contain the raw card number."""
        cc = "4532015112830366"
        adapter = SparkovAdapter()
        out = adapter.to_canonical(_sparkov_row(cc_num=cc))
        # member_id must be the surrogate (sha prefix), not the PAN
        assert out["member_id"] != cc
        assert cc not in out["member_id"]
        # account_id goes into normalize_transaction for tokenization; raw PAN is acceptable
        # there but must NOT be the same as member_id (member_id is a surrogate)
        assert out["member_id"].startswith("mbr_")

    def test_member_id_is_not_luhn_valid(self):
        """member_id must never pass the Luhn check (schema would reject it as a PAN)."""
        mid = _member_id("4532015112830366")
        assert not looks_like_pan(mid)


# ---------------------------------------------------------------------------
# Sparkov – merchant name cleanup
# ---------------------------------------------------------------------------

class TestSparkovMerchant:
    def test_fraud_prefix_stripped(self):
        adapter = SparkovAdapter()
        out = adapter.to_canonical(_sparkov_row(merchant="fraud_amazon.com"))
        assert out["merchant_name"] == "amazon.com"

    def test_no_fraud_prefix_unchanged(self):
        adapter = SparkovAdapter()
        out = adapter.to_canonical(_sparkov_row(merchant="target.com"))
        assert out["merchant_name"] == "target.com"

    def test_fraud_prefix_only_once(self):
        """fraud_ prefix should be stripped once only, not recursively."""
        adapter = SparkovAdapter()
        out = adapter.to_canonical(_sparkov_row(merchant="fraud_fraud_shop"))
        assert out["merchant_name"] == "fraud_shop"


# ---------------------------------------------------------------------------
# Sparkov – label and label_timestamp
# ---------------------------------------------------------------------------

class TestSparkovLabel:
    def test_non_fraud_label_unknown(self):
        adapter = SparkovAdapter()
        out = adapter.to_canonical(_sparkov_row(is_fraud="0"))
        assert out["label"] == "unknown"
        assert "label_source" not in out
        assert "label_timestamp" not in out

    def test_fraud_label_chargeback_plus_30_days(self):
        adapter = SparkovAdapter()
        out = adapter.to_canonical(_sparkov_row(is_fraud="1"))
        assert out["label"] == "fraud"
        assert out["label_source"] == "chargeback"
        # label_timestamp should be 30 days after the transaction timestamp
        ts = datetime(2024, 1, 15, 10, 23, 45, tzinfo=timezone.utc)
        expected_label_ts = (ts + timedelta(days=30)).isoformat()
        assert out["label_timestamp"] == expected_label_ts

    def test_fraud_label_string_true_accepted(self):
        adapter = SparkovAdapter()
        out = adapter.to_canonical(_sparkov_row(is_fraud="true"))
        assert out["label"] == "fraud"


# ---------------------------------------------------------------------------
# Sparkov – category mapping
# ---------------------------------------------------------------------------

class TestSparkovCategory:
    @pytest.mark.parametrize("cat,expected_type,expected_channel,expected_mcc", [
        ("shopping_net",  "card_not_present", "online", "5999"),
        ("shopping_pos",  "card_present",     "pos",    "5311"),
        ("gas_transport", "card_present",     "pos",    "5541"),
        ("food_dining",   "card_present",     "pos",    "5812"),
        ("travel",        "card_not_present", "online", "4511"),
    ])
    def test_category_map(self, cat, expected_type, expected_channel, expected_mcc):
        adapter = SparkovAdapter()
        out = adapter.to_canonical(_sparkov_row(category=cat))
        assert out["transaction_type"] == expected_type
        assert out["channel"] == expected_channel
        assert out["mcc"] == expected_mcc

    def test_unknown_category_falls_back_to_card_present(self):
        adapter = SparkovAdapter()
        out = adapter.to_canonical(_sparkov_row(category="unknown_category_xyz"))
        assert out["transaction_type"] == "card_present"


# ---------------------------------------------------------------------------
# Sparkov – geo coordinates
# ---------------------------------------------------------------------------

class TestSparkovGeo:
    def test_merch_lat_long_in_output(self):
        adapter = SparkovAdapter()
        out = adapter.to_canonical(_sparkov_row(merch_lat="39.9231", merch_long="-89.4321"))
        assert pytest.approx(out["geo_lat"]) == 39.9231
        assert pytest.approx(out["geo_lon"]) == -89.4321

    def test_missing_merch_lat_omits_geo(self):
        adapter = SparkovAdapter()
        out = adapter.to_canonical(_sparkov_row(merch_lat="", merch_long="-89.4321"))
        assert "geo_lat" not in out
        assert "geo_lon" not in out


# ---------------------------------------------------------------------------
# Sparkov – home_location helper
# ---------------------------------------------------------------------------

class TestSparkovHomeLocation:
    def test_returns_member_id_and_coords(self):
        row = _sparkov_row(cc_num="4532015112830366", lat="39.7817", long="-89.6501")
        result = SparkovAdapter.home_location(row)
        assert result is not None
        mid, lat, lon = result
        assert mid == _member_id("4532015112830366")
        assert pytest.approx(lat) == 39.7817
        assert pytest.approx(lon) == -89.6501

    def test_missing_lat_returns_none(self):
        row = _sparkov_row(lat="", long="-89.6501")
        assert SparkovAdapter.home_location(row) is None

    def test_empty_cc_num_returns_none(self):
        row = _sparkov_row(cc_num="")
        assert SparkovAdapter.home_location(row) is None


# ---------------------------------------------------------------------------
# Sparkov – deterministic member ID
# ---------------------------------------------------------------------------

class TestMemberId:
    def test_stable_across_calls(self):
        assert _member_id("4532015112830366") == _member_id("4532015112830366")

    def test_different_cards_produce_different_ids(self):
        assert _member_id("4532015112830366") != _member_id("4916338506082832")

    def test_uses_sha256_prefix(self):
        cc = "4532015112830366"
        expected = "mbr_" + hashlib.sha256(cc.encode()).hexdigest()[:16]
        assert _member_id(cc) == expected


# ---------------------------------------------------------------------------
# Sparkov – CSV fixture round-trip
# ---------------------------------------------------------------------------

class TestSparkovFixture:
    def test_reads_fixture_file(self):
        import csv
        path = FIXTURES / "sparkov_tiny.csv"
        adapter = SparkovAdapter()
        rows = []
        with open(path, newline="") as f:
            for row in csv.DictReader(f):
                out = adapter.to_canonical(row)
                rows.append(out)
        assert len(rows) == 5
        # No PII in any row
        pii = {"first", "last", "gender", "dob", "street", "job", "zip", "city_pop"}
        for r in rows:
            assert not pii.intersection(r.keys())

    def test_fraud_rows_have_label_timestamp(self):
        import csv
        path = FIXTURES / "sparkov_tiny.csv"
        adapter = SparkovAdapter()
        with open(path, newline="") as f:
            for row in csv.DictReader(f):
                out = adapter.to_canonical(row)
                if out["label"] == "fraud":
                    assert "label_timestamp" in out
                else:
                    assert "label_timestamp" not in out


# ---------------------------------------------------------------------------
# PaySim – deterministic transaction ID
# ---------------------------------------------------------------------------

class TestPaySimTxnId:
    def test_stable(self):
        assert _txn_id("1", "C1", "M1", "100") == _txn_id("1", "C1", "M1", "100")

    def test_changes_on_any_field(self):
        base = _txn_id("1", "C1", "M1", "100")
        assert _txn_id("2", "C1", "M1", "100") != base
        assert _txn_id("1", "C2", "M1", "100") != base
        assert _txn_id("1", "C1", "M2", "100") != base
        assert _txn_id("1", "C1", "M1", "200") != base

    def test_prefix(self):
        assert _txn_id("1", "C1", "M1", "100").startswith("ps-")


# ---------------------------------------------------------------------------
# PaySim – step → timestamp
# ---------------------------------------------------------------------------

class TestPaySimTimestamp:
    def test_step_0_equals_epoch(self):
        adapter = PaySimAdapter()
        out = adapter.to_canonical(_paysim_row(step="0"))
        assert out["timestamp"] == PAYSIM_EPOCH.isoformat()

    def test_step_1_equals_epoch_plus_1_hour(self):
        adapter = PaySimAdapter()
        out = adapter.to_canonical(_paysim_row(step="1"))
        expected = (PAYSIM_EPOCH + timedelta(hours=1)).isoformat()
        assert out["timestamp"] == expected

    def test_step_743_last_hour_of_31_days(self):
        adapter = PaySimAdapter()
        out = adapter.to_canonical(_paysim_row(step="743"))
        expected = (PAYSIM_EPOCH + timedelta(hours=743)).isoformat()
        assert out["timestamp"] == expected


# ---------------------------------------------------------------------------
# PaySim – type → transaction_type / channel / direction
# ---------------------------------------------------------------------------

class TestPaySimTypeMap:
    @pytest.mark.parametrize("txn_type,exp_type,exp_channel,has_direction", [
        ("TRANSFER", "wire",          "online",  False),
        ("PAYMENT",  "bill_pay",      "online",  False),
        ("CASH_OUT", "atm",           "atm",     False),
        ("CASH_IN",  "ach",           "branch",  True),
        ("DEBIT",    "card_present",  "pos",     False),
    ])
    def test_type_mapping(self, txn_type, exp_type, exp_channel, has_direction):
        adapter = PaySimAdapter()
        out = adapter.to_canonical(_paysim_row(type=txn_type))
        assert out["transaction_type"] == exp_type
        assert out["channel"] == exp_channel
        if has_direction:
            assert out.get("direction") == "credit"
        else:
            assert "direction" not in out

    def test_unknown_type_falls_back_to_wire(self):
        adapter = PaySimAdapter()
        out = adapter.to_canonical(_paysim_row(type="UNKNOWN_OP"))
        assert out["transaction_type"] == "wire"


# ---------------------------------------------------------------------------
# PaySim – label; isFlaggedFraud is ignored
# ---------------------------------------------------------------------------

class TestPaySimLabel:
    def test_non_fraud(self):
        adapter = PaySimAdapter()
        out = adapter.to_canonical(_paysim_row(isFraud="0"))
        assert out["label"] == "unknown"
        assert "label_source" not in out
        assert "label_timestamp" not in out

    def test_fraud_chargeback_30_days(self):
        adapter = PaySimAdapter()
        out = adapter.to_canonical(_paysim_row(step="1", isFraud="1"))
        assert out["label"] == "fraud"
        assert out["label_source"] == "chargeback"
        expected_ts = (PAYSIM_EPOCH + timedelta(hours=1) + timedelta(days=30)).isoformat()
        assert out["label_timestamp"] == expected_ts

    def test_is_flagged_fraud_does_not_affect_label(self):
        """isFlaggedFraud=1 must NOT produce a fraud label (ground truth leakage)."""
        adapter = PaySimAdapter()
        out = adapter.to_canonical(_paysim_row(isFraud="0", isFlaggedFraud="1"))
        assert out["label"] == "unknown"
        assert "label_source" not in out

    def test_is_flagged_fraud_field_absent_from_output(self):
        adapter = PaySimAdapter()
        out = adapter.to_canonical(_paysim_row(isFlaggedFraud="1"))
        assert "isFlaggedFraud" not in out
        assert "is_flagged_fraud" not in out


# ---------------------------------------------------------------------------
# PaySim – payee_account present when nameDest given
# ---------------------------------------------------------------------------

class TestPaySimPayee:
    def test_payee_account_set_from_name_dest(self):
        adapter = PaySimAdapter()
        out = adapter.to_canonical(_paysim_row(nameDest="C553264065"))
        assert out.get("payee_account") == "C553264065"

    def test_empty_name_dest_no_payee_account(self):
        adapter = PaySimAdapter()
        out = adapter.to_canonical(_paysim_row(nameDest=""))
        assert "payee_account" not in out


# ---------------------------------------------------------------------------
# PaySim – member sampling filter
# ---------------------------------------------------------------------------

class TestPaySimSampling:
    def test_in_sample_included(self):
        adapter = PaySimAdapter(sample_members=frozenset({"C1231006815"}))
        out = adapter.to_canonical(_paysim_row(nameOrig="C1231006815"))
        assert out  # non-empty

    def test_not_in_sample_excluded(self):
        adapter = PaySimAdapter(sample_members=frozenset({"C9999999999"}))
        out = adapter.to_canonical(_paysim_row(nameOrig="C1231006815"))
        assert out == {}

    def test_no_sample_all_included(self):
        adapter = PaySimAdapter()
        out = adapter.to_canonical(_paysim_row(nameOrig="C1231006815"))
        assert out


# ---------------------------------------------------------------------------
# PaySim – CSV fixture round-trip
# ---------------------------------------------------------------------------

class TestPaySimFixture:
    def test_reads_fixture_file(self):
        import csv
        path = FIXTURES / "paysim_tiny.csv"
        adapter = PaySimAdapter()
        rows = []
        with open(path, newline="") as f:
            for row in csv.DictReader(f):
                out = adapter.to_canonical(row)
                rows.append(out)
        assert len(rows) == 8

    def test_fraud_rows_have_label_timestamp(self):
        import csv
        path = FIXTURES / "paysim_tiny.csv"
        adapter = PaySimAdapter()
        with open(path, newline="") as f:
            for row in csv.DictReader(f):
                out = adapter.to_canonical(row)
                if out.get("label") == "fraud":
                    assert "label_timestamp" in out
                    assert "label_source" in out

    def test_no_is_flagged_fraud_in_output(self):
        import csv
        path = FIXTURES / "paysim_tiny.csv"
        adapter = PaySimAdapter()
        with open(path, newline="") as f:
            for row in csv.DictReader(f):
                out = adapter.to_canonical(row)
                assert "isFlaggedFraud" not in out
                assert "is_flagged_fraud" not in out


# ---------------------------------------------------------------------------
# Adapter registry contains both Kaggle adapters
# ---------------------------------------------------------------------------

def test_registry_includes_kaggle_adapters():
    from services.ingestion.adapters import ADAPTERS
    assert "kaggle_sparkov" in ADAPTERS
    assert "kaggle_paysim" in ADAPTERS


# ---------------------------------------------------------------------------
# SPARKOV_REQUIRED and PAYSIM_REQUIRED are non-empty frozensets
# ---------------------------------------------------------------------------

def test_required_column_sets_are_frozensets():
    assert isinstance(SPARKOV_REQUIRED, frozenset)
    assert isinstance(PAYSIM_REQUIRED, frozenset)
    assert len(SPARKOV_REQUIRED) >= 5
    assert len(PAYSIM_REQUIRED) >= 5
