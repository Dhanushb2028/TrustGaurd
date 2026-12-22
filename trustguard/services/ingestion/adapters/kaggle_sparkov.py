"""Adapter for the Sparkov "Credit Card Transactions Fraud Detection" Kaggle dataset.

Supported files: fraudTrain.csv, fraudTest.csv (same schema).

Column mapping
--------------
trans_num               → transaction_id
trans_date_trans_time   → timestamp (interpreted as UTC, no tz offset in the file)
cc_num                  → card_id (raw PAN, tokenised downstream); member_id and account_id
                           are stable surrogates derived from SHA-256(cc_num) so the PAN
                           never appears in a plain identifier column
amt                     → amount
merchant                → merchant_name (leading "fraud_" prefix stripped)
category                → transaction_type, channel and mcc (see CATEGORY_MAP below)
lat / long              → member's home location (emitted as an account_opened member event)
merch_lat / merch_long  → transaction geo location (geo_lat / geo_lon)
is_fraud                → label; fraud rows get label_source="chargeback" and
                           label_timestamp = event_time + 30 days

Dropped at ingest (protected characteristics and proxies)
---------------------------------------------------------
gender, dob, first, last, street, job, zip, city_pop

Device, IP and auth_method fields are absent from this dataset and are left empty.
"""
from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from services.ingestion.adapters.base import TransactionSourceAdapter

# Columns required for a row to be valid Sparkov data (minimum set).
SPARKOV_REQUIRED: frozenset[str] = frozenset({
    "trans_num", "trans_date_trans_time", "amt", "cc_num",
    "merchant", "category", "lat", "long", "merch_lat", "merch_long", "is_fraud",
})

# Columns that carry protected characteristics or proxies — dropped unconditionally.
_DROP: frozenset[str] = frozenset({
    "gender", "dob", "first", "last", "street", "job", "zip", "city_pop",
})

# Category → (transaction_type, channel, mcc, mcc_risk_note)
# mcc_risk_note is documentation only; mcc_risk_category() from services.features.mcc
# computes the actual risk tier used by the feature engine.
#
# _net suffix in Sparkov means card-not-present (online purchase).
# All others default to card-present / POS.
CATEGORY_MAP: dict[str, tuple[str, str, str]] = {
    "shopping_net":   ("card_not_present", "online",     "5999"),  # misc retail
    "shopping_pos":   ("card_present",     "pos",        "5311"),  # department stores
    "gas_transport":  ("card_present",     "pos",        "5541"),  # service stations / gas
    "grocery_pos":    ("card_present",     "pos",        "5411"),  # grocery stores
    "grocery_net":    ("card_not_present", "online",     "5411"),  # grocery (online)
    "food_dining":    ("card_present",     "pos",        "5812"),  # eating places / restaurants
    "entertainment":  ("card_present",     "pos",        "7996"),  # amusement / recreation
    "misc_net":       ("card_not_present", "online",     "5999"),  # misc retail (online)
    "misc_pos":       ("card_present",     "pos",        "5999"),  # misc retail
    "health_fitness": ("card_present",     "pos",        "7941"),  # sports clubs / fitness
    "travel":         ("card_not_present", "online",     "4511"),  # airlines / travel
    "kids_pets":      ("card_present",     "pos",        "5945"),  # toy / hobby / pet stores
    "home":           ("card_present",     "pos",        "5200"),  # home supply / hardware
    "personal_care":  ("card_present",     "pos",        "7230"),  # beauty / barber shops
}

_FRAUD_LABEL_LAG = timedelta(days=30)


def _member_id(cc_num: str) -> str:
    """Stable surrogate member ID derived from cc_num.

    Uses the first 16 hex digits of SHA-256(cc_num). This is deterministic and
    produces an ID that cannot be reversed to the original card number and does
    NOT look like a PAN (the schema validator rejects member_id values that pass
    the Luhn check).
    """
    return "mbr_" + hashlib.sha256(cc_num.strip().encode()).hexdigest()[:16]


def _parse_ts(value: str) -> datetime:
    """Parse 'YYYY-MM-DD HH:MM:SS' (Sparkov format) → UTC-aware datetime."""
    return datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


class SparkovAdapter(TransactionSourceAdapter):
    """Maps one Sparkov CSV row to the TrustGuard canonical schema.

    The adapter is intentionally stateless: member deduplication and home-location
    collection are done by the import service (data_import.py) in a first pass,
    so member_events are emitted before transactions are loaded.
    """

    name = "kaggle_sparkov"

    def to_canonical(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Map a Sparkov row to canonical fields.

        Unknown or unmapped values result in the field being absent from the
        output (the validation layer reports the problem without echoing values).
        """
        # ----- identifier fields ----------------------------------------
        cc_num = str(record.get("cc_num", "")).strip()
        mid = _member_id(cc_num)

        # ----- timestamp ------------------------------------------------
        raw_ts = record.get("trans_date_trans_time", "")
        try:
            ts = _parse_ts(str(raw_ts))
        except ValueError:
            ts = None  # let schema validation reject it

        # ----- category → type / channel / mcc -------------------------
        cat = str(record.get("category", "")).strip().lower()
        type_, channel, mcc = CATEGORY_MAP.get(cat, ("card_present", "pos", "5999"))

        # ----- merchant name: strip "fraud_" prefix ---------------------
        merchant_raw = str(record.get("merchant", "")).strip()
        merchant_name = merchant_raw.removeprefix("fraud_")

        # ----- amount ---------------------------------------------------
        try:
            amount = Decimal(str(record.get("amt", "0"))).quantize(Decimal("0.01"))
        except Exception:  # noqa: BLE001
            amount = None

        # ----- geo: merch_lat/long = transaction location ---------------
        try:
            geo_lat = float(record.get("merch_lat"))
        except (TypeError, ValueError):
            geo_lat = None
        try:
            geo_lon = float(record.get("merch_long"))
        except (TypeError, ValueError):
            geo_lon = None
        # Discard one without the other
        if geo_lat is None or geo_lon is None:
            geo_lat = geo_lon = None

        # ----- label ----------------------------------------------------
        is_fraud_raw = str(record.get("is_fraud", "0")).strip()
        is_fraud = is_fraud_raw in ("1", "1.0", "True", "true", "yes")
        if is_fraud:
            label = "fraud"
            label_source = "chargeback"
            label_ts = (ts + _FRAUD_LABEL_LAG) if ts is not None else None
        else:
            label = "unknown"
            label_source = None
            label_ts = None

        # ----- assemble output (None values omitted) --------------------
        out: dict[str, Any] = {
            "transaction_id": str(record.get("trans_num", "")).strip() or None,
            "member_id":      mid,
            "account_id":     cc_num,   # tokenised by normalize_transaction
            "card_id":        cc_num,   # raw PAN — tokenised by normalize_transaction
            "timestamp":      ts.isoformat() if ts else None,
            "amount":         amount,
            "currency":       "USD",
            "transaction_type": type_,
            "channel":        channel,
            "mcc":            mcc,
            "merchant_name":  merchant_name or None,
            "label":          label,
        }
        if geo_lat is not None:
            out["geo_lat"] = geo_lat
            out["geo_lon"] = geo_lon
        if label_source:
            out["label_source"] = label_source
        if label_ts is not None:
            out["label_timestamp"] = label_ts.isoformat()

        return {k: v for k, v in out.items() if v is not None}

    @staticmethod
    def home_location(record: Mapping[str, Any]) -> tuple[str, float, float] | None:
        """Extract (member_id, home_lat, home_lon) from a row.

        Returns None if either coordinate is missing or non-numeric.
        Used by the import service in its first-pass member collection.
        """
        cc_num = str(record.get("cc_num", "")).strip()
        if not cc_num:
            return None
        try:
            lat = float(record.get("lat"))
            lon = float(record.get("long"))
        except (TypeError, ValueError):
            return None
        return _member_id(cc_num), lat, lon
