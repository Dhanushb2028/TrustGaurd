"""Per-institution operating settings (thresholds, outreach, graduation targets).

Stored in tenant_settings.settings (writable by the data plane, audited). Plan tier and
autonomy level are NOT here: they live on tenants and only the control plane may change
them, under the plan cap enforced by the database.
"""
from __future__ import annotations

import copy
from typing import Any

from services.rule_engine.engine import validate_thresholds

DEFAULTS: dict[str, Any] = {
    "band_thresholds": {"uncertain": 25, "suspicious": 50, "critical": 80},
    # Tier 2 runs for these bands, plus a deterministic QC sample of everything else.
    "second_opinion_bands": ["uncertain", "suspicious", "critical"],
    "qc_sample_rate": 0.02,
    # At Level 2+, a suspicious transaction is held only if the second opinion says
    # likely_fraud with at least this confidence ("high-confidence fraud").
    "hold_min_confidence": 0.8,
    "sla_hours": {"normal": 24, "urgent": 2},
    # A member's new alerts join their open case from the last N hours instead of opening
    # another case and sending another message (no message storms during a burst).
    "case_grouping_hours": 24,
    "outreach": {"channel": "sms", "reply_window_minutes": 30},
    "block_card_on_no": True,
    "max_alerts_per_day": 40,
    "target_precision": 0.3,
    "analyst_team_size": 2,
    "graduation": {
        "window_days": 30,
        "min_reviewed_decisions": 500,
        "min_precision_autonomous": 0.90,
        "min_analyst_agreement": 0.95,
    },
    "learning": {"labels_per_update": 25, "auto_update": True},
    "notifications": {"notify_admins_on_downgrade": True, "notify_on_critical": True},
    "retention_days": 2555,
    "baseline": {
        # The institution's current method, for the trial ROI comparison. Defaults model
        # a typical static-threshold setup at a small credit union; each institution
        # replaces these with its real alert rules (or uploads its real alert log).
        "description": "Static thresholds: card amount of $2,500 or more, any wire of $10,000 or more, "
                       "foreign card-present purchase, or 8+ transactions in an hour",
        "card_amount": 2500, "wire_amount": 10000, "foreign_card_present": True, "txn_count_1h": 8,
    },
}


def merged(stored: dict[str, Any] | None) -> dict[str, Any]:
    out = copy.deepcopy(DEFAULTS)
    for k, v in (stored or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = {**out[k], **v}
        else:
            out[k] = v
    return out


def validate_update(patch: dict[str, Any]) -> dict[str, Any]:
    """Validate a partial settings update from the console; returns the cleaned patch."""
    allowed = set(DEFAULTS)
    unknown = set(patch) - allowed
    if unknown:
        raise ValueError(f"unknown settings {sorted(unknown)}")
    out: dict[str, Any] = {}
    for k, v in patch.items():
        if k == "band_thresholds":
            out[k] = validate_thresholds(v)
        elif k in ("qc_sample_rate", "hold_min_confidence", "target_precision"):
            if not isinstance(v, (int, float)) or not 0 <= v <= 1:
                raise ValueError(f"{k} must be between 0 and 1")
            out[k] = float(v)
        elif k in ("max_alerts_per_day", "analyst_team_size", "retention_days", "case_grouping_hours"):
            if not isinstance(v, int) or isinstance(v, bool) or v < 1:
                raise ValueError(f"{k} must be a positive integer")
            out[k] = v
        elif k == "second_opinion_bands":
            if not isinstance(v, list) or not set(v) <= {"approve", "uncertain", "suspicious", "critical"}:
                raise ValueError("second_opinion_bands must list bands")
            out[k] = v
        elif k == "block_card_on_no":
            out[k] = bool(v)
        elif isinstance(DEFAULTS[k], dict):
            if not isinstance(v, dict) or set(v) - set(DEFAULTS[k]):
                raise ValueError(f"{k} has unknown keys")
            out[k] = v
        else:
            out[k] = v
    return out
