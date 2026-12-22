"""Performance dashboard, drift indicators, independence curve and the trial ROI report.

Every number is computed from decisions and labels in the database; nothing is
estimated except where a function says so explicitly (analyst hours saved needs a
minutes-per-review assumption, shown next to the figure in the console).

Label semantics: "fraud" and "legit" are what the institution knows (analyst
decisions, member confirmations, chargebacks). Transactions without a label are
unknown, not legitimate, so precision only counts decisions whose outcome is known.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np

from services.common.db import Database

FLAG_ACTIONS = ("flag", "flag_urgent", "hold")


def _window(conn: Any, tid: str, days: int) -> tuple[datetime, datetime]:
    """Windows end at the latest transaction, so a replayed demo data set reads naturally."""
    row = conn.execute("SELECT max(txn_ts) AS m FROM decisions WHERE tenant_id = %s", (tid,)).fetchone()
    end = row["m"] or datetime.now(timezone.utc)
    return end - timedelta(days=days), end + timedelta(seconds=1)


def psi(expected: np.ndarray, actual: np.ndarray, bins: int = 10) -> float | None:
    """Population stability index between two samples (quantile bins from `expected`)."""
    expected, actual = expected[~np.isnan(expected)], actual[~np.isnan(actual)]
    if len(expected) < 50 or len(actual) < 50:
        return None
    edges = np.unique(np.quantile(expected, np.linspace(0, 1, bins + 1)))
    if len(edges) < 3:
        return 0.0
    e = np.histogram(np.clip(expected, edges[0], edges[-1]), edges)[0] / len(expected)
    a = np.histogram(np.clip(actual, edges[0], edges[-1]), edges)[0] / len(actual)
    e, a = np.clip(e, 1e-4, None), np.clip(a, 1e-4, None)
    return round(float(np.sum((a - e) * np.log(a / e))), 4)


DRIFT_FEATURES = ("amount", "amount_zscore_90d", "txn_count_24h", "distance_from_home_km", "merchant_risk_score")


def dashboard(db: Database, tid: str, days: int = 30, minutes_per_review: float = 6.0) -> dict[str, Any]:
    with db.tenant_tx(tid) as conn:
        start, end = _window(conn, tid, days)
        tot = conn.execute(
            """
            SELECT count(*) AS decisions,
              count(*) FILTER (WHERE d.action IN ('flag','flag_urgent','hold')) AS alerts,
              count(*) FILTER (WHERE d.action = 'hold') AS holds,
              count(*) FILTER (WHERE d.action = 'approve_logged') AS approved_after_review,
              count(*) FILTER (WHERE d.action IN ('flag','flag_urgent','hold') AND t.label = 'fraud') AS tp,
              count(*) FILTER (WHERE d.action IN ('flag','flag_urgent','hold') AND t.label = 'legit') AS fp,
              count(*) FILTER (WHERE d.action NOT IN ('flag','flag_urgent','hold') AND t.label = 'fraud') AS fn,
              count(*) FILTER (WHERE t.label = 'legit') AS legit_known,
              count(*) FILTER (WHERE t.label = 'fraud') AS fraud_known,
              coalesce(sum(t.amount) FILTER (WHERE d.action IN ('flag','flag_urgent','hold') AND t.label = 'fraud'), 0) AS fraud_dollars_caught,
              coalesce(sum(t.amount) FILTER (WHERE t.label = 'fraud'), 0) AS fraud_dollars_total,
              count(*) FILTER (WHERE d.lm IS NOT NULL AND d.lm->>'fallback' IS NULL) AS lm_runs,
              count(*) FILTER (WHERE d.lm IS NOT NULL AND (d.lm->>'agrees_with_rules')::boolean) AS lm_agree,
              count(*) FILTER (WHERE d.lm->>'fallback' IS NOT NULL) AS lm_fallbacks,
              percentile_cont(0.5) WITHIN GROUP (ORDER BY (d.latency_ms->>'rules')::float) AS p50_rules_ms
            FROM decisions d JOIN transactions t USING (tenant_id, transaction_id)
            WHERE d.tenant_id = %s AND d.txn_ts >= %s AND d.txn_ts < %s
            """, (tid, start, end)).fetchone()
        cases = conn.execute(
            """
            SELECT count(*) FILTER (WHERE status <> 'closed') AS open,
                   count(*) FILTER (WHERE status = 'closed') AS closed,
                   count(*) FILTER (WHERE status <> 'closed' AND sla_due_at < now()) AS overdue,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM closed_at - opened_at) / 60)
                       FILTER (WHERE status = 'closed' AND closed_by IS NOT NULL) AS median_minutes_to_decision
            FROM cases WHERE tenant_id = %s
            """, (tid,)).fetchone()
        auto = conn.execute(
            "SELECT count(*) FILTER (WHERE action_type = 'release_on_yes') AS released_by_member, "
            "count(*) FILTER (WHERE review_verdict = 'correct') AS correct, "
            "count(*) FILTER (WHERE review_verdict = 'incorrect') AS incorrect FROM autonomous_actions WHERE tenant_id = %s",
            (tid,)).fetchone()
        daily = conn.execute(
            """
            SELECT date_trunc('day', d.txn_ts) AS day, count(*) AS transactions,
              count(*) FILTER (WHERE d.action IN ('flag','flag_urgent','hold')) AS alerts,
              count(*) FILTER (WHERE d.action IN ('flag','flag_urgent','hold') AND t.label = 'fraud') AS fraud_caught,
              coalesce(sum(t.amount) FILTER (WHERE d.action IN ('flag','flag_urgent','hold') AND t.label = 'fraud'), 0) AS dollars
            FROM decisions d JOIN transactions t USING (tenant_id, transaction_id)
            WHERE d.tenant_id = %s AND d.txn_ts >= %s AND d.txn_ts < %s GROUP BY 1 ORDER BY 1
            """, (tid, start, end)).fetchall()
        weekly = conn.execute(
            """
            SELECT date_trunc('week', txn_ts) AS week, count(*) AS decisions,
                   count(*) FILTER (WHERE action IN ('flag','flag_urgent','hold')) AS needing_analyst
            FROM decisions WHERE tenant_id = %s GROUP BY 1 ORDER BY 1
            """, (tid,)).fetchall()
        scores = conn.execute("SELECT txn_ts, score FROM decisions WHERE tenant_id = %s AND txn_ts >= %s - interval '30 days'",
                              (tid, end - timedelta(days=7))).fetchall()
        feat_rows = conn.execute(
            "SELECT t.ts, " + ", ".join(f"(f.features->>'{n}')::float AS {n}" for n in DRIFT_FEATURES)
            + " FROM transaction_features f JOIN transactions t USING (tenant_id, transaction_id) "
              "WHERE f.tenant_id = %s AND t.ts >= %s", (tid, end - timedelta(days=37))).fetchall()

    tp, fp, fn = int(tot["tp"]), int(tot["fp"]), int(tot["fn"])
    n = int(tot["decisions"])
    cut = end - timedelta(days=7)
    drift: list[dict[str, Any]] = []
    if scores:
        recent = np.array([float(r["score"]) for r in scores if r["txn_ts"] >= cut])
        ref = np.array([float(r["score"]) for r in scores if r["txn_ts"] < cut])
        drift.append({"signal": "risk score", "psi": psi(ref, recent)})
    for name in DRIFT_FEATURES:
        ref = np.array([r[name] if r[name] is not None else np.nan for r in feat_rows if r["ts"] < cut], dtype=float)
        rec = np.array([r[name] if r[name] is not None else np.nan for r in feat_rows if r["ts"] >= cut], dtype=float)
        drift.append({"signal": name, "psi": psi(ref, rec)})
    for d in drift:
        v = d["psi"]
        d["status"] = "insufficient data" if v is None else "stable" if v < 0.1 else "watch" if v < 0.25 else "drifting"

    auto_resolved = int(tot["approved_after_review"]) + int(auto["released_by_member"])
    return {
        "window": {"start": start.isoformat(), "end": end.isoformat(), "days": days},
        "transactions": n,
        "alerts": int(tot["alerts"]), "holds": int(tot["holds"]),
        "alerts_per_1000": round(1000 * int(tot["alerts"]) / n, 2) if n else 0,
        "fraud_caught": tp,
        "fraud_dollars_caught": float(tot["fraud_dollars_caught"]),
        "fraud_dollars_total_known": float(tot["fraud_dollars_total"]),
        # Conservative: an alert counts as correct only once its fraud is confirmed. Unconfirmed
        # alerts count against precision and toward the false positive rate.
        "precision": round(tp / int(tot["alerts"]), 4) if int(tot["alerts"]) else None,
        "precision_among_resolved": round(tp / (tp + fp), 4) if tp + fp else None,
        "recall": round(tp / (tp + fn), 4) if tp + fn else None,
        "false_positive_rate": round((int(tot["alerts"]) - tp) / max(1, n - int(tot["fraud_known"])), 5) if n else None,
        "known_false_positives": fp,
        "labeled_fraud": int(tot["fraud_known"]), "labeled_legit": int(tot["legit_known"]),
        "model_agreement_rate": round(int(tot["lm_agree"]) / int(tot["lm_runs"]), 4) if int(tot["lm_runs"]) else None,
        "second_opinions": int(tot["lm_runs"]), "second_opinion_fallbacks": int(tot["lm_fallbacks"]),
        "open_cases": int(cases["open"]), "overdue_cases": int(cases["overdue"]), "closed_cases": int(cases["closed"]),
        "median_minutes_to_decision": round(float(cases["median_minutes_to_decision"]), 1)
        if cases["median_minutes_to_decision"] is not None else None,
        "analyst_hours_saved": round(auto_resolved * minutes_per_review / 60, 1),
        "analyst_hours_saved_basis": (f"{auto_resolved} reviews avoided (borderline transactions cleared by the second "
                                      f"opinion, holds released by a member's YES) x {minutes_per_review:g} minutes per "
                                      "manual review (an assumption; set it in Tenant Admin)"),
        "autonomous_reviewed_correct": int(auto["correct"]), "autonomous_reviewed_incorrect": int(auto["incorrect"]),
        "rule_eval_p50_ms": round(float(tot["p50_rules_ms"]), 3) if tot["p50_rules_ms"] is not None else None,
        "daily": [{"day": r["day"].date().isoformat(), "transactions": r["transactions"], "alerts": r["alerts"],
                   "fraud_caught": r["fraud_caught"], "dollars": float(r["dollars"])} for r in daily],
        "independence_curve": [{"week": r["week"].date().isoformat(), "decisions": r["decisions"],
                                "share_needing_analyst": round(r["needing_analyst"] / r["decisions"], 4) if r["decisions"] else 0}
                               for r in weekly],
        "drift": drift,
    }


def baseline_flags(rows: list[dict[str, Any]], b: dict[str, Any]) -> list[bool]:
    """The institution's existing static rules (configurable in settings.baseline)."""
    out = []
    for r in rows:
        amt = float(r["amount"])
        card = r["transaction_type"] in ("card_present", "card_not_present")
        hit = (card and amt >= b["card_amount"]) or (r["transaction_type"] == "wire" and amt >= b["wire_amount"])
        hit |= bool(b.get("foreign_card_present")) and r["transaction_type"] == "card_present" and \
            (r["merchant_country"] or "US") != "US"
        hit |= (r["txn_count_1h"] or 0) + 1 >= b["txn_count_1h"]
        out.append(bool(hit))
    return out


def trial_roi(db: Database, tid: str, settings: dict[str, Any], plan_price_monthly: int, days: int = 60) -> dict[str, Any]:
    with db.tenant_tx(tid) as conn:
        start, end = _window(conn, tid, days)
        rows = conn.execute(
            """
            SELECT d.transaction_id, d.txn_ts, d.action, t.amount, t.transaction_type, t.merchant_country, t.label,
                   (f.features->>'txn_count_1h')::int AS txn_count_1h
            FROM decisions d JOIN transactions t USING (tenant_id, transaction_id)
            LEFT JOIN transaction_features f USING (tenant_id, transaction_id)
            WHERE d.tenant_id = %s AND d.txn_ts >= %s AND d.txn_ts < %s
            """, (tid, start, end)).fetchall()
    # Annualize over the span actually covered by decisions, not the requested window.
    span_days = max(1.0, (max(r["txn_ts"] for r in rows) - min(r["txn_ts"] for r in rows)).total_seconds() / 86400) \
        if rows else 1.0
    base = baseline_flags(rows, settings["baseline"])
    tg = [r["action"] in FLAG_ACTIONS for r in rows]
    fraud = [r["label"] == "fraud" for r in rows]
    legit = [r["label"] == "legit" for r in rows]
    amt = [float(r["amount"]) for r in rows]

    def side(flags: list[bool]) -> dict[str, Any]:
        tp = sum(1 for f, y in zip(flags, fraud) if f and y)
        fpk = sum(1 for f, y in zip(flags, legit) if f and y)
        alerts = sum(flags)
        return {"alerts": alerts, "fraud_caught": tp,
                "fraud_dollars_caught": round(sum(a for a, f, y in zip(amt, flags, fraud) if f and y), 2),
                "dollars_at_risk_flagged": round(sum(a for a, f in zip(amt, flags) if f), 2),
                "known_false_positives": fpk,
                "alerts_without_confirmed_fraud": alerts - tp,
                "precision": round(tp / alerts, 4) if alerts else None,
                "recall": round(tp / sum(fraud), 4) if sum(fraud) else None,
                "alerts_per_day": round(alerts / span_days, 2)}
    t, b = side(tg), side(base)
    only_tg = sum(1 for x, y, f in zip(tg, base, fraud) if x and not y and f)
    only_base = sum(1 for x, y, f in zip(tg, base, fraud) if y and not x and f)
    both = sum(1 for x, y, f in zip(tg, base, fraud) if x and y and f)
    extra_dollars = round(sum(a for a, x, y, f in zip(amt, tg, base, fraud) if x and not y and f), 2)
    annual_extra = round(extra_dollars * 365 / span_days, 2)
    annual_cost = plan_price_monthly * 12
    return {
        "window": {"start": (min(r["txn_ts"] for r in rows) if rows else start).isoformat(),
                   "end": (max(r["txn_ts"] for r in rows) if rows else end).isoformat(),
                   "days": round(span_days, 1), "transactions": len(rows)},
        "baseline_description": settings["baseline"]["description"],
        "trustguard": t, "baseline": b,
        "confirmed_fraud_total": sum(fraud),
        "fraud_caught_only_by_trustguard": only_tg, "fraud_caught_only_by_baseline": only_base,
        "fraud_caught_by_both": both,
        "additional_fraud_dollars_caught": extra_dollars,
        "projected_annual_additional_savings": annual_extra,
        "annual_subscription_cost": annual_cost,
        "projected_net_annual_benefit": round(annual_extra - annual_cost, 2),
        "roi_multiple": round(annual_extra / annual_cost, 2) if annual_cost else None,
        "notes": [
            "Fraud means transactions confirmed as fraud by analysts, member replies or chargebacks during the window.",
            "Projection scales the window's additional fraud dollars caught to a full year; it assumes fraud "
            "volume stays similar and that caught fraud is prevented loss.",
            "The baseline is the institution's existing alert rules as configured in Tenant Admin.",
        ],
    }
