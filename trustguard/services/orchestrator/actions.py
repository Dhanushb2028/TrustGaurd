"""Actions after a decision: analyst case work, member replies, reply-window expiry,
reviews of autonomous actions, and autonomy graduation.

Every function here writes its audit entry in the same database transaction as the
change it describes. Labels produced here (analyst decisions, member confirmations)
are the learning loop's input: they update the transaction's label and, for fraud,
the merchant risk state used by future features.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from services.audit.log import AuditEvent, PostgresAuditLog
from services.common.db import Database
from services.notifier.notifier import parse_reply
from services.rule_engine.registry import ConsoleUser

CASE_ACTIONS = ("mark_fraud", "mark_legit", "contact_member", "release_hold", "escalate", "start_review", "assign")
WORK_ROLES = frozenset({"analyst", "senior_analyst", "admin"})


class ActionError(ValueError):
    pass


def _audit(conn: Any, tid: str, actor: str, action: str, etype: str, eid: str, payload: dict[str, Any]) -> None:
    PostgresAuditLog.append(conn, tid, AuditEvent(actor=actor, action=action, entity_type=etype, entity_id=eid,
                                                  payload=payload))


def _label(conn: Any, tid: str, txn_id: str, label: str, source: str) -> None:
    conn.execute("UPDATE transactions SET label = %s, label_source = %s, label_ts = now() "
                 "WHERE tenant_id = %s AND transaction_id = %s", (label, source, tid, txn_id))


def _event(conn: Any, tid: str, case_id: str, actor: str, action: str, note: str | None = None) -> None:
    conn.execute("INSERT INTO case_events (tenant_id, case_id, actor, action, note) VALUES (%s,%s,%s,%s,%s)",
                 (tid, case_id, actor, action, note))


def _case_txns(conn: Any, tid: str, case_id: str) -> list[str]:
    rows = conn.execute("SELECT transaction_id FROM case_transactions WHERE tenant_id = %s AND case_id = %s"
                        " ORDER BY role DESC, added_at", (tid, case_id)).fetchall()
    return [r["transaction_id"] for r in rows]


def _held(conn: Any, tid: str, txn_ids: list[str]) -> list[dict[str, Any]]:
    if not txn_ids:
        return []
    return conn.execute("SELECT * FROM holds WHERE tenant_id = %s AND transaction_id = ANY(%s) AND status = 'held' FOR UPDATE",
                        (tid, txn_ids)).fetchall()


@dataclass
class ActionService:
    db: Database
    backend: Any = None            # feature state backend: merchant risk learns from fraud labels
    notifier_factory: Any = None

    # ------------------------------------------------------------------ analyst case actions
    def case_action(self, user: ConsoleUser, case_id: str, action: str, note: str | None = None,
                    tenant_display: str = "Your credit union") -> dict[str, Any]:
        if user.role not in WORK_ROLES:
            raise PermissionError(f"role '{user.role}' cannot act on cases")
        if action not in CASE_ACTIONS:
            raise ActionError(f"unknown action {action}")
        tid = user.tenant_id
        sends = []
        with self.db.tenant_tx(tid) as conn:
            case = conn.execute("SELECT * FROM cases WHERE tenant_id = %s AND case_id = %s FOR UPDATE",
                                (tid, case_id)).fetchone()
            if case is None:
                raise ActionError("case not found")
            txn_id = case["transaction_id"]
            hold = conn.execute("SELECT * FROM holds WHERE tenant_id = %s AND transaction_id = %s FOR UPDATE",
                                (tid, txn_id)).fetchone()
            if case["status"] == "closed" and action not in ("mark_fraud", "mark_legit"):
                raise ActionError("case is closed")
            result: dict[str, Any] = {"case_id": case_id, "action": action}
            if action == "start_review":
                conn.execute("UPDATE cases SET status = 'in_review', assigned_to = %s WHERE tenant_id = %s AND case_id = %s",
                             (user.user_id, tid, case_id))
            elif action == "assign":
                conn.execute("UPDATE cases SET assigned_to = %s WHERE tenant_id = %s AND case_id = %s",
                             (user.user_id, tid, case_id))
            elif action in ("mark_fraud", "mark_legit"):
                label = "fraud" if action == "mark_fraud" else "legit"
                conn.execute("UPDATE cases SET status = 'closed', resolution = %s, closed_at = now(), closed_by = %s "
                             "WHERE tenant_id = %s AND case_id = %s", (label, user.user_id, tid, case_id))
                # The analyst decides the case as a whole: every transaction grouped into it.
                txns = _case_txns(conn, tid, case_id) or [txn_id]
                for x in txns:
                    _label(conn, tid, x, label, "analyst")
                new = "declined" if label == "fraud" else "released"
                held = _held(conn, tid, txns)
                for h in held:
                    conn.execute("UPDATE holds SET status = %s, resolved_by = %s, resolved_at = now() "
                                 "WHERE tenant_id = %s AND hold_id = %s", (new, user.actor, tid, h["hold_id"]))
                if held:
                    result["hold"] = new
                    result["holds_resolved"] = len(held)
                result["label"] = label
                result["transactions_labeled"] = len(txns)
                if label == "fraud" and self.backend is not None:
                    for m in conn.execute("SELECT DISTINCT merchant_id FROM transactions WHERE tenant_id = %s AND "
                                          "transaction_id = ANY(%s) AND merchant_id IS NOT NULL", (tid, txns)).fetchall():
                        try:
                            self.backend.apply_label(tid, m["merchant_id"], 1)
                        except Exception:  # noqa: BLE001 - feature state catches up on the next rebuild
                            pass
            elif action == "release_hold":
                held = _held(conn, tid, _case_txns(conn, tid, case_id) or [txn_id])
                if not held:
                    raise ActionError("there is no active hold on this case")
                for h in held:
                    conn.execute("UPDATE holds SET status = 'released', resolved_by = %s, resolved_at = now() "
                                 "WHERE tenant_id = %s AND hold_id = %s", (user.actor, tid, h["hold_id"]))
                result["holds_released"] = len(held)
                conn.execute("UPDATE cases SET status = 'in_review' WHERE tenant_id = %s AND case_id = %s AND status <> 'closed'",
                             (tid, case_id))
                result["hold"] = "released"
            elif action == "escalate":
                conn.execute("UPDATE cases SET status = 'escalated', priority = 'urgent' WHERE tenant_id = %s AND case_id = %s",
                             (tid, case_id))
            elif action == "contact_member":
                sends.append(self._open_outreach(conn, tid, case, hold, user.actor, tenant_display))
                conn.execute("UPDATE cases SET status = 'awaiting_member' WHERE tenant_id = %s AND case_id = %s",
                             (tid, case_id))
            _event(conn, tid, case_id, user.actor, action, note)
            _audit(conn, tid, user.actor, f"case.{action}", "case", case_id,
                   {"transaction_id": txn_id, "note": note, **{k: v for k, v in result.items() if k != "case_id"}})
        self._deliver(sends)
        return result

    def _open_outreach(self, conn: Any, tid: str, case: dict[str, Any], hold: dict[str, Any] | None, actor: str,
                       institution: str) -> tuple:
        from services.orchestrator.explain import outreach_text
        from services.notifier.notifier import make_notifier
        from services.tenants.settings import merged
        st = conn.execute("SELECT settings FROM tenant_settings WHERE tenant_id = %s", (tid,)).fetchone()
        settings = merged(st["settings"] if st else None)
        txn = conn.execute("SELECT * FROM transactions WHERE tenant_id = %s AND transaction_id = %s",
                           (tid, case["transaction_id"])).fetchone()
        open_ = conn.execute("SELECT 1 FROM member_outreach WHERE tenant_id = %s AND transaction_id = %s AND status = 'sent'",
                             (tid, case["transaction_id"])).fetchone()
        if open_:
            raise ActionError("the member already has an unanswered message about this transaction")
        channel = settings["outreach"]["channel"]
        notifier = (self.notifier_factory or make_notifier)(channel)
        msg = outreach_text(txn, institution, txn["ts"])
        oid = str(uuid.uuid4())
        window = timedelta(minutes=int(settings["outreach"]["reply_window_minutes"]))
        conn.execute(
            "INSERT INTO member_outreach (tenant_id, outreach_id, transaction_id, hold_id, channel, message, provider,"
            " provider_ref, status, expires_at, initiated_by) VALUES (%s,%s,%s,%s,%s,%s,%s,'pending','sent',%s,%s)",
            (tid, oid, case["transaction_id"], hold["hold_id"] if hold else None, channel, msg, notifier.provider,
             datetime.now(timezone.utc) + window, actor))
        return (tid, oid, txn["member_id"], msg, notifier)

    def _deliver(self, sends: list[tuple]) -> None:
        for tid, oid, member_id, msg, notifier in sends:
            ref = notifier.send(tid, member_id, msg)
            with self.db.tenant_tx(tid) as conn:
                conn.execute("UPDATE member_outreach SET provider_ref = %s WHERE tenant_id = %s AND outreach_id = %s",
                             (ref, tid, oid))

    # ------------------------------------------------------------------ member replies
    def member_reply(self, tenant_id: str, outreach_id: str, text: str, via: str = "sms-webhook") -> dict[str, Any]:
        answer = parse_reply(text)
        actor = f"member:{via}"
        with self.db.tenant_tx(tenant_id) as conn:
            o = conn.execute("SELECT * FROM member_outreach WHERE tenant_id = %s AND outreach_id = %s FOR UPDATE",
                             (tenant_id, outreach_id)).fetchone()
            if o is None:
                raise ActionError("unknown message")
            if o["status"] != "sent":
                return {"outreach_id": outreach_id, "status": o["status"], "note": "already resolved"}
            if answer is None:
                _audit(conn, tenant_id, actor, "outreach.unrecognized_reply", "member_outreach", outreach_id,
                       {"length": len(text or "")})
                return {"outreach_id": outreach_id, "status": "sent", "note": "reply not understood; still waiting"}
            txn_id = o["transaction_id"]
            st = conn.execute("SELECT settings FROM tenant_settings WHERE tenant_id = %s", (tenant_id,)).fetchone()
            from services.tenants.settings import merged
            settings = merged(st["settings"] if st else None)
            level = conn.execute("SELECT autonomy_level FROM tenants WHERE tenant_id = %s", (tenant_id,)).fetchone()["autonomy_level"]
            link = conn.execute("SELECT case_id FROM case_transactions WHERE tenant_id = %s AND transaction_id = %s",
                                (tenant_id, txn_id)).fetchone()
            case = conn.execute("SELECT * FROM cases WHERE tenant_id = %s AND case_id = %s FOR UPDATE",
                                (tenant_id, link["case_id"])).fetchone() if link else None
            case_txns = _case_txns(conn, tenant_id, str(case["case_id"])) if case else [txn_id]
            hold = conn.execute("SELECT * FROM holds WHERE tenant_id = %s AND transaction_id = %s FOR UPDATE",
                                (tenant_id, txn_id)).fetchone()
            conn.execute("UPDATE member_outreach SET status = %s, replied_at = now(), reply_text = %s "
                         "WHERE tenant_id = %s AND outreach_id = %s",
                         ("confirmed_yes" if answer == "yes" else "confirmed_no", (text or "")[:40], tenant_id, outreach_id))
            out: dict[str, Any] = {"outreach_id": outreach_id, "answer": answer}
            if answer == "yes":
                # The member confirmed the transaction they were asked about: release it at once and
                # label it legitimate. Other held transactions in the same case were NOT confirmed by
                # this reply, so they go back to an analyst rather than being released on its strength.
                if hold and hold["status"] == "held":
                    conn.execute("UPDATE holds SET status = 'released', resolved_by = %s, resolved_at = now() "
                                 "WHERE tenant_id = %s AND hold_id = %s", (actor, tenant_id, hold["hold_id"]))
                    out["hold"] = "released"
                _label(conn, tenant_id, txn_id, "legit", "member_confirmation")
                others = _held(conn, tenant_id, [x for x in case_txns if x != txn_id])
                if case and case["status"] != "closed":
                    if others:
                        conn.execute("UPDATE cases SET status = 'open' WHERE tenant_id = %s AND case_id = %s",
                                     (tenant_id, case["case_id"]))
                        _event(conn, tenant_id, str(case["case_id"]), actor, "member_confirmed",
                               f"Member replied YES for the transaction they were asked about; it was released. "
                               f"{len(others)} related held transaction(s) need an analyst.")
                        out["related_holds_for_analyst"] = len(others)
                    else:
                        conn.execute("UPDATE cases SET status = 'closed', resolution = 'legit', closed_at = now() "
                                     "WHERE tenant_id = %s AND case_id = %s", (tenant_id, case["case_id"]))
                        _event(conn, tenant_id, str(case["case_id"]), actor, "member_confirmed",
                               "Member replied YES; hold released and case closed.")
                self._auto(conn, tenant_id, txn_id, "release_on_yes", level,
                           "Member confirmed the transaction by replying YES; the hold was released at once.",
                           "released")
            else:
                # The member did not make it: keep every held transaction in the case from going through.
                held = _held(conn, tenant_id, case_txns)
                for h in held:
                    conn.execute("UPDATE holds SET status = 'declined', card_blocked = %s, resolved_by = %s, "
                                 "resolved_at = now() WHERE tenant_id = %s AND hold_id = %s",
                                 (bool(settings["block_card_on_no"]), actor, tenant_id, h["hold_id"]))
                if held:
                    out["hold"] = "declined"
                    out["holds_declined"] = len(held)
                _label(conn, tenant_id, txn_id, "fraud", "member_confirmation")
                if case:
                    conn.execute("UPDATE cases SET status = 'escalated', priority = 'urgent', origin = 'member_said_no' "
                                 "WHERE tenant_id = %s AND case_id = %s AND status <> 'closed'", (tenant_id, case["case_id"]))
                    _event(conn, tenant_id, str(case["case_id"]), actor, "member_denied",
                           f"Member replied NO; {len(held)} held transaction(s) declined and the case escalated to an analyst.")
                self._auto(conn, tenant_id, txn_id, "escalate_member_no", level,
                           "Member said they did not make this transaction; kept the held transactions in this case from "
                           "going through and opened an urgent case for an analyst.", "declined")
                if settings["block_card_on_no"]:
                    self._auto(conn, tenant_id, txn_id, "card_block", level,
                               "Institution policy blocks the card when a member reports an unauthorized transaction.",
                               "card blocked")
                    out["card_blocked"] = True
            _audit(conn, tenant_id, actor, f"outreach.reply_{answer}", "member_outreach", outreach_id,
                   {"transaction_id": txn_id, **{k: v for k, v in out.items() if k != "outreach_id"}})
        return out

    # ------------------------------------------------------------------ expiry sweep
    def expire_outreach(self, tenant_id: str) -> int:
        """No reply within the window: the case goes to an analyst; the hold stays until a person decides."""
        n = 0
        with self.db.tenant_tx(tenant_id) as conn:
            level = conn.execute("SELECT autonomy_level FROM tenants WHERE tenant_id = %s", (tenant_id,)).fetchone()
            rows = conn.execute(
                "UPDATE member_outreach SET status = 'expired' WHERE tenant_id = %s AND status = 'sent' "
                "AND expires_at < now() RETURNING outreach_id, transaction_id", (tenant_id,)).fetchall()
            for r in rows:
                conn.execute("UPDATE cases SET status = 'escalated', origin = 'member_no_reply' WHERE tenant_id = %s "
                             "AND transaction_id = %s AND status <> 'closed'", (tenant_id, r["transaction_id"]))
                self._auto(conn, tenant_id, r["transaction_id"], "escalate_no_reply", level["autonomy_level"] if level else 0,
                           "No reply within the reply window; escalated to an analyst. The hold stays in place.",
                           "escalated")
                _audit(conn, tenant_id, "service:outreach", "outreach.expired", "member_outreach", str(r["outreach_id"]),
                       {"transaction_id": r["transaction_id"]})
                n += 1
        return n

    # ------------------------------------------------------------------ autonomous action review
    def review_autonomous(self, user: ConsoleUser, action_id: str, verdict: str, note: str | None) -> None:
        if user.role not in WORK_ROLES:
            raise PermissionError("only analysts can review autonomous actions")
        if verdict not in ("correct", "incorrect"):
            raise ActionError("verdict must be correct or incorrect")
        with self.db.tenant_tx(user.tenant_id) as conn:
            r = conn.execute("UPDATE autonomous_actions SET review_verdict = %s, reviewed_by = %s, reviewed_at = now(), "
                             "review_note = %s WHERE tenant_id = %s AND action_id = %s RETURNING transaction_id",
                             (verdict, user.user_id, note, user.tenant_id, action_id)).fetchone()
            if r is None:
                raise ActionError("action not found")
            _audit(conn, user.tenant_id, user.actor, "autonomous_action.reviewed", "autonomous_action", action_id,
                   {"verdict": verdict, "note": note, "transaction_id": r["transaction_id"]})

    @staticmethod
    def _auto(conn: Any, tid: str, txn_id: str, kind: str, level: int, reasoning: str, outcome: str | None) -> None:
        conn.execute("INSERT INTO autonomous_actions (tenant_id, action_id, transaction_id, action_type, autonomy_level,"
                     " reasoning, outcome) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                     (tid, str(uuid.uuid4()), txn_id, kind, level, reasoning, outcome))


# ---------------------------------------------------------------------------
# Autonomy graduation
# ---------------------------------------------------------------------------
def graduation_status(db: Database, tenant_id: str, settings: dict[str, Any], level: int, plan_cap: int) -> dict[str, Any]:
    """Measured readiness to move up (or need to move down) a level.

    precision_autonomous: of decisions that would be (or were) autonomous, the share
        later confirmed fraud (analyst label, member NO, chargeback);
    analyst_agreement: of flagged decisions an analyst closed, the share where the
        analyst agreed with TrustGuard's direction (fraud on a flag/hold);
    reviewed: how many decisions have a human-confirmed outcome in the window.
    """
    g = settings["graduation"]
    with db.tenant_tx(tenant_id) as conn:
        row = conn.execute(
            """
            SELECT
              count(*) FILTER (WHERE d.action IN ('flag','flag_urgent','hold') AND t.label <> 'unknown') AS reviewed,
              count(*) FILTER (WHERE d.action IN ('flag','flag_urgent','hold') AND t.label = 'fraud') AS agreed,
              count(*) FILTER (WHERE (d.action = 'hold' OR d.policy_row IN ('suspicious/likely_fraud','critical/any'))
                               AND t.label <> 'unknown') AS auto_labeled,
              count(*) FILTER (WHERE (d.action = 'hold' OR d.policy_row IN ('suspicious/likely_fraud','critical/any'))
                               AND t.label = 'fraud') AS auto_fraud
            FROM decisions d JOIN transactions t USING (tenant_id, transaction_id)
            WHERE d.tenant_id = %s AND d.decided_at > now() - make_interval(days => %s)
            """, (tenant_id, int(g["window_days"]))).fetchone()
        wrong = conn.execute(
            "SELECT count(*) FILTER (WHERE review_verdict = 'incorrect') AS bad, count(review_verdict) AS n "
            "FROM autonomous_actions WHERE tenant_id = %s AND created_at > now() - make_interval(days => %s)",
            (tenant_id, int(g["window_days"]))).fetchone()
    reviewed = int(row["reviewed"])
    agreement = row["agreed"] / reviewed if reviewed else None
    precision = row["auto_fraud"] / row["auto_labeled"] if row["auto_labeled"] else None
    meets = (reviewed >= g["min_reviewed_decisions"] and agreement is not None and precision is not None
             and agreement >= g["min_analyst_agreement"] and precision >= g["min_precision_autonomous"])
    below = (level >= 2 and reviewed >= max(30, g["min_reviewed_decisions"] // 5) and precision is not None
             and precision < g["min_precision_autonomous"] - 0.1)
    return {
        "level": level, "plan_cap": plan_cap, "window_days": g["window_days"],
        "reviewed_decisions": reviewed, "min_reviewed_decisions": g["min_reviewed_decisions"],
        "analyst_agreement": round(agreement, 4) if agreement is not None else None,
        "min_analyst_agreement": g["min_analyst_agreement"],
        "precision_autonomous": round(precision, 4) if precision is not None else None,
        "min_precision_autonomous": g["min_precision_autonomous"],
        "autonomous_reviews": int(wrong["n"]), "autonomous_marked_incorrect": int(wrong["bad"]),
        "recommend_upgrade": bool(meets and level < min(3, plan_cap)),
        "recommend_downgrade": bool(below),
        "explanation": (
            "Ready to recommend the next level. An admin makes the change." if meets and level < min(3, plan_cap) else
            "Performance is below the threshold for this level; TrustGuard steps down automatically." if below else
            f"Not enough evidence yet: {reviewed} of {g['min_reviewed_decisions']} reviewed decisions in the window."
            if reviewed < g["min_reviewed_decisions"] else "Measured performance does not yet meet the targets."),
    }
