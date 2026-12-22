"""Deterministic second opinion used only by unit tests of the decision policy.
Not part of the product: production uses each institution's own Sentinel model."""
from __future__ import annotations

import time
from typing import Any

from services.small_lm.second_opinion import SecondOpinion


class HeuristicSecondOpinion:
    """Deterministic stand-in with the same contract. It weighs independent risk signals
    the way an experienced analyst would on a first look, and it is honest about being a
    heuristic: its model name says so on every decision record."""

    name = "test-heuristic"

    RISK = (
        ("is_impossible_travel", lambda v: v is True, 0.35, "physically impossible travel"),
        ("password_reset_72h", lambda v: v is True, 0.2, "recent password reset"),
        ("profile_changed_72h", lambda v: v is True, 0.2, "recent profile change"),
        ("is_new_device", lambda v: v is True, 0.15, "new device"),
        ("is_duplicate_check_deposit", lambda v: v is True, 0.35, "duplicate check"),
        ("device_member_count", lambda v: v is not None and v >= 3, 0.2, "device shared by several members"),
        ("payee_member_count", lambda v: v is not None and v >= 4, 0.2, "payee paid by many members"),
        ("small_amount_count_1h", lambda v: v is not None and v >= 4, 0.25, "burst of small charges"),
        ("amount_zscore_90d", lambda v: v is not None and v >= 4, 0.2, "amount far above normal"),
        ("distance_from_home_km", lambda v: v is not None and v >= 500, 0.1, "far from home"),
        ("is_new_payee", lambda v: v is True, 0.1, "first-time payee"),
        ("account_age_days", lambda v: v is not None and v < 60, 0.1, "new account"),
        ("graph_component_size", lambda v: v is not None and v >= 4, 0.15, "linked to several members"),
    )
    SAFE = (
        ("member_txn_count_90d", lambda v: v is not None and v >= 60, 0.1),
        ("is_first_time_merchant", lambda v: v is False, 0.05),
        ("is_new_device", lambda v: v is False, 0.05),
        ("amount_zscore_90d", lambda v: v is not None and v < 1.5, 0.15),
    )

    def review(self, payload: dict[str, Any], budget_ms: float, features: dict[str, Any] | None = None) -> SecondOpinion:
        t0 = time.perf_counter()
        sig = payload.get("signals", {})
        risk, found = 0.0, []
        for k, test, w, label in self.RISK:
            if test(sig.get(k)):
                risk += w
                found.append(label)
        safe = sum(w for k, test, w in self.SAFE if test(sig.get(k)))
        p = max(0.0, min(1.0, 0.15 + risk - safe))
        band = payload.get("rule_engine", {}).get("band", "approve")
        if p >= 0.6:
            verdict, conf = "likely_fraud", min(0.95, 0.55 + p / 2.5)
        elif p <= 0.25:
            verdict, conf = "likely_legit", min(0.9, 0.6 + (0.25 - p))
        else:
            verdict, conf = "needs_review", 0.5 + abs(p - 0.42)
        rule_concern = band in ("suspicious", "critical")
        agrees = (verdict == "likely_fraud") == rule_concern if verdict != "needs_review" else rule_concern
        names = [r["name"] for r in payload.get("rule_engine", {}).get("fired_rules", [])]
        if verdict == "likely_fraud":
            reasoning = (f"Several independent risk signals line up: {', '.join(found[:4])}. "
                         "Together they fit a known fraud pattern rather than a one-off change in habits.")
        elif verdict == "likely_legit":
            reasoning = ("The activity is broadly consistent with this member's history"
                         + (f"; the rule concern ({names[0]}) is not backed by other risk signals." if names else ".")
                         + " A cautious approve is reasonable.")
        else:
            reasoning = ("The signals are mixed" + (f" ({', '.join(found[:3])})" if found else "")
                         + ". A person should look before anything is decided.")
        extra = [f for f in found if not any(f.split()[0] in n.lower() for n in names)][:4]
        return SecondOpinion(verdict, round(conf, 3), reasoning, agrees, extra, self.name,
                             (time.perf_counter() - t0) * 1e3)


