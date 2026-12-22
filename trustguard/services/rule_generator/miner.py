"""Deterministic rule miner.

Two jobs:
  * it produces the candidate rules (with measured precision, recall and volume)
    that go into the data profile sent to the rule-generation model, so the model
    reasons from real statistics instead of guessing; and
  * in offline / mock mode it *is* the generator: its rules go straight to the
    approval queue, so the whole system works with no API key.

Method: sequential covering. Candidate conditions ("atoms") are built from the
features that matter most for this institution (by mean |SHAP| from a gradient-
boosted model, see profile.py) at thresholds taken from the fraud distribution.
A rule grows greedily from the best single atom by adding up to two more atoms
while precision improves and enough confirmed fraud is still covered. The fraud
it covers is then removed and the next rule is mined. Deterministic for a given
input: no randomness anywhere.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from services.features.catalog import FEATURE_INDEX
from services.rule_generator.backtest import LabeledFrame

# Plain-English phrases for rule names and explanations (analyst-facing).
# value phrasing: {v} is the threshold.
PHRASES: dict[str, dict[str, str]] = {
    "amount": {"gte": "amount of ${v:,.0f} or more", "tpl": "${amount}"},
    "amount_zscore_90d": {"gte": "amount far above the member's normal (z ≥ {v:.1f})",
                          "tpl": "{amount_zscore_90d:.1f} standard deviations above this member's normal spending"},
    "amount_zscore_mcc_90d": {"gte": "amount far above normal for this kind of merchant (z ≥ {v:.1f})",
                              "tpl": "{amount_zscore_mcc_90d:.1f} standard deviations above normal for this merchant type"},
    "amount_ratio_avg_90d": {"gte": "amount at least {v:.1f}x the member's average",
                             "tpl": "{amount_ratio_avg_90d:.1f}x the member's average transaction"},
    "is_new_device": {"eq": "a device never seen on this account", "tpl": "made from a device never seen before"},
    "device_member_count": {"gte": "a device shared by {v:.0f}+ members",
                            "tpl": "on a device used by {device_member_count} members"},
    "is_first_time_merchant": {"eq": "first purchase at this merchant", "tpl": "the first time at this merchant"},
    "merchant_risk_score": {"gte": "a merchant with elevated fraud history (risk ≥ {v:.2f})",
                            "tpl": "at a merchant with risk score {merchant_risk_score:.2f}"},
    "small_amount_count_1h": {"gte": "{v:.0f}+ small charges in the last hour",
                              "tpl": "{small_amount_count_1h} small charges in the past hour"},
    "cnp_txn_count_10m": {"gte": "{v:.0f}+ online card charges in 10 minutes",
                          "tpl": "{cnp_txn_count_10m} online card charges in 10 minutes"},
    "txn_count_1h": {"gte": "{v:.0f}+ transactions in the last hour", "tpl": "{txn_count_1h} transactions in the past hour"},
    "txn_count_10m": {"gte": "{v:.0f}+ transactions in 10 minutes", "tpl": "{txn_count_10m} transactions in 10 minutes"},
    "amount_sum_24h": {"gte": "${v:,.0f}+ spent in 24 hours", "tpl": "${amount_sum_24h} spent in the past 24 hours"},
    "amount_sum_1h": {"gte": "${v:,.0f}+ spent in the last hour", "tpl": "${amount_sum_1h} spent in the past hour"},
    "amount_sum_10m": {"gte": "${v:,.0f}+ spent in 10 minutes", "tpl": "${amount_sum_10m} spent in 10 minutes"},
    "amount_sum_7d": {"gte": "${v:,.0f}+ spent in 7 days", "tpl": "${amount_sum_7d} spent in the past 7 days"},
    "txn_count_24h": {"gte": "{v:.0f}+ transactions in 24 hours", "tpl": "{txn_count_24h} transactions in 24 hours"},
    "txn_count_7d": {"gte": "{v:.0f}+ transactions in 7 days", "tpl": "{txn_count_7d} transactions in 7 days"},
    "distance_from_last_txn_km": {"gte": "{v:,.0f}+ km from the previous purchase",
                                  "tpl": "{distance_from_last_txn_km:,.0f} km from the previous purchase"},
    "channel_switch_count_24h": {"gte": "{v:.0f}+ channel switches in 24 hours",
                                 "tpl": "{channel_switch_count_24h} channel switches in 24 hours"},
    "distinct_channels_1h": {"gte": "{v:.0f}+ channels in the last hour", "tpl": "{distinct_channels_1h} channels used in the past hour"},
    "payee_age_days": {"lte": "a payee added {v:.0f} days ago or less", "tpl": "to a payee added {payee_age_days:.0f} days ago"},
    "device_age_days": {"lte": "a device first seen {v:.0f} days ago or less", "tpl": "from a device first seen {device_age_days:.0f} days ago"},
    "check_deposit_sum_7d": {"gte": "${v:,.0f}+ in check deposits in 7 days", "tpl": "after ${check_deposit_sum_7d} in check deposits this week"},
    "distance_from_home_km": {"gte": "{v:,.0f}+ km from home", "tpl": "{distance_from_home_km:,.0f} km from home"},
    "implied_speed_kmh": {"gte": "travel faster than {v:,.0f} km/h since the last purchase",
                          "tpl": "an implied travel speed of {implied_speed_kmh:,.0f} km/h"},
    "is_impossible_travel": {"eq": "impossible travel between purchases", "tpl": "physically impossible travel since the last purchase"},
    "is_new_payee": {"eq": "a first-time payee", "tpl": "to a payee this member has never paid"},
    "payee_member_count": {"gte": "a payee receiving from {v:.0f}+ members",
                           "tpl": "to a payee that {payee_member_count} different members have paid"},
    "payee_new_member_count_7d": {"gte": "a payee with {v:.0f}+ new senders this week",
                                  "tpl": "to a payee that gained {payee_new_member_count_7d} new senders this week"},
    "payee_global_age_days": {"lte": "a payee first seen {v:.0f} days ago or less",
                              "tpl": "to a payee first seen {payee_global_age_days:.0f} days ago"},
    "profile_changed_72h": {"eq": "a profile change in the last 72 hours", "tpl": "after a profile change in the past 72 hours"},
    "password_reset_72h": {"eq": "a password reset in the last 72 hours", "tpl": "after a password reset in the past 72 hours"},
    "email_changed_72h": {"eq": "an email change in the last 72 hours", "tpl": "after the email address changed"},
    "phone_changed_72h": {"eq": "a phone change in the last 72 hours", "tpl": "after the phone number changed"},
    "hours_since_profile_change": {"lte": "within {v:.0f} hours of a profile change",
                                   "tpl": "{hours_since_profile_change:.0f} hours after a profile change"},
    "account_age_days": {"lte": "an account {v:.0f} days old or less", "tpl": "on an account {account_age_days:.0f} days old"},
    "is_duplicate_check_deposit": {"eq": "a duplicate check deposit", "tpl": "a check matching one already deposited"},
    "deposit_sum_72h": {"gte": "${v:,.0f}+ in check deposits in 72 hours",
                        "tpl": "after ${deposit_sum_72h} in check deposits in 72 hours"},
    "check_deposit_count_7d": {"gte": "{v:.0f}+ check deposits this week", "tpl": "{check_deposit_count_7d} check deposits this week"},
    "graph_component_size": {"gte": "linked to {v:.0f}+ members through devices or payees",
                             "tpl": "from a member linked to {graph_component_size} others through devices or payees"},
    "is_new_channel": {"eq": "a channel the member has never used", "tpl": "through a channel this member has never used"},
    "is_night": {"eq": "overnight", "tpl": "overnight"},
    "hour_of_day_rarity": {"gte": "at an unusual hour for this member", "tpl": "at an hour this member rarely transacts"},
    "minutes_since_last_txn": {"lte": "{v:.0f} minutes or less after the previous transaction",
                               "tpl": "{minutes_since_last_txn:.0f} minutes after the previous transaction"},
}
CATEGORICAL_PHRASE = {
    "transaction_type": {"card_not_present": "an online card purchase", "card_present": "an in-person card purchase",
                         "p2p": "a P2P transfer", "wire": "a wire", "ach": "an ACH transfer", "atm": "an ATM withdrawal",
                         "check_deposit": "a check deposit", "bill_pay": "a bill payment"},
    "channel": {"online": "online", "mobile_app": "in the mobile app", "pos": "at a point of sale", "branch": "at a branch",
                "atm": "at an ATM", "phone": "by phone"},
    "auth_method": {"swipe": "with a magnetic-stripe swipe", "chip": "with chip", "contactless": "contactless",
                    "password": "with a password", "otp": "with a one-time code", "biometric": "with biometrics"},
    "mcc_risk_category": {"high": "at a high-risk merchant category", "medium": "at a medium-risk merchant category"},
}
# Features whose fraud signal is "low value" rather than "high value".
LOW_IS_RISKY = {"account_age_days", "payee_global_age_days", "hours_since_profile_change", "minutes_since_last_txn",
                "payee_age_days", "device_age_days"}
# Never mined: pure pass-throughs that make rules about "who" rather than "what happened".
NOT_MINED = {"merchant_country", "mcc", "local_hour", "direction", "days_since_first_txn",
             # Describe the member or merchant rather than this transaction; rules on them read as
             # "people who spend a lot" (a wealth proxy) instead of "this looks unlike them".
             "member_avg_amount_90d", "member_txn_count_90d", "merchant_txn_count"}
MAX_ATOM_COVERAGE = 0.25  # a condition true for more than a quarter of all transactions does not discriminate

TYPOLOGY_HINTS: list[tuple[set[str], str]] = [
    ({"small_amount_count_1h", "cnp_txn_count_10m"}, "card_testing"),
    ({"is_impossible_travel", "implied_speed_kmh"}, "impossible_travel"),
    ({"password_reset_72h", "profile_changed_72h", "email_changed_72h", "phone_changed_72h",
      "hours_since_profile_change"}, "account_takeover"),
    ({"is_duplicate_check_deposit", "check_deposit_count_7d", "deposit_sum_72h"}, "check_fraud"),
    ({"payee_member_count", "payee_new_member_count_7d", "graph_component_size", "device_member_count"}, "money_mule"),
    ({"distance_from_home_km"}, "stolen_card"),
    ({"is_new_payee", "payee_global_age_days"}, "scam_payment"),
    ({"account_age_days"}, "synthetic_identity"),
]


@dataclass(frozen=True)
class Atom:
    feature: str
    op: str
    value: Any

    def node(self) -> dict[str, Any]:
        v = self.value
        if isinstance(v, float) and FEATURE_INDEX[self.feature].dtype == "int":
            v = int(round(v))
        elif isinstance(v, float):
            v = round(v, 2)
        return {"feature": self.feature, "op": self.op, "value": v}

    def phrase(self) -> str:
        if self.feature in CATEGORICAL_PHRASE:
            base = CATEGORICAL_PHRASE[self.feature].get(self.value, f"{self.feature} {self.value}")
            return f"not {base}" if self.op == "neq" else base
        if self.op == "eq" and self.value is False:
            p = PHRASES.get(self.feature, {}).get("eq")
            return f"not {p}" if p else f"{self.feature.replace('_', ' ')} is false"
        p = PHRASES.get(self.feature, {})
        key = self.op if self.op in p else ("eq" if self.op == "eq" else None)
        if key and key in p:
            try:
                return p[key].format(v=self.value)
            except (ValueError, TypeError):
                return p[key]
        sym = {"gte": "≥", "lte": "≤", "eq": "=", "neq": "≠"}[self.op]
        return f"{self.feature.replace('_', ' ')} {sym} {self.value}"

    def mask(self, frame: pd.DataFrame) -> np.ndarray:
        s = frame[self.feature]
        if self.op == "eq":
            return (s == self.value).fillna(False).to_numpy(dtype=bool)
        if self.op == "neq":
            return ((s != self.value) & s.notna()).to_numpy(dtype=bool)
        num = pd.to_numeric(s, errors="coerce")
        out = num >= self.value if self.op == "gte" else num <= self.value
        return out.fillna(False).to_numpy(dtype=bool)


def nice_number(v: float, integer: bool = False) -> float:
    """Round a threshold to something an analyst would write: 2 significant figures."""
    if v == 0 or not np.isfinite(v):
        return float(v)
    if integer:
        v = float(round(v))
        if abs(v) < 20:
            return v
    mag = 10 ** (np.floor(np.log10(abs(v))) - 1)
    out = float(np.round(v / mag) * mag)
    return float(round(out)) if integer or abs(out) >= 10 else round(out, 2)


def wilson_lower(tp: int, n: int, z: float = 1.64) -> float:
    """Conservative (90% one-sided) lower bound on precision; small samples are discounted."""
    if n == 0:
        return 0.0
    p = tp / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    r = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return float(max(0.0, (c - r) / d))


def candidate_atoms(lf: LabeledFrame, features: list[str]) -> list[Atom]:
    f, y = lf.frame, lf.y
    atoms: list[Atom] = []
    base = max(lf.n_fraud / max(1, len(lf)), 1e-6)
    for name in features:
        if name not in f.columns or name in NOT_MINED or name not in FEATURE_INDEX:
            continue
        dtype = FEATURE_INDEX[name].dtype
        col = f[name]
        if dtype == "bool":
            m = (col == True).fillna(False).to_numpy(dtype=bool)  # noqa: E712
            if m.sum() and m.mean() <= MAX_ATOM_COVERAGE and (y[m].mean() / base) > 2:
                atoms.append(Atom(name, "eq", True))
        elif dtype == "str":
            for val, cnt in col.value_counts().head(10).items():
                m = (col == val).to_numpy(dtype=bool)
                if cnt >= 20 and m.mean() <= 0.5 and y[m].mean() / base > 2:
                    atoms.append(Atom(name, "eq", str(val)))
        else:
            fraud_vals = pd.to_numeric(col[y == 1], errors="coerce").dropna()
            if len(fraud_vals) < 5:
                continue
            low = name in LOW_IS_RISKY
            qs = (0.75, 0.5, 0.25)  # thresholds that keep 75%, 50%, 25% of the fraud cases
            for q in qs:
                v = float(fraud_vals.quantile(1 - q if low else q))
                if not np.isfinite(v):
                    continue
                v = nice_number(v, integer=dtype == "int")
                atom = Atom(name, "lte" if low else "gte", v)
                m = atom.mask(f)
                if m.sum() >= 5 and m.mean() <= MAX_ATOM_COVERAGE and y[m].mean() / base > 2:
                    atoms.append(atom)
    # Drop exact duplicates while keeping order.
    seen, out = set(), []
    for a in atoms:
        if a not in seen:
            seen.add(a)
            out.append(a)
    return out


@dataclass
class MinedRule:
    atoms: list[Atom]
    precision: float
    recall: float
    covered_fraud: int
    alerts: int
    precision_lb: float = 0.0


def _score(tp: int, n: int, total_fraud: int, min_tp: int) -> float:
    if n == 0 or tp < min_tp:
        return -1.0
    p, r = tp / n, tp / max(1, total_fraud)
    # F-beta with beta=0.5: precision matters more than recall for a rule analysts must review.
    b2 = 0.25
    return (1 + b2) * p * r / (b2 * p + r) if (p + r) else 0.0


def mine_rules(lf: LabeledFrame, features: list[str], max_rules: int = 12, max_atoms: int = 3,
               min_fraud: int = 6, max_alerts_per_day: float = 25.0,
               exclude_fingerprints: set[str] | None = None,
               initial_remaining: np.ndarray | None = None) -> list[MinedRule]:
    atoms = candidate_atoms(lf, features)
    if not atoms or lf.n_fraud == 0:
        return []
    masks = {a: a.mask(lf.frame) for a in atoms}
    y = lf.y.astype(bool)
    # initial_remaining: fraud that still needs covering (for updates: fraud the live rules miss).
    remaining = y.copy() if initial_remaining is None else (y & initial_remaining)
    total = int(y.sum())
    rules: list[MinedRule] = []
    exclude = exclude_fingerprints or set()
    for _ in range(max_rules):
        best: tuple[float, list[Atom], np.ndarray] | None = None
        for a in atoms:
            m = masks[a]
            s = _score(int((m & remaining).sum()), int(m.sum()), int(remaining.sum()), min_fraud)
            if best is None or s > best[0]:
                best = (s, [a], m)
        if best is None or best[0] <= 0:
            break
        score, chosen, mask = best
        while len(chosen) < max_atoms:
            improved = None
            for a in atoms:
                if any(c.feature == a.feature for c in chosen):
                    continue
                m = mask & masks[a]
                s = _score(int((m & remaining).sum()), int(m.sum()), int(remaining.sum()), min_fraud)
                if s > score * 1.02 and (improved is None or s > improved[0]):
                    improved = (s, a, m)
            if improved is None:
                break
            score, a, mask = improved
            chosen.append(a)
        # Volume guard: tighten until under the alert budget, or give up on this rule.
        n = int(mask.sum())
        tp_all = int((mask & y).sum())
        key = frozenset((c.feature, c.op, str(c.value)) for c in chosen)
        if n / lf.days > max_alerts_per_day or str(sorted(key)) in exclude:
            remaining &= ~mask
            continue
        lb = wilson_lower(tp_all, n)
        if lb < 0.05:  # not convincingly better than noise
            remaining &= ~mask
            continue
        rules.append(MinedRule(chosen, tp_all / n if n else 0.0, tp_all / total, int((mask & remaining).sum()), n, lb))
        remaining &= ~mask
        if remaining.sum() < min_fraud:
            break
    return rules


def atom_signature(conditions: dict[str, Any]) -> str:
    leaves = conditions.get("all", []) if isinstance(conditions, dict) else []
    key = frozenset((c.get("feature"), c.get("op"), str(float(c["value"]) if isinstance(c.get("value"), (int, float))
                                                         and not isinstance(c.get("value"), bool) else c.get("value")))
                    for c in leaves if isinstance(c, dict) and "feature" in c)
    return str(sorted(key))


def typology_for(features: set[str]) -> str:
    for keys, name in TYPOLOGY_HINTS:
        if features & keys:
            return name
    return "general"


def score_for_precision(p: float) -> tuple[int, str]:
    """Rule weight from measured precision: the more often it is right, the more it counts."""
    if p >= 0.6:
        return 80, "critical"
    if p >= 0.3:
        return 55, "high"
    if p >= 0.1:
        return 35, "medium"
    return 25, "low"


def to_definition(rule_id: str, mined: MinedRule) -> dict[str, Any]:
    feats = {a.feature for a in mined.atoms}
    score, severity = score_for_precision(mined.precision_lb or mined.precision)
    phrases = [a.phrase() for a in mined.atoms]
    # Lead with the kind of transaction when there is one: "A P2P transfer, first-time payee, ..."
    phrases.sort(key=lambda p: 0 if any(p == v for v in CATEGORICAL_PHRASE["transaction_type"].values()) else 1)
    parts = [p[5:] if p.startswith("with ") else p for p in phrases]
    name = parts[0][0].upper() + parts[0][1:]
    if len(parts) == 2:
        name += " and " + parts[1]
    elif len(parts) > 2:
        name += ", " + ", ".join(parts[1:-1]) + " and " + parts[-1]
    name = name[:120]
    tpl_parts = []
    for a in mined.atoms:
        if a.feature in CATEGORICAL_PHRASE:
            continue
        tpl = PHRASES.get(a.feature, {}).get("tpl")
        tpl_parts.append(tpl if tpl else f"{a.feature.replace('_', ' ')} {{{a.feature}}}")
    kind = next((CATEGORICAL_PHRASE[a.feature].get(a.value) for a in mined.atoms if a.feature == "transaction_type"), None)
    lead = f"This ${{amount}} {kind[3:] if kind and kind.startswith('an ') else (kind[2:] if kind and kind.startswith('a ') else 'transaction')}"
    template = lead + (" was " + ", ".join(tpl_parts) if tpl_parts else " matched this rule") + "."
    return {
        "id": rule_id,
        "name": name if len(name) >= 3 else f"Rule {rule_id}",
        "description": "Flags " + "; ".join(phrases) + ".",
        "severity": severity,
        "score": score,
        "typology": typology_for(feats),
        "conditions": {"all": [a.node() for a in mined.atoms]},
        "explanation_template": template,
        "rationale": (f"Mined from this institution's confirmed fraud: on the training window it matched "
                      f"{mined.alerts} transactions, {round(mined.precision * 100)}% of them confirmed fraud, "
                      f"covering {round(mined.recall * 100)}% of all confirmed fraud (conservative precision "
                      f"estimate {round(mined.precision_lb * 100)}%, which sets its score). "
                      "Each condition was kept only because it raised precision."),
    }
