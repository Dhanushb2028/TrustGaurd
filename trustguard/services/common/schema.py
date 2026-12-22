"""Canonical transaction and member-event schema (build prompt section 3.2).

Every source adapter (REST webhook, CSV batch, core banking feed) maps its native
format into `TransactionIn`. The ingestion normalizer then turns a validated
`TransactionIn` into a `Transaction`: the only shape that is ever persisted,
featurized or shown to a model.

Two deliberate extensions to the field list in the build prompt:
  * `direction` (debit | credit). Check kiting, duplicate deposits and mule
    pass-through cannot be expressed without knowing which way the money moved.
  * `label_timestamp`: when a fraud label became known. Without it, features built
    from labels (merchant risk, payee fraud history) would leak the future into
    training data.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID

import orjson
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    IPvAnyAddress,
    field_validator,
    model_validator,
)

from services.common.tokenization import looks_like_pan

_ID_PATTERN = r"^[A-Za-z0-9_.:\-]+$"
# Clock skew allowance for "transactions from the future", which are always a source bug.
_MAX_FUTURE_SKEW = timedelta(hours=24)


class TransactionType(StrEnum):
    CARD_PRESENT = "card_present"
    CARD_NOT_PRESENT = "card_not_present"
    ACH = "ach"
    WIRE = "wire"
    P2P = "p2p"  # Zelle and other person-to-person rails
    ATM = "atm"
    CHECK_DEPOSIT = "check_deposit"
    BILL_PAY = "bill_pay"


class Channel(StrEnum):
    POS = "pos"
    ONLINE = "online"
    MOBILE_APP = "mobile_app"
    BRANCH = "branch"
    ATM = "atm"
    PHONE = "phone"


class AuthMethod(StrEnum):
    CHIP = "chip"
    SWIPE = "swipe"
    CONTACTLESS = "contactless"
    PASSWORD = "password"
    BIOMETRIC = "biometric"
    OTP = "otp"


class Direction(StrEnum):
    DEBIT = "debit"  # money leaves the member's account
    CREDIT = "credit"  # money arrives


class Label(StrEnum):
    FRAUD = "fraud"
    LEGIT = "legit"
    UNKNOWN = "unknown"


class LabelSource(StrEnum):
    ANALYST = "analyst"
    MEMBER_CONFIRMATION = "member_confirmation"
    CHARGEBACK = "chargeback"
    AUTO = "auto"


class MemberEventType(StrEnum):
    ACCOUNT_OPENED = "account_opened"
    EMAIL_CHANGED = "email_changed"
    PHONE_CHANGED = "phone_changed"
    ADDRESS_CHANGED = "address_changed"
    PASSWORD_RESET = "password_reset"


# Sources spell these values many ways. Accept the common spellings, store one.
_TYPE_ALIASES = {
    "zelle": "p2p", "zelle/p2p": "p2p", "p2p/zelle": "p2p", "person_to_person": "p2p",
    "cnp": "card_not_present", "ecommerce": "card_not_present", "cp": "card_present",
    "check": "check_deposit", "rdc": "check_deposit", "billpay": "bill_pay",
}
_CHANNEL_ALIASES = {"mobile": "mobile_app", "app": "mobile_app", "web": "online", "internet": "online"}


def _norm_enum(value: Any, aliases: dict[str, str] | None = None) -> Any:
    if isinstance(value, str):
        key = value.strip().lower().replace(" ", "_").replace("-", "_")
        return (aliases or {}).get(key, key)
    return value


class _TransactionFields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    transaction_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    member_id: str = Field(min_length=1, max_length=64)
    account_id: str = Field(min_length=1, max_length=128)
    card_id: str | None = Field(default=None, max_length=128)

    timestamp: AwareDatetime
    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    transaction_type: TransactionType
    direction: Direction | None = None

    merchant_id: str | None = Field(default=None, max_length=64)
    merchant_name: str | None = Field(default=None, max_length=128)
    mcc: str | None = Field(default=None, pattern=r"^\d{4}$")
    merchant_country: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    merchant_city: str | None = Field(default=None, max_length=64)

    channel: Channel
    device_id: str | None = Field(default=None, max_length=128)
    device_fingerprint: str | None = Field(default=None, max_length=128)
    ip_address: IPvAnyAddress | None = None
    user_agent: str | None = Field(default=None, max_length=512)
    geo_lat: float | None = Field(default=None, ge=-90, le=90)
    geo_lon: float | None = Field(default=None, ge=-180, le=180)

    is_new_payee: bool | None = None
    payee_account_hash: str | None = Field(default=None, max_length=128)
    auth_method: AuthMethod | None = None

    label: Label = Label.UNKNOWN
    label_source: LabelSource | None = None
    label_timestamp: AwareDatetime | None = None

    @field_validator("transaction_type", mode="before")
    @classmethod
    def _type_alias(cls, v: Any) -> Any:
        return _norm_enum(v, _TYPE_ALIASES)

    @field_validator("channel", mode="before")
    @classmethod
    def _channel_alias(cls, v: Any) -> Any:
        return _norm_enum(v, _CHANNEL_ALIASES)

    @field_validator("auth_method", "direction", "label", "label_source", mode="before")
    @classmethod
    def _enum_case(cls, v: Any) -> Any:
        return _norm_enum(v)

    @field_validator("currency", "merchant_country", mode="before")
    @classmethod
    def _upper(cls, v: Any) -> Any:
        return v.strip().upper() if isinstance(v, str) else v

    @field_validator("timestamp", "label_timestamp")
    @classmethod
    def _to_utc(cls, v: datetime | None) -> datetime | None:
        return v.astimezone(timezone.utc) if v is not None else None

    @field_validator("transaction_id", "member_id", "merchant_id", "device_id")
    @classmethod
    def _no_pan_in_plain_ids(cls, v: str | None) -> str | None:
        # These identifiers are stored as received (analysts need them to look a
        # member up in the core). A card number here would therefore be stored raw,
        # so we refuse it instead of silently keeping it.
        if looks_like_pan(v):
            raise ValueError("value looks like a card number; send a surrogate identifier instead")
        return v

    @model_validator(mode="after")
    def _cross_field(self) -> "_TransactionFields":
        if (self.geo_lat is None) != (self.geo_lon is None):
            raise ValueError("geo_lat and geo_lon must be provided together")
        if self.timestamp > datetime.now(timezone.utc) + _MAX_FUTURE_SKEW:
            raise ValueError("timestamp is in the future")
        if self.label is Label.UNKNOWN and (self.label_source or self.label_timestamp):
            raise ValueError("label_source and label_timestamp require a label of fraud or legit")
        if self.label_timestamp is not None and self.label_timestamp < self.timestamp:
            raise ValueError("label_timestamp cannot be earlier than the transaction")
        if self.direction is None:
            # Deposits bring money in. Everything else defaults to money out, which is the
            # direction fraud losses happen in. Inbound ACH and P2P must say so explicitly.
            self.direction = (
                Direction.CREDIT if self.transaction_type is TransactionType.CHECK_DEPOSIT else Direction.DEBIT
            )
        return self


class TransactionIn(_TransactionFields):
    """A transaction as submitted by a source adapter, validated but not yet tokenized."""

    # Optional on the wire: the tenant comes from the request signature. If present it must match.
    tenant_id: UUID | None = None


class Transaction(_TransactionFields):
    """The canonical record. card_id, account_id and payee_account_hash hold tenant-keyed tokens."""

    tenant_id: UUID

    def feature_input(self) -> dict[str, Any]:
        """Flat primitives for the feature computer (hot path: avoids pydantic attribute overhead)."""
        return {
            "transaction_id": self.transaction_id,
            "member_id": self.member_id,
            "ts": self.timestamp.timestamp(),
            "amount": float(self.amount),
            "currency": self.currency,
            "transaction_type": self.transaction_type.value,
            "direction": self.direction.value if self.direction else "debit",
            "channel": self.channel.value,
            "auth_method": self.auth_method.value if self.auth_method else None,
            "merchant_id": self.merchant_id,
            "merchant_name": self.merchant_name,
            "mcc": self.mcc,
            "merchant_country": self.merchant_country,
            "device_id": self.device_id,
            "geo_lat": self.geo_lat,
            "geo_lon": self.geo_lon,
            "payee": self.payee_account_hash,
            "is_new_payee": self.is_new_payee,
        }

    def record_hash(self) -> str:
        """SHA-256 of the canonical record, written to the audit log to pin exactly what was ingested."""
        body = orjson.dumps(self.model_dump(mode="json"), option=orjson.OPT_SORT_KEYS)
        return hashlib.sha256(body).hexdigest()


class MemberEvent(BaseModel):
    """Non-monetary account events. Account takeover is nearly invisible without them:
    the classic sequence is password reset, contact detail change, then transfers out."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    event_id: str = Field(min_length=1, max_length=64, pattern=_ID_PATTERN)
    tenant_id: UUID | None = None
    member_id: str = Field(min_length=1, max_length=64)
    timestamp: AwareDatetime
    event_type: MemberEventType
    # Optional coarse home location (2 decimals is roughly 1 km), sent with account_opened or
    # address_changed. Used only for distance-from-home; a street address is never needed.
    home_lat: float | None = Field(default=None, ge=-90, le=90)
    home_lon: float | None = Field(default=None, ge=-180, le=180)

    @field_validator("event_type", mode="before")
    @classmethod
    def _enum_case(cls, v: Any) -> Any:
        return _norm_enum(v)

    @field_validator("timestamp")
    @classmethod
    def _to_utc(cls, v: datetime) -> datetime:
        return v.astimezone(timezone.utc)

    @field_validator("member_id")
    @classmethod
    def _no_pan(cls, v: str) -> str:
        if looks_like_pan(v):
            raise ValueError("value looks like a card number; send a surrogate identifier instead")
        return v

    @model_validator(mode="after")
    def _geo_pair(self) -> "MemberEvent":
        if (self.home_lat is None) != (self.home_lon is None):
            raise ValueError("home_lat and home_lon must be provided together")
        if self.home_lat is not None:
            self.home_lat, self.home_lon = round(self.home_lat, 2), round(self.home_lon, 2)
        return self

    def feature_input(self) -> dict[str, Any]:
        return {
            "member_id": self.member_id,
            "ts": self.timestamp.timestamp(),
            "event_type": self.event_type.value,
            "home_lat": self.home_lat,
            "home_lon": self.home_lon,
        }
