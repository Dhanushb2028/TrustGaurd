"""Feature matrices for TrustGuard's own models.

One builder for both of them (the rule engine's teacher model and the second-opinion
model), so they always see identical inputs: numeric features as floats (NaN when
unknown), booleans as 0/1, and the few categorical features one-hot encoded with a
fixed vocabulary. Column names are stable strings, which is what lets a split in a
tree be translated back into a rule condition ("transaction_type==p2p", "amount").

Protected characteristics are never columns: the feature catalog has none, and this
module refuses any name in the DSL's prohibited list as a second guard.
"""
from __future__ import annotations

from typing import Any, Iterable

import numpy as np
import pandas as pd

from services.features.catalog import FEATURES
from services.rule_engine.dsl import PROHIBITED_FEATURES

ONE_HOT: dict[str, tuple[str, ...]] = {
    "transaction_type": ("card_present", "card_not_present", "p2p", "wire", "ach", "atm", "check_deposit", "bill_pay"),
    "channel": ("pos", "online", "mobile_app", "branch", "atm", "phone"),
    "auth_method": ("chip", "swipe", "contactless", "password", "biometric", "otp"),
    "mcc_risk_category": ("low", "medium", "high"),
}
# Identity-like pass-throughs that never become model inputs.
EXCLUDED = {"mcc", "merchant_country", "direction"}

NUMERIC = [f.name for f in FEATURES if f.dtype in ("int", "float") and f.name not in EXCLUDED]
BOOLS = [f.name for f in FEATURES if f.dtype == "bool" and f.name not in EXCLUDED]


def column_names(exclude: Iterable[str] = ()) -> list[str]:
    ex = set(exclude) | EXCLUDED
    names = [n for n in NUMERIC if n not in ex] + [b for b in BOOLS if b not in ex]
    for cat, values in ONE_HOT.items():
        if cat not in ex:
            names += [f"{cat}=={v}" for v in values]
    bad = {n.split("==")[0] for n in names} & PROHIBITED_FEATURES
    if bad:
        raise ValueError(f"prohibited features in model inputs: {sorted(bad)}")
    return names


def design_matrix(frame: pd.DataFrame, names: list[str]) -> np.ndarray:
    """Rows of `frame` as a float32 matrix with exactly the columns `names`."""
    out = np.full((len(frame), len(names)), np.nan, dtype=np.float32)
    for j, name in enumerate(names):
        if "==" in name:
            feat, val = name.split("==", 1)
            if feat in frame.columns:
                col = frame[feat]
                out[:, j] = np.where(col.isna(), np.nan, (col == val).to_numpy(dtype=float))
            continue
        if name not in frame.columns:
            continue
        col = frame[name]
        if col.dtype == bool or str(col.dtype) == "boolean":
            out[:, j] = col.astype("float64").to_numpy()
        else:
            out[:, j] = pd.to_numeric(col, errors="coerce").to_numpy(dtype=np.float64)
    return out


def row_vector(features: dict[str, Any], names: list[str]) -> np.ndarray:
    """One real-time feature dict as a 1 x n matrix (same encoding as design_matrix)."""
    out = np.full((1, len(names)), np.nan, dtype=np.float32)
    for j, name in enumerate(names):
        if "==" in name:
            feat, val = name.split("==", 1)
            v = features.get(feat)
            if v is not None:
                out[0, j] = 1.0 if v == val else 0.0
            continue
        v = features.get(name)
        if v is None:
            continue
        if isinstance(v, bool):
            out[0, j] = 1.0 if v else 0.0
        else:
            try:
                out[0, j] = float(v)
            except (TypeError, ValueError):
                pass
    return out
