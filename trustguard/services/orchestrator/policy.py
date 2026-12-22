"""Decision policy: combines the rule band (Tier 1) and the second opinion (Tier 2).

| Rule band  | Second opinion               | Autonomy 0-1             | Autonomy 2-3                                   |
|------------|------------------------------|--------------------------|------------------------------------------------|
| approve    | (not run, or QC sample only) | approve                  | approve                                        |
| uncertain  | likely_legit                 | approve_logged           | approve_logged                                 |
| uncertain  | needs_review / likely_fraud  | flag                     | flag                                           |
| suspicious | likely_legit                 | flag                     | flag                                           |
| suspicious | needs_review                 | flag                     | flag                                           |
| suspicious | likely_fraud (conf >= hold)  | flag                     | hold + member outreach                         |
| suspicious | likely_fraud (conf < hold)   | flag                     | flag                                           |
| critical   | any                          | flag_urgent              | hold + member outreach + analyst notified      |
| any        | unavailable (fallback)       | rule-only: uncertain/suspicious -> flag, critical -> flag_urgent (0-1) or hold (2-3) |

Level 0 (observe): the decision is computed and recorded exactly as above, so the
trial measures what TrustGuard *would* do, but nothing is held, no member is
contacted and no case is opened. The trial ROI report reads these decisions.

The worst autonomous action anywhere in this table is a temporary hold plus a
standard "Was this you?" message. There is no autonomous decline.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PolicyDecision:
    action: str          # approve | approve_logged | flag | flag_urgent | hold
    row: str             # which row of the table applied (stored with the decision)
    notify_analyst: bool = False


def decide(band: str, verdict: str | None, confidence: float | None, autonomy_level: int,
           hold_min_confidence: float = 0.8, lm_ran: bool = True, lm_fallback: bool = False) -> PolicyDecision:
    acts = autonomy_level >= 2
    if band == "approve":
        return PolicyDecision("approve", "approve")
    if not lm_ran or lm_fallback or verdict is None:
        if band == "critical":
            return (PolicyDecision("hold", "critical/rule-only", True) if acts
                    else PolicyDecision("flag_urgent", "critical/rule-only"))
        return PolicyDecision("flag", f"{band}/rule-only")
    if band == "critical":
        return (PolicyDecision("hold", "critical/any", True) if acts
                else PolicyDecision("flag_urgent", "critical/any"))
    if band == "uncertain":
        if verdict == "likely_legit":
            return PolicyDecision("approve_logged", "uncertain/likely_legit")
        return PolicyDecision("flag", f"uncertain/{verdict}")
    # suspicious
    if verdict == "likely_fraud" and acts and (confidence or 0) >= hold_min_confidence:
        return PolicyDecision("hold", "suspicious/likely_fraud")
    if verdict == "likely_fraud" and acts:
        return PolicyDecision("flag", "suspicious/likely_fraud(low-confidence)")
    return PolicyDecision("flag", f"suspicious/{verdict}")


POLICY_TABLE = [
    ("approve", "not run", "Approve", "Approve"),
    ("uncertain", "likely_legit", "Approve, log", "Approve, log"),
    ("uncertain", "needs_review / likely_fraud", "Flag to analyst", "Flag to analyst"),
    ("suspicious", "likely_legit / needs_review", "Flag to analyst", "Flag to analyst"),
    ("suspicious", "likely_fraud (high confidence)", "Flag to analyst", "Hold + member outreach"),
    ("critical", "any", "Flag to analyst (urgent)", "Hold + member outreach + analyst notified"),
]
