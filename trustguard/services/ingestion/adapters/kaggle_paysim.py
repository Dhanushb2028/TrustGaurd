"""Adapter for the PaySim synthetic mobile payments dataset.

PaySim simulates a month of Mobile Money Service transactions. Each row is one
step (= one hour); steps run from 0 to 743 (744 hours = 31 days).

Column mapping
--------------
step            → timestamp: PAYSIM_EPOCH + timedelta(hours=step)
nameOrig        → member_id (already a surrogate like "C1231006815") and account_id
nameDest        → payee_account (tokenised downstream)
amount          → amount
type            → transaction_type and channel (see TYPE_MAP)
isFraud         → label; fraud rows get label_source="chargeback" and
                   label_timestamp = event_time + 30 days
isFlaggedFraud  → IGNORED. This is the dataset's own built-in rule output and
                   would leak ground truth into the import if used as a label.

No card, device, IP or auth_method data exists in PaySim; those fields are left empty.

oldbalanceOrg, newbalanceOrig, oldbalanceDest, newbalanceDest are not part of the
TrustGuard feature set and are silently ignored.

Transaction IDs are derived deterministically from (step, nameOrig, nameDest,
amount) so a re-import of the same file is idempotent.
"""
from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from services.ingestion.adapters.base import TransactionSourceAdapter

# Columns required for a row to be valid PaySim data.
PAYSIM_REQUIRED: frozenset[str] = frozenset({
    "step", "type", "amount", "nameOrig", "oldbalanceOrg", "newbalanceOrig",
    "nameDest", "oldbalanceDest", "newbalanceDest", "isFraud", "isFlaggedFraud",
})

# The simulation starts at this instant. Step 0 = hour 0.
PAYSIM_EPOCH: datetime = datetime(2024, 1, 1, tzinfo=timezone.utc)

_FRAUD_LABEL_LAG = timedelta(days=30)

# PaySim type → (transaction_type, channel, direction)
# direction "credit" is set explicitly for CASH_IN; all others default to "debit".
TYPE_MAP: dict[str, tuple[str, str, str | None]] = {
    "TRANSFER": ("wire",          "online",  None),
    "PAYMENT":  ("bill_pay",      "online",  None),
    "CASH_OUT": ("atm",           "atm",     None),
    "CASH_IN":  ("ach",           "branch",  "credit"),
    "DEBIT":    ("card_present",  "pos",     None),
}

# PaySim amount column is a float without a fixed precision; cap to 2 dp.
_AMT_CTX = Decimal("0.01")


def _txn_id(step: str, name_orig: str, name_dest: str, amount: str) -> str:
    """Deterministic transaction ID, stable across re-imports of the same file."""
    key = f"{step}:{name_orig}:{name_dest}:{amount}"
    return "ps-" + hashlib.sha256(key.encode()).hexdigest()[:20]


class PaySimAdapter(TransactionSourceAdapter):
    """Maps one PaySim CSV row to the TrustGuard canonical schema.

    ``sample_members`` is an optional frozenset of nameOrig values to include.
    If set, rows whose nameOrig is not in the set are skipped (the import service
    sets this after its first-pass sampling).
    """

    name = "kaggle_paysim"

    def __init__(self, sample_members: frozenset[str] | None = None) -> None:
        self._sample = sample_members

    def to_canonical(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Map a PaySim row to canonical fields.

        Returns an empty dict (or a dict with just a sentinel key) if this row
        should be skipped due to member sampling; callers should discard empty
        dicts. Otherwise returns the canonical mapping with None values stripped.
        """
        name_orig = str(record.get("nameOrig", "")).strip()

        # ----- member sampling filter ------------------------------------
        if self._sample is not None and name_orig not in self._sample:
            return {}   # caller skips this row

        # ----- timestamp -------------------------------------------------
        try:
            step = int(float(str(record.get("step", 0))))
            ts = PAYSIM_EPOCH + timedelta(hours=step)
        except (ValueError, TypeError):
            ts = PAYSIM_EPOCH

        # ----- type → transaction_type / channel / direction ------------
        type_raw = str(record.get("type", "")).strip().upper()
        txn_type, channel, direction = TYPE_MAP.get(type_raw, ("wire", "online", None))

        # ----- amount ----------------------------------------------------
        try:
            amount = Decimal(str(record.get("amount", "0"))).quantize(_AMT_CTX)
        except Exception:  # noqa: BLE001
            amount = None

        # ----- payee account --------------------------------------------
        name_dest = str(record.get("nameDest", "")).strip()

        # ----- label (isFlaggedFraud is ignored per spec) ----------------
        is_fraud_raw = str(record.get("isFraud", "0")).strip()
        is_fraud = is_fraud_raw in ("1", "1.0", "True", "true")
        if is_fraud:
            label = "fraud"
            label_source = "chargeback"
            label_ts = ts + _FRAUD_LABEL_LAG
        else:
            label = "unknown"
            label_source = None
            label_ts = None

        # ----- step column value as string for the txn_id hash ----------
        step_str = str(record.get("step", "0")).strip()
        amt_str = str(record.get("amount", "0")).strip()

        out: dict[str, Any] = {
            "transaction_id": _txn_id(step_str, name_orig, name_dest, amt_str),
            "member_id":      name_orig,
            "account_id":     name_orig,  # tokenised by normalize_transaction
            "timestamp":      ts.isoformat(),
            "amount":         amount,
            "currency":       "USD",
            "transaction_type": txn_type,
            "channel":        channel,
            "label":          label,
        }
        if direction:
            out["direction"] = direction
        if name_dest:
            out["payee_account"] = name_dest   # tokenised by normalize_transaction
        if label_source:
            out["label_source"] = label_source
            out["label_timestamp"] = label_ts.isoformat()

        return {k: v for k, v in out.items() if v is not None}
