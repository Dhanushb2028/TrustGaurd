"""Simulated core banking system ("SimCore").

Real cores and processors do not emit TrustGuard's schema. This adapter stands
in for one: it defines a deliberately different wire format (terse names,
amounts in cents, local timestamps with offsets, vendor transaction codes, raw
card and account numbers) and maps it to the canonical fields. It exercises the
same code path a Jack Henry, Fiserv, FIS, Corelation, or Symitar adapter will
use, and gives demos a realistic "raw PAN arrives, token is stored" story.

SimCore record
    {
      "txnRef": "FS-T0000000042", "mbrNbr": "M0000317",
      "acctNbr": "0004410003170", "cardPan": "4000001234567899",
      "postDtTm": "2026-11-16T09:03:11-05:00", "amtCents": 4599, "ccy": "USD",
      "txnCode": "ECOM_PUR", "chnl": "WEB", "authMthd": "PWD",
      "mrch": {"id": "...", "name": "...", "mcc": 5732, "ctry": "US", "city": "..."},
      "dvc": {"id": "...", "fp": "...", "ip": "100.64.3.9", "ua": "..."},
      "geo": {"lat": 39.74, "lon": -75.55},
      "payee": {"acct": "...", "isNew": true},
      "fraudInd": "Y", "fraudSrc": "CHGBK", "fraudDt": "2026-12-01T00:00:00-05:00"
    }
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from services.ingestion.adapters.base import TransactionSourceAdapter

_TXN_CODE_TO_TYPE = {
    "POS_PUR": "card_present", "ECOM_PUR": "card_not_present", "ACH_DR": "ach",
    "WIRE_OUT": "wire", "P2P_SEND": "p2p", "ATM_WD": "atm", "CHK_DEP": "check_deposit",
    "BILLPAY": "bill_pay",
}
_TYPE_TO_TXN_CODE = {v: k for k, v in _TXN_CODE_TO_TYPE.items()}
_CHANNEL = {"POS": "pos", "WEB": "online", "APP": "mobile_app", "BR": "branch", "ATM": "atm", "IVR": "phone"}
_CHANNEL_REV = {v: k for k, v in _CHANNEL.items()}
_AUTH = {"CHIP": "chip", "MSR": "swipe", "NFC": "contactless", "PWD": "password", "BIO": "biometric", "OTP": "otp"}
_AUTH_REV = {v: k for k, v in _AUTH.items()}
_FRAUD_SRC = {"ANLST": "analyst", "MBR": "member_confirmation", "CHGBK": "chargeback", "AUTO": "auto"}
_FRAUD_SRC_REV = {v: k for k, v in _FRAUD_SRC.items()}


def fake_pan(card_ref: str) -> str:
    """A Luhn-valid 16-digit number in a test BIN range, derived from a card reference.

    Lets the simulator send something that looks exactly like a real PAN so the
    tokenization path is exercised, without using any real card number.
    """
    body = "400000" + str(int(hashlib.sha256(card_ref.encode()).hexdigest(), 16))[:9]
    total = 0
    for i, ch in enumerate(reversed(body)):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return body + str((10 - total % 10) % 10)


def fake_account_number(account_ref: str) -> str:
    return str(int(hashlib.sha256(account_ref.encode()).hexdigest(), 16))[:13]


class SimulatedCoreBankingAdapter(TransactionSourceAdapter):
    name = "simcore"

    def to_canonical(self, record: Mapping[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {
            "transaction_id": record.get("txnRef"),
            "member_id": record.get("mbrNbr"),
            "account_id": record.get("acctNbr"),
            "card_id": record.get("cardPan"),
            "timestamp": record.get("postDtTm"),
            "currency": record.get("ccy"),
            "transaction_type": _TXN_CODE_TO_TYPE.get(str(record.get("txnCode")), record.get("txnCode")),
            "channel": _CHANNEL.get(str(record.get("chnl")), record.get("chnl")),
            "auth_method": _AUTH.get(str(record.get("authMthd"))) if record.get("authMthd") else None,
        }
        cents = record.get("amtCents")
        if isinstance(cents, int) and not isinstance(cents, bool):
            out["amount"] = Decimal(cents) / 100
        else:
            out["amount"] = cents  # let validation report the problem
        mrch = record.get("mrch") or {}
        out.update(merchant_id=mrch.get("id"), merchant_name=mrch.get("name"), mcc=str(mrch["mcc"]).zfill(4) if mrch.get("mcc") is not None else None,
                   merchant_country=mrch.get("ctry"), merchant_city=mrch.get("city"))
        dvc = record.get("dvc") or {}
        out.update(device_id=dvc.get("id"), device_fingerprint=dvc.get("fp"),
                   ip_address=dvc.get("ip"), user_agent=dvc.get("ua"))
        geo = record.get("geo") or {}
        out.update(geo_lat=geo.get("lat"), geo_lon=geo.get("lon"))
        payee = record.get("payee") or {}
        out.update(payee_account=payee.get("acct"), is_new_payee=payee.get("isNew"))
        ind = record.get("fraudInd")
        if ind in ("Y", "N"):
            out["label"] = "fraud" if ind == "Y" else "legit"
            out["label_source"] = _FRAUD_SRC.get(str(record.get("fraudSrc")), "auto")
            out["label_timestamp"] = record.get("fraudDt")
        return {k: v for k, v in out.items() if v is not None}

    # -- simulator side: produce SimCore records from canonical rows ----------

    @staticmethod
    def encode(row: Mapping[str, Any], tz: ZoneInfo = ZoneInfo("America/New_York")) -> dict[str, Any]:
        """Inverse mapping, used by the demo replay tool to imitate a core feed."""
        ts = row["timestamp"]
        if not isinstance(ts, datetime):
            ts = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        rec: dict[str, Any] = {
            "txnRef": row["transaction_id"],
            "mbrNbr": row["member_id"],
            "acctNbr": fake_account_number(str(row["account_id"])),
            "postDtTm": ts.astimezone(tz).isoformat(),
            "amtCents": int(round(float(row["amount"]) * 100)),
            "ccy": row.get("currency") or "USD",
            "txnCode": _TYPE_TO_TXN_CODE[str(row["transaction_type"])],
            "chnl": _CHANNEL_REV[str(row["channel"])],
        }
        if row.get("card_id"):
            rec["cardPan"] = fake_pan(str(row["card_id"]))
        if row.get("auth_method"):
            rec["authMthd"] = _AUTH_REV[str(row["auth_method"])]
        mrch = {"id": row.get("merchant_id"), "name": row.get("merchant_name"),
                "mcc": int(row["mcc"]) if row.get("mcc") else None,
                "ctry": row.get("merchant_country"), "city": row.get("merchant_city")}
        dvc = {"id": row.get("device_id"), "fp": row.get("device_fingerprint"),
               "ip": row.get("ip_address"), "ua": row.get("user_agent")}
        geo = {"lat": row.get("geo_lat"), "lon": row.get("geo_lon")}
        payee = {"acct": row.get("payee_account") or row.get("payee_account_hash"),
                 "isNew": row.get("is_new_payee")}
        for key, block in (("mrch", mrch), ("dvc", dvc), ("geo", geo), ("payee", payee)):
            block = {k: v for k, v in block.items() if v is not None}
            if block:
                rec[key] = block
        label = row.get("label")
        if label in ("fraud", "legit"):
            rec["fraudInd"] = "Y" if label == "fraud" else "N"
            rec["fraudSrc"] = _FRAUD_SRC_REV.get(str(row.get("label_source")), "AUTO")
            if row.get("label_timestamp") is not None:
                lt = row["label_timestamp"]
                rec["fraudDt"] = lt.isoformat() if isinstance(lt, datetime) else str(lt)
        return rec

    @classmethod
    def feed(cls, canonical_rows: Iterable[Mapping[str, Any]]) -> Iterator[dict[str, Any]]:
        """Simulated core feed: canonical rows in, SimCore wire records out."""
        for row in canonical_rows:
            yield cls.encode(row)
