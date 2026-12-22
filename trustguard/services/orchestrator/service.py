"""Decision orchestrator: Tier 1 + Tier 2 + policy -> a recorded, explained decision.

Called by the ingestion pipeline between feature computation and persistence. Scoring
is pure (no I/O except the optional second-opinion call); recording happens inside
the same database transaction as the transaction row and its audit entry, so a
decision, its case, its hold and its audit trail commit together or not at all.

Member messages are sent only after that commit (a message about a transaction we
failed to record would be worse than a late one).
"""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from psycopg.types.json import Jsonb

from services.audit.log import AuditEvent, PostgresAuditLog
from services.orchestrator import explain
from services.orchestrator.policy import decide
from services.rule_engine.engine import SEVERITY_ORDER
from services.rule_engine.registry import RuleSetCache
from services.small_lm.second_opinion import build_input, in_qc_sample, review_with_budget
from services.tenants.settings import merged

log = logging.getLogger("trustguard.orchestrator")
ACTOR = "service:orchestrator"


@dataclass
class PendingSend:
    """A member message to deliver once the decision has committed."""
    tenant_id: str
    outreach_id: str
    member_id: str
    message: str
    notifier: Any


@dataclass
class Scored:
    score: int
    band: str
    action: str
    policy_row: str
    notify_analyst: bool
    fired: list[dict[str, Any]]
    shadow_fired: list[dict[str, Any]]
    lm: dict[str, Any] | None
    explanation: dict[str, Any]
    rule_set_version: int
    autonomy_level: int
    latency_ms: dict[str, float] = field(default_factory=dict)
    qc_sample: bool = False

    def response(self) -> dict[str, Any]:
        return {"action": self.action, "score": self.score, "band": self.band, "policy_row": self.policy_row,
                "fired_rules": [{k: f[k] for k in ("rule_id", "version", "name", "score")} for f in self.fired],
                "shadow_rules": [f["rule_id"] for f in self.shadow_fired],
                "second_opinion": ({k: self.lm[k] for k in ("verdict", "confidence", "fallback", "model")}
                                   if self.lm else None),
                "explanation": {"summary": self.explanation["one_line"], "member": self.explanation["member"]},
                "autonomy_level": self.autonomy_level, "rule_set_version": self.rule_set_version}


class DecisionService:
    def __init__(self, rules: RuleSetCache, lm: Any, lm_budget_ms: float = 300.0,
                 notifier_factory: Callable[[str], Any] | None = None):
        """`lm` is a router with for_tenant(tenant_id) -> second-opinion model or None
        (services.models.registry). A plain model is accepted too and used for everyone."""
        from services.models.registry import FixedModelRouter
        self.rules, self.lm_budget_ms = rules, lm_budget_ms
        self.lm = lm if hasattr(lm, "for_tenant") else FixedModelRouter(lm)
        from services.notifier.notifier import make_notifier
        self.notifier_factory = notifier_factory or make_notifier
        self._settings_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def tenant_settings(self, db: Any, tenant_id: str) -> dict[str, Any]:
        hit = self._settings_cache.get(tenant_id)
        if hit and time.monotonic() - hit[0] < 2.0:
            return hit[1]
        with db.tenant_tx(tenant_id) as conn:
            row = conn.execute("SELECT settings FROM tenant_settings WHERE tenant_id = %s", (tenant_id,)).fetchone()
        s = merged(row["settings"] if row else None)
        self._settings_cache[tenant_id] = (time.monotonic(), s)
        return s

    # ------------------------------------------------------------------ scoring (no writes)
    def score(self, tenant_id: str, autonomy_level: int, txn: dict[str, Any], features: dict[str, Any],
              settings: dict[str, Any]) -> Scored:
        t0 = time.perf_counter()
        rs = self.rules.get(tenant_id)
        ctx = {"merchant_name": txn.get("merchant_name"), "merchant_city": txn.get("merchant_city"),
               "amount": float(txn["amount"]), "transaction_type": txn.get("transaction_type"),
               "channel": txn.get("channel")}
        res = rs.evaluate(features, ctx)
        t1 = time.perf_counter()
        fired = [f.as_dict() for f in res.fired]
        shadow = [f.as_dict() for f in res.shadow_fired]

        qc = res.band == "approve" and in_qc_sample(txn["transaction_id"], settings["qc_sample_rate"])
        lm_out = None
        model = self.lm.for_tenant(tenant_id) if (res.band in settings["second_opinion_bands"] or qc) else None
        if model is not None:
            lm_out = review_with_budget(model, build_input(features, fired, res.score, res.band),
                                        self.lm_budget_ms, features).as_dict()
        t2 = time.perf_counter()
        pd_ = decide(res.band, lm_out["verdict"] if lm_out else None, lm_out["confidence"] if lm_out else None,
                     autonomy_level, settings["hold_min_confidence"], lm_ran=lm_out is not None,
                     lm_fallback=bool(lm_out and lm_out.get("fallback")))
        exp = explain.build(txn, features, fired, lm_out, res.band, res.score, pd_.action)
        t3 = time.perf_counter()
        return Scored(res.score, res.band, pd_.action, pd_.row, pd_.notify_analyst, fired, shadow, lm_out, exp,
                      res.rule_set_version, autonomy_level,
                      {"rules": round((t1 - t0) * 1e3, 3), "second_opinion": round((t2 - t1) * 1e3, 3),
                       "policy_explain": round((t3 - t2) * 1e3, 3)}, qc)

    # ------------------------------------------------------------------ recording (inside the txn's DB transaction)
    def record(self, conn: Any, tenant: dict[str, Any], txn: dict[str, Any], s: Scored,
               settings: dict[str, Any]) -> list[PendingSend]:
        """Write the decision and its side effects. Returns member messages to send after commit."""
        tid = str(tenant["tenant_id"])
        now = datetime.now(timezone.utc)
        conn.execute(
            "INSERT INTO decisions (tenant_id, transaction_id, txn_ts, member_id, amount, score, band, action,"
            " policy_row, fired, shadow_fired, lm, explanation, autonomy_level, rule_set_version, lm_model, latency_ms)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (tid, txn["transaction_id"], txn["ts"], txn["member_id"], txn["amount"], s.score, s.band, s.action,
             s.policy_row, Jsonb(s.fired), Jsonb(s.shadow_fired), Jsonb(s.lm) if s.lm else None, Jsonb(s.explanation),
             s.autonomy_level, s.rule_set_version, s.lm["model"] if s.lm else None, Jsonb(s.latency_ms)))
        after: list[PendingSend] = []
        level = s.autonomy_level
        if s.action in ("approve", "approve_logged") or level == 0:
            return after

        sev = max((f["severity"] for f in s.fired), key=lambda x: SEVERITY_ORDER[x], default=None) or \
            {"critical": "critical", "suspicious": "high", "uncertain": "medium"}.get(s.band, "low")
        urgent = s.action in ("flag_urgent", "hold") and s.band == "critical"
        sla = timedelta(hours=settings["sla_hours"]["urgent" if urgent else "normal"])
        hold = s.action == "hold"
        reasoning = (f"Score {s.score} ({s.band}). Rules: " + "; ".join(f["name"] for f in s.fired[:3])
                     + (f". Second opinion: {s.lm['verdict']} ({s.lm['confidence']:.2f}). {s.lm['reasoning']}"
                        if s.lm and not s.lm.get("fallback") else
                        ". Second opinion unavailable; rule-only decision." if s.lm else "."))

        # Group with the member's open case, if there is a recent one.
        existing = conn.execute(
            "SELECT case_id, severity, priority FROM cases WHERE tenant_id = %s AND member_id = %s AND status <> 'closed'"
            " AND opened_at > now() - make_interval(hours => %s) ORDER BY opened_at DESC LIMIT 1 FOR UPDATE",
            (tid, txn["member_id"], int(settings.get("case_grouping_hours", 24)))).fetchone()
        if existing:
            case_id = str(existing["case_id"])
            conn.execute("INSERT INTO case_transactions (tenant_id, case_id, transaction_id, role) VALUES (%s,%s,%s,'related')",
                         (tid, case_id, txn["transaction_id"]))
            if SEVERITY_ORDER[sev] > SEVERITY_ORDER[existing["severity"]] or (urgent and existing["priority"] != "urgent"):
                conn.execute("UPDATE cases SET severity = %s, priority = %s, sla_due_at = least(sla_due_at, %s)"
                             " WHERE tenant_id = %s AND case_id = %s",
                             (sev if SEVERITY_ORDER[sev] > SEVERITY_ORDER[existing["severity"]] else existing["severity"],
                              "urgent" if urgent or existing["priority"] == "urgent" else "normal", now + sla, tid, case_id))
            conn.execute("INSERT INTO case_events (tenant_id, case_id, actor, action, note) VALUES (%s,%s,%s,%s,%s)",
                         (tid, case_id, ACTOR, "related_held" if hold else "related_flagged",
                          f"{txn['transaction_id']}: {s.explanation['one_line']}"))
        else:
            case_id = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO cases (tenant_id, case_id, transaction_id, member_id, severity, priority, status, origin,"
                " summary, sla_due_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (tid, case_id, txn["transaction_id"], txn["member_id"], sev, "urgent" if urgent else "normal",
                 "awaiting_member" if hold else "open", "autonomous_hold" if hold else "rules",
                 s.explanation["one_line"], now + sla))
            conn.execute("INSERT INTO case_transactions (tenant_id, case_id, transaction_id, role) VALUES (%s,%s,%s,'primary')",
                         (tid, case_id, txn["transaction_id"]))
            conn.execute("INSERT INTO case_events (tenant_id, case_id, actor, action, note) VALUES (%s,%s,%s,%s,%s)",
                         (tid, case_id, ACTOR, "hold_placed" if hold else "opened",
                          "Temporary hold placed." if hold else f"Flagged: {s.policy_row}"))

        if not hold:
            if urgent and not existing and settings["notifications"].get("notify_on_critical", True):
                self._notify(conn, tid, "critical_alert", f"Urgent alert: {s.explanation['one_line']}", "analyst")
            return after

        # Hold (Level 2+): the worst autonomous action, by design. One message per member at a time.
        hold_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO holds (tenant_id, hold_id, transaction_id, status, placed_by, reason) VALUES (%s,%s,%s,'held',%s,%s)",
            (tid, hold_id, txn["transaction_id"], ACTOR, reasoning[:2000]))
        self._action(conn, tid, txn["transaction_id"], "hold", level, reasoning)
        pending = conn.execute(
            "SELECT o.outreach_id FROM member_outreach o JOIN transactions t USING (tenant_id, transaction_id)"
            " WHERE o.tenant_id = %s AND t.member_id = %s AND o.status = 'sent' LIMIT 1", (tid, txn["member_id"])).fetchone()
        outreach_id = None
        if pending is None:
            channel = settings["outreach"]["channel"]
            notifier = self.notifier_factory(channel)
            msg = explain.outreach_text(txn, tenant["display_name"].replace(" (DEMO)", ""), txn["ts"])
            outreach_id = str(uuid.uuid4())
            window = timedelta(minutes=int(settings["outreach"]["reply_window_minutes"]))
            conn.execute(
                "INSERT INTO member_outreach (tenant_id, outreach_id, transaction_id, hold_id, channel, message, provider,"
                " provider_ref, status, expires_at, initiated_by) VALUES (%s,%s,%s,%s,%s,%s,%s,'pending','sent',%s,%s)",
                (tid, outreach_id, txn["transaction_id"], hold_id, channel, msg, notifier.provider, now + window, ACTOR))
            conn.execute("UPDATE cases SET status = 'awaiting_member' WHERE tenant_id = %s AND case_id = %s", (tid, case_id))
            self._action(conn, tid, txn["transaction_id"], "member_outreach", level,
                         f"Sent a {channel} 'Was this you?' message; reply window {window.seconds // 60} minutes.")
            after.append(PendingSend(tid, outreach_id, txn["member_id"], msg, notifier))
        if s.notify_analyst and not existing:
            self._notify(conn, tid, "autonomous_hold", f"Hold placed and member contacted: {s.explanation['one_line']}",
                         "analyst")
        PostgresAuditLog.append(conn, tid, AuditEvent(
            actor=ACTOR, action="autonomous.hold_and_outreach" if outreach_id else "autonomous.hold_grouped",
            entity_type="transaction", entity_id=txn["transaction_id"],
            payload={"hold_id": hold_id, "outreach_id": outreach_id, "case_id": case_id, "grouped": bool(existing),
                     "member_already_contacted": pending is not None, "autonomy_level": level, "score": s.score,
                     "band": s.band, "policy_row": s.policy_row, "rules": [f["rule_id"] for f in s.fired]}))
        return after

    @staticmethod
    def deliver(db: Any, sends: list[PendingSend]) -> None:
        """Send after commit. A failed send is recorded and the case escalated to a person,
        so a held transaction never waits on a message that was never delivered."""
        for p in sends:
            try:
                ref = p.notifier.send(p.tenant_id, p.member_id, p.message)
                with db.tenant_tx(p.tenant_id) as conn:
                    conn.execute("UPDATE member_outreach SET provider_ref = %s WHERE tenant_id = %s AND outreach_id = %s",
                                 (ref, p.tenant_id, p.outreach_id))
            except Exception:  # noqa: BLE001
                log.exception("member outreach send failed tenant=%s outreach=%s", p.tenant_id, p.outreach_id)
                with db.tenant_tx(p.tenant_id) as conn:
                    row = conn.execute(
                        "UPDATE member_outreach SET status = 'expired', reply_text = 'delivery failed' "
                        "WHERE tenant_id = %s AND outreach_id = %s RETURNING transaction_id",
                        (p.tenant_id, p.outreach_id)).fetchone()
                    if row:
                        conn.execute("UPDATE cases SET status = 'escalated', priority = 'urgent' "
                                     "WHERE tenant_id = %s AND transaction_id = %s", (p.tenant_id, row["transaction_id"]))

    @staticmethod
    def _action(conn: Any, tid: str, txn_id: str, kind: str, level: int, reasoning: str, outcome: str | None = None) -> None:
        conn.execute(
            "INSERT INTO autonomous_actions (tenant_id, action_id, transaction_id, action_type, autonomy_level, reasoning,"
            " outcome) VALUES (%s,%s,%s,%s,%s,%s,%s)", (tid, str(uuid.uuid4()), txn_id, kind, level, reasoning[:2000], outcome))

    @staticmethod
    def _notify(conn: Any, tid: str, kind: str, message: str, audience: str = "admin") -> None:
        conn.execute("INSERT INTO notifications (tenant_id, notification_id, kind, audience, message) VALUES (%s,%s,%s,%s,%s)",
                     (tid, str(uuid.uuid4()), kind, audience, message[:500]))
