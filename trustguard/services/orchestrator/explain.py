"""Explanation generator: three layers, built only from what actually fired.

1. one_line   for the alert list
2. analyst    one bullet per fired rule, with the actual values of the signals that rule
              tested next to the member's normal where TrustGuard knows it, plus the
              second opinion's reasoning
3. member     member-safe: no rule names, no scores, no fraud language, friendly tone

Faithfulness: `check_faithful` verifies that every signal an explanation mentions
belongs to a rule that fired. It runs on every explanation in the test suite and is
cheap enough to run in production as an assertion.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from services.features.catalog import FEATURE_INDEX

KIND = {
    "card_not_present": "online purchase", "card_present": "card purchase", "p2p": "transfer", "wire": "wire",
    "ach": "transfer", "atm": "ATM withdrawal", "check_deposit": "check deposit", "bill_pay": "bill payment",
}
LABELS = {
    "amount": "Amount", "amount_zscore_90d": "Amount vs member's normal (std devs)",
    "amount_zscore_mcc_90d": "Amount vs normal for this merchant type (std devs)",
    "amount_ratio_avg_90d": "Amount vs member's average (x)", "is_new_device": "New device",
    "device_member_count": "Members using this device", "is_first_time_merchant": "First time at merchant",
    "merchant_risk_score": "Merchant risk score", "small_amount_count_1h": "Small charges, last hour",
    "cnp_txn_count_10m": "Online card charges, last 10 min", "txn_count_1h": "Transactions, last hour",
    "distance_from_home_km": "Distance from home (km)", "implied_speed_kmh": "Implied travel speed (km/h)",
    "is_impossible_travel": "Impossible travel", "is_new_payee": "First-time payee",
    "payee_member_count": "Members who paid this payee", "payee_global_age_days": "Payee first seen (days ago)",
    "profile_changed_72h": "Profile changed in 72 h", "password_reset_72h": "Password reset in 72 h",
    "hours_since_profile_change": "Hours since profile change", "account_age_days": "Account age (days)",
    "is_duplicate_check_deposit": "Duplicate check", "deposit_sum_72h": "Check deposits, 72 h ($)",
    "graph_component_size": "Linked members", "amount_sum_24h": "Spent, last 24 h ($)",
}
# Where the member's own baseline is known, show it next to the value.
NORMALS = {
    "amount": lambda f: (f"avg ${f['member_avg_amount_90d']:,.2f} over {f.get('member_txn_count_90d') or 0} transactions"
                         if f.get("member_avg_amount_90d") else "no history yet"),
    "amount_zscore_90d": lambda f: "normal is within ±2",
    "amount_ratio_avg_90d": lambda f: "normal is about 1x",
    "distance_from_home_km": lambda f: "most purchases are close to home",
    "device_member_count": lambda f: "normally 1",
    "small_amount_count_1h": lambda f: "normally 0 to 1",
    "payee_member_count": lambda f: "normally 1 to 2",
}


def _fmt(v: Any) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float):
        return f"{v:,.2f}"
    return str(v)


def build(txn: dict[str, Any], features: dict[str, Any], fired: list[dict[str, Any]],
          lm: dict[str, Any] | None, band: str, score: int, action: str) -> dict[str, Any]:
    kind = KIND.get(txn.get("transaction_type", ""), "transaction")
    amount = float(txn["amount"])
    where = f" at {txn['merchant_name']}" if txn.get("merchant_name") else ""

    if fired:
        top = fired[0]["name"]
        more = f" (+{len(fired) - 1} more)" if len(fired) > 1 else ""
        one_line = f"${amount:,.2f} {kind}{where}: {top[0].lower() + top[1:]}{more}"
    else:
        one_line = f"${amount:,.2f} {kind}{where}: no rules fired"

    bullets = []
    for f in fired:
        signals = []
        for name, value in f.get("features", {}).items():
            if name in ("transaction_type", "channel", "mcc_risk_category", "auth_method"):
                continue
            normal = NORMALS.get(name)
            signals.append({"feature": name, "label": LABELS.get(name, FEATURE_INDEX[name].description.rstrip(".")
                                                                   if name in FEATURE_INDEX else name),
                            "value": _fmt(value), "normal": normal(features) if normal else None})
        bullets.append({"rule_id": f["rule_id"], "version": f["version"], "rule": f["name"], "score": f["score"],
                        "severity": f["severity"], "text": f["explanation"], "signals": signals})

    second = None
    if lm and not lm.get("fallback"):
        second = {"verdict": lm["verdict"], "confidence": lm["confidence"], "reasoning": lm["reasoning"],
                  "agrees_with_rules": lm["agrees_with_rules"], "additional_signals": lm.get("additional_signals", [])}

    return {
        "one_line": one_line[:240],
        "analyst": {"score": score, "band": band, "action": action, "rules": bullets, "second_opinion": second,
                    "second_opinion_unavailable": bool(lm and lm.get("fallback"))},
        "member": member_message(txn),
    }


def member_message(txn: dict[str, Any]) -> str:
    kind = KIND.get(txn.get("transaction_type", ""), "transaction")
    where = f" at {txn['merchant_name']}" if txn.get("merchant_name") else ""
    return (f"We noticed a ${float(txn['amount']):,.2f} {kind}{where} that looks different from your usual "
            "activity, so we paused it to keep your account safe. If it was you, just let us know and it "
            "will go through right away.")


def outreach_text(txn: dict[str, Any], institution: str, ts: datetime) -> str:
    """The SMS: short, no links (anti-phishing), a plain YES/NO question."""
    tt = txn.get("transaction_type")
    when = f"{ts:%b} {ts.day}"
    amt = f"${float(txn['amount']):,.2f}"
    if tt in ("p2p", "wire", "ach"):
        what = f"send a {amt} {KIND[tt]} to a new recipient"
    elif tt == "atm":
        what = f"make a {amt} ATM withdrawal"
    elif tt == "check_deposit":
        what = f"deposit a {amt} check"
    else:
        what = f"make a {amt} purchase{(' at ' + txn['merchant_name']) if txn.get('merchant_name') else ''}"
    return f"{institution}: Did you {what} on {when}? Reply YES or NO."


def check_faithful(explanation: dict[str, Any], fired: list[dict[str, Any]]) -> list[str]:
    """Problems if the explanation mentions anything that did not fire."""
    problems = []
    fired_ids = {f["rule_id"] for f in fired}
    fired_feats = {n for f in fired for n in f.get("features", {})}
    for b in explanation["analyst"]["rules"]:
        if b["rule_id"] not in fired_ids:
            problems.append(f"explains rule {b['rule_id']} which did not fire")
        for s in b["signals"]:
            if s["feature"] not in fired_feats:
                problems.append(f"mentions {s['feature']}, not tested by any fired rule")
    if fired and fired[0]["name"][1:].lower() not in explanation["one_line"].lower():
        problems.append("one-line summary does not name the top fired rule")
    if not fired and "no rules fired" not in explanation["one_line"]:
        problems.append("one-line summary implies a rule fired")
    member = explanation["member"].lower()
    for word in ("fraud", "score", "rule", "risk", "suspicious", "flag"):
        if word in member:
            problems.append(f"member message uses internal language: '{word}'")
    return problems
