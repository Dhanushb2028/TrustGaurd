"""Backtesting: measure what a rule (or a whole rule set) would have done on past data.

All measurements use labels as the institution knew them at the end of the window
(services/features/offline.py: training_labels), never the synthetic ground truth,
because that is all a real institution would have. Recall here therefore means
"share of fraud the institution has confirmed", which is the honest denominator.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from services.rule_engine.dsl import RuleDefinition, evaluate_vector
from services.rule_engine.engine import DEFAULT_THRESHOLDS


@dataclass
class LabeledFrame:
    """A feature frame with known labels: y = 1 fraud, 0 legit (unlabeled rows dropped)."""
    frame: pd.DataFrame
    y: np.ndarray
    days: float

    @classmethod
    def build(cls, frame: pd.DataFrame, y: pd.Series) -> "LabeledFrame":
        keep = y.notna().to_numpy()
        f = frame.loc[keep].reset_index(drop=True)
        days = 1.0
        if len(f) and "event_ts" in f.columns:
            days = max(1.0, (f["event_ts"].max() - f["event_ts"].min()).total_seconds() / 86400)
        return cls(f, y[keep].to_numpy(dtype=np.int8), days)

    def __len__(self) -> int:
        return len(self.frame)

    @property
    def n_fraud(self) -> int:
        return int(self.y.sum())

    @property
    def window(self) -> dict[str, Any]:
        if not len(self.frame):
            return {"start": None, "end": None, "days": 0, "transactions": 0, "fraud": 0}
        return {"start": self.frame["event_ts"].min().isoformat(), "end": self.frame["event_ts"].max().isoformat(),
                "days": round(self.days, 1), "transactions": int(len(self.frame)), "fraud": self.n_fraud}


def metrics_for_mask(mask: np.ndarray, lf: LabeledFrame) -> dict[str, Any]:
    tp = int((mask & (lf.y == 1)).sum())
    fp = int((mask & (lf.y == 0)).sum())
    n = tp + fp
    amounts = lf.frame["amount"].to_numpy(dtype=float) if "amount" in lf.frame.columns else np.zeros(len(lf))
    return {
        "alerts": n,
        "true_positives": tp,
        "false_positives": fp,
        "precision": round(tp / n, 4) if n else None,
        "recall": round(tp / lf.n_fraud, 4) if lf.n_fraud else None,
        "alerts_per_day": round(n / lf.days, 2),
        "fraud_dollars_caught": round(float(amounts[mask & (lf.y == 1)].sum()), 2),
        "false_positive_rate": round(fp / max(1, int((lf.y == 0).sum())), 6),
    }


def backtest_rule(definition: dict[str, Any], lf: LabeledFrame, n_samples: int = 5) -> tuple[dict, dict]:
    rd = RuleDefinition.parse(definition)
    mask = evaluate_vector(rd.conditions, lf.frame)
    m = metrics_for_mask(mask, lf)
    cols = [c for c in ("transaction_id", "event_ts", "amount", "transaction_type", "channel") if c in lf.frame.columns]

    def pick(sel: np.ndarray) -> list[dict[str, Any]]:
        rows = lf.frame.loc[sel, cols].sort_values("amount", ascending=False).head(n_samples)
        return [{k: (v.isoformat() if hasattr(v, "isoformat") else (round(float(v), 2) if k == "amount" else v))
                 for k, v in r.items()} for r in rows.to_dict("records")]
    samples = {"caught": pick(mask & (lf.y == 1)), "false_positives": pick(mask & (lf.y == 0))}
    return m, samples


def rule_set_scores(definitions: list[dict[str, Any]], frame: pd.DataFrame) -> np.ndarray:
    score = np.zeros(len(frame), dtype=np.int32)
    for d in definitions:
        rd = RuleDefinition.parse(d)
        score += evaluate_vector(rd.conditions, frame).astype(np.int32) * rd.score
    return np.minimum(score, 100)


def backtest_rule_set(definitions: list[dict[str, Any]], lf: LabeledFrame,
                      thresholds: dict[str, int] | None = None) -> dict[str, Any]:
    """Set-level result: an alert is a score at or above the 'suspicious' threshold
    (the point at which an analyst is asked to look)."""
    t = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    if not definitions:
        return {**metrics_for_mask(np.zeros(len(lf), dtype=bool), lf), "rules": 0}
    s = rule_set_scores(definitions, lf.frame)
    return {**metrics_for_mask(s >= t["suspicious"], lf), "rules": len(definitions)}
