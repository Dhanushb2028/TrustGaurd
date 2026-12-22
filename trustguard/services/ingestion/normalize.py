"""Normalization: the single choke point between "what a source sent" and "what TrustGuard keeps".

Every adapter's output passes through here, so a new integration cannot skip the
privacy rules. After this step a record contains no raw card number, no raw
account number and no raw payee account: only tenant-keyed tokens.
"""
from __future__ import annotations

from typing import Any, Mapping

from services.common.schema import MemberEvent, Transaction, TransactionIn
from services.common.tokenization import looks_like_pan, mask_pans
from services.tenants.directory import TenantRuntime

# Free-text fields a source might accidentally stuff a card number into.
_FREE_TEXT_FIELDS = ("merchant_name", "merchant_city", "user_agent", "device_fingerprint")


class TenantMismatch(ValueError):
    """The record names a tenant other than the one that signed the request."""


def parse_transaction(record: Mapping[str, Any], *, trust_tenant_field: bool = True) -> TransactionIn:
    """Validate an adapter's canonical dict. Raises pydantic.ValidationError on bad input."""
    rec = dict(record)
    # Sources send the payee's account reference; the canonical field holds its token.
    if "payee_account" in rec:
        rec["payee_account_hash"] = rec.pop("payee_account")
    # Institution case notes ride along in some historical exports. They are not part
    # of the canonical schema and are not stored in this phase.
    rec.pop("fraud_typology", None)
    if not trust_tenant_field:
        rec.pop("tenant_id", None)  # file feeds: the tenant is whoever authenticated
    return TransactionIn.model_validate(rec)


def normalize_transaction(rt: TenantRuntime, tin: TransactionIn) -> tuple[Transaction, list[str]]:
    """Tokenize identifiers and scrub free text. Returns the canonical record and sanitization notes."""
    if tin.tenant_id is not None and str(tin.tenant_id) != rt.tenant_id:
        raise TenantMismatch("tenant_id in the payload does not match the authenticated tenant")
    notes: list[str] = []
    data = tin.model_dump()
    data["tenant_id"] = rt.tenant.tenant_id

    if tin.card_id is not None:
        if looks_like_pan(tin.card_id):
            notes.append("raw_pan_received_and_tokenized")
        data["card_id"] = rt.tokenizer.token("card", tin.card_id)
    data["account_id"] = rt.tokenizer.token("account", tin.account_id)
    if tin.payee_account_hash is not None:
        data["payee_account_hash"] = rt.tokenizer.token("payee", tin.payee_account_hash)

    for field in _FREE_TEXT_FIELDS:
        masked, n = mask_pans(data.get(field))
        if n:
            data[field] = masked
            notes.append(f"pan_masked_in_{field}")

    # model_construct skips re-validation: `tin` was validated on the way in and every
    # replaced value above is produced by our own tokenizer.
    return Transaction.model_construct(**data), notes


def normalize_member_event(rt: TenantRuntime, event: MemberEvent) -> MemberEvent:
    if event.tenant_id is not None and str(event.tenant_id) != rt.tenant_id:
        raise TenantMismatch("tenant_id in the payload does not match the authenticated tenant")
    return event
