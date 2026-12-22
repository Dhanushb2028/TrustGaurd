"""Versioned rule registry and the approval workflow.

Lifecycle of a rule change:

    generator or person ──► rule_proposals (pending)
                                 │  senior analyst / admin reviews in the console
             ┌───────────────────┼──────────────────────┬─────────────────┐
             ▼                   ▼                      ▼                 ▼
         approve           edit, then approve      send to shadow     reject (reason)
             │                   │                      │                 │
             ▼                   ▼                      ▼                 ▼
     new rule_version    new rule_version (edited)  rule_version      reason kept and fed
     status=active       status=active              status=shadow     into the next
     + approval record   + approval record          + shadow approval generation prompt

Every transition that makes something live writes an approval record first. The
database refuses a live version without one (migration 0002), and this module
refuses before ever reaching the database: two independent layers.

Versions are immutable. A change is a new version; rollback re-activates an older
version under a new approval; history is never rewritten.
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

from psycopg.types.json import Jsonb

from services.audit.log import AuditEvent, PostgresAuditLog
from services.common.db import Database
from services.rule_engine.dsl import RuleDefinition
from services.rule_engine.engine import DEFAULT_THRESHOLDS, RuleSet, validate_thresholds
from services.rule_engine.linter import has_errors, lint_rule_set

APPROVER_ROLES = frozenset({"senior_analyst", "admin"})


class ApprovalError(PermissionError):
    """Raised when a caller tries to make a rule live without the right to do so."""


class ProposalStateError(ValueError):
    pass


@dataclass(frozen=True)
class ConsoleUser:
    tenant_id: str
    user_id: str
    email: str
    display_name: str
    role: str

    @property
    def actor(self) -> str:
        return f"{self.role}:{self.email}"


def require_approver(user: ConsoleUser) -> None:
    if user.role not in APPROVER_ROLES:
        raise ApprovalError(f"role '{user.role}' may not approve, activate, retire or roll back rules")


def _audit(conn: Any, tenant_id: str, actor: str, action: str, entity_type: str, entity_id: str,
           payload: dict[str, Any]) -> int:
    seq, _ = PostgresAuditLog.append(conn, tenant_id, AuditEvent(
        actor=actor, action=action, entity_type=entity_type, entity_id=entity_id, payload=payload))
    return seq


class RuleRegistry:
    def __init__(self, db: Database):
        self.db = db

    # ------------------------------------------------------------------ ids
    @staticmethod
    def allocate_rule_ids(conn: Any, tenant_id: str, n: int) -> list[str]:
        row = conn.execute(
            "SELECT coalesce(max(substring(rule_id from 3)::int), 0) AS m FROM ("
            " SELECT rule_id FROM rules WHERE tenant_id = %s"
            " UNION ALL SELECT rule_id FROM rule_proposals WHERE tenant_id = %s) x",
            (tenant_id, tenant_id)).fetchone()
        start = int(row["m"]) + 1
        return [f"R-{i:04d}" for i in range(start, start + n)]

    # ------------------------------------------------------------------ proposals
    @staticmethod
    def insert_proposal(conn: Any, tenant_id: str, *, kind: str, rule_id: str, definition: dict | None,
                        rationale: str, created_by: str, base_version: int | None = None,
                        expected: dict | None = None, backtest: dict | None = None,
                        samples: dict | None = None, lint: list | None = None,
                        run_id: str | None = None) -> str:
        pid = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO rule_proposals (tenant_id, proposal_id, run_id, kind, rule_id, base_version, definition,"
            " rationale, expected, backtest, samples, lint, created_by)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (tenant_id, pid, run_id, kind, rule_id, base_version,
             Jsonb(definition) if definition is not None else None, rationale,
             Jsonb(expected or {}), Jsonb(backtest or {}), Jsonb(samples or {}), Jsonb(lint or []), created_by))
        _audit(conn, tenant_id, created_by, "rule.proposed", "rule_proposal", pid,
               {"kind": kind, "rule_id": rule_id, "base_version": base_version, "run_id": run_id})
        return pid

    def propose_manual(self, user: ConsoleUser, definition: dict, rationale: str) -> str:
        """A person writes a rule. It still goes through the same queue and approval."""
        with self.db.tenant_tx(user.tenant_id) as conn:
            rid = self.allocate_rule_ids(conn, user.tenant_id, 1)[0]
            definition = {**definition, "id": rid}
            issues = lint_rule_set([definition], existing=self._live_definitions(conn, user.tenant_id))
            if has_errors(issues):
                raise ProposalStateError("; ".join(i.message for i in issues if i.level == "error"))
            return self.insert_proposal(conn, user.tenant_id, kind="new", rule_id=rid, definition=definition,
                                        rationale=rationale, created_by=user.actor,
                                        lint=[i.as_dict() for i in issues])

    def list_proposals(self, tenant_id: str, status: str | None = "pending") -> list[dict[str, Any]]:
        with self.db.tenant_tx(tenant_id) as conn:
            q = ("SELECT p.*, u.display_name AS reviewer_name FROM rule_proposals p "
                 "LEFT JOIN users u ON u.tenant_id = p.tenant_id AND u.user_id = p.reviewed_by WHERE p.tenant_id = %s")
            args: list[Any] = [tenant_id]
            if status:
                q += " AND p.status = %s"
                args.append(status)
            rows = conn.execute(q + " ORDER BY p.created_at, p.rule_id", args).fetchall()
            live = {r["rule_id"]: r for r in self._live_rows(conn, tenant_id)}
        for r in rows:
            cur = live.get(r["rule_id"])
            r["current"] = ({"version": cur["version"], "status": cur["status"], "definition": cur["definition"]}
                            if cur else None)
        return rows

    def get_proposal(self, conn: Any, tenant_id: str, proposal_id: str, lock: bool = False) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM rule_proposals WHERE tenant_id = %s AND proposal_id = %s" + (" FOR UPDATE" if lock else ""),
            (tenant_id, proposal_id)).fetchone()
        if row is None:
            raise ProposalStateError("proposal not found")
        return row

    # ------------------------------------------------------------------ review actions
    def approve(self, user: ConsoleUser, proposal_id: str, mode: str = "activate",
                edited_definition: dict | None = None, note: str | None = None) -> dict[str, Any]:
        """Approve a proposal: activate it, or run it in shadow mode first.

        A proposal already in shadow mode can be approved again with mode="activate"
        to promote it. Editing before approval creates the edited version, and the
        edit itself is recorded in the audit log.
        """
        require_approver(user)
        if mode not in ("activate", "shadow"):
            raise ValueError("mode must be activate or shadow")
        with self.db.tenant_tx(user.tenant_id) as conn:
            p = self.get_proposal(conn, user.tenant_id, proposal_id, lock=True)
            allowed = {"pending"} | ({"shadow"} if mode == "activate" else set())
            if p["status"] not in allowed:
                raise ProposalStateError(f"proposal is {p['status']}, not reviewable for {mode}")
            if p["kind"] == "retire":
                if mode != "activate":
                    raise ProposalStateError("a retirement cannot run in shadow mode")
                result = self._retire(conn, user, p["rule_id"], note or p["rationale"], proposal_id)
                self._close_proposal(conn, user, proposal_id, "approved", note)
                return result

            definition = dict(edited_definition) if edited_definition is not None else dict(p["definition"])
            definition["id"] = p["rule_id"]
            existing = [d for d in self._live_definitions(conn, user.tenant_id) if d["id"] != p["rule_id"]]
            issues = lint_rule_set([definition], existing=existing)
            if has_errors(issues):
                raise ProposalStateError("; ".join(i.message for i in issues if i.level == "error"))
            rd = RuleDefinition.parse(definition)

            if p["status"] == "shadow":
                # Promotion: the same version that ran in shadow becomes active under a new approval.
                live = self._live_row(conn, user.tenant_id, p["rule_id"])
                if live is None or live["status"] != "shadow" or live["proposal_id"] != p["proposal_id"]:
                    raise ProposalStateError("the shadow version for this proposal is no longer live")
                if edited_definition is not None and rd.to_dict() != RuleDefinition.parse(live["definition"]).to_dict():
                    raise ProposalStateError("edit a shadow rule by proposing a new version")
                approval_id = self._insert_approval(conn, user, p["rule_id"], live["version"], "activate",
                                                    proposal_id, note)
                conn.execute(
                    "UPDATE rule_versions SET status = 'active', approval_id = %s "
                    "WHERE tenant_id = %s AND rule_id = %s AND version = %s",
                    (approval_id, user.tenant_id, p["rule_id"], live["version"]))
                version = live["version"]
            else:
                conn.execute(
                    "INSERT INTO rules (tenant_id, rule_id, name, created_by) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (tenant_id, rule_id) DO UPDATE SET name = EXCLUDED.name",
                    (user.tenant_id, p["rule_id"], rd.name, p["created_by"]))
                version = self._next_version(conn, user.tenant_id, p["rule_id"])
                conn.execute(
                    "INSERT INTO rule_versions (tenant_id, rule_id, version, definition, status, proposal_id,"
                    " backtest, created_by) VALUES (%s,%s,%s,%s,'pending_approval',%s,%s,%s)",
                    (user.tenant_id, p["rule_id"], version, Jsonb(rd.to_dict()), proposal_id,
                     Jsonb(p["backtest"].get("after", {}) if p["backtest"] else {}), p["created_by"]))
                approval_id = self._insert_approval(conn, user, p["rule_id"], version,
                                                    "activate" if mode == "activate" else "shadow", proposal_id, note)
                self._demote_live(conn, user, p["rule_id"], keep_version=version)
                conn.execute(
                    "UPDATE rule_versions SET status = %s, approval_id = %s "
                    "WHERE tenant_id = %s AND rule_id = %s AND version = %s",
                    ("active" if mode == "activate" else "shadow", approval_id, user.tenant_id, p["rule_id"], version))

            self._close_proposal(conn, user, proposal_id, "approved" if mode == "activate" else "shadow", note)
            _audit(conn, user.tenant_id, user.actor, f"rule.{'activated' if mode == 'activate' else 'shadowed'}",
                   "rule", p["rule_id"], {
                       "version": version, "proposal_id": proposal_id, "approval_id": approval_id,
                       "edited": edited_definition is not None, "fingerprint": rd.logic_fingerprint(), "note": note,
                   })
        return {"rule_id": p["rule_id"], "version": version, "status": "active" if mode == "activate" else "shadow",
                "approval_id": approval_id}

    def reject(self, user: ConsoleUser, proposal_id: str, reason: str) -> None:
        require_approver(user)
        reason = (reason or "").strip()
        if len(reason) < 3:
            raise ProposalStateError("a reason is required to reject a proposal")
        with self.db.tenant_tx(user.tenant_id) as conn:
            p = self.get_proposal(conn, user.tenant_id, proposal_id, lock=True)
            if p["status"] not in ("pending", "shadow"):
                raise ProposalStateError(f"proposal is {p['status']}")
            if p["status"] == "shadow":
                self._demote_live(conn, user, p["rule_id"], keep_version=None, only_shadow=True)
            self._close_proposal(conn, user, proposal_id, "rejected", reason)
            _audit(conn, user.tenant_id, user.actor, "rule.rejected", "rule_proposal", proposal_id,
                   {"rule_id": p["rule_id"], "kind": p["kind"], "reason": reason})

    def retire(self, user: ConsoleUser, rule_id: str, note: str) -> dict[str, Any]:
        require_approver(user)
        with self.db.tenant_tx(user.tenant_id) as conn:
            return self._retire(conn, user, rule_id, note, None)

    def rollback(self, user: ConsoleUser, rule_id: str, to_version: int, note: str) -> dict[str, Any]:
        """Re-activate an earlier version under a new approval record."""
        require_approver(user)
        with self.db.tenant_tx(user.tenant_id) as conn:
            target = conn.execute(
                "SELECT * FROM rule_versions WHERE tenant_id = %s AND rule_id = %s AND version = %s FOR UPDATE",
                (user.tenant_id, rule_id, to_version)).fetchone()
            if target is None:
                raise ProposalStateError("no such version")
            if target["status"] == "active":
                raise ProposalStateError("that version is already active")
            if target["approval_id"] is None:
                raise ProposalStateError("only a version that was approved before can be rolled back to")
            RuleDefinition.parse(target["definition"])
            approval_id = self._insert_approval(conn, user, rule_id, to_version, "rollback", None, note)
            self._demote_live(conn, user, rule_id, keep_version=to_version)
            conn.execute(
                "UPDATE rule_versions SET status = 'active', approval_id = %s, retired_at = NULL "
                "WHERE tenant_id = %s AND rule_id = %s AND version = %s",
                (approval_id, user.tenant_id, rule_id, to_version))
            _audit(conn, user.tenant_id, user.actor, "rule.rolled_back", "rule", rule_id,
                   {"to_version": to_version, "approval_id": approval_id, "note": note})
        return {"rule_id": rule_id, "version": to_version, "status": "active", "approval_id": approval_id}

    # ------------------------------------------------------------------ reads
    def list_rules(self, tenant_id: str) -> list[dict[str, Any]]:
        with self.db.tenant_tx(tenant_id) as conn:
            versions = conn.execute(
                "SELECT v.rule_id, v.version, v.status, v.definition, v.backtest, v.created_by, v.created_at,"
                " v.activated_at, v.retired_at, v.proposal_id, a.decision AS approval_decision,"
                " a.approved_at, u.display_name AS approved_by_name, a.approver_role"
                " FROM rule_versions v"
                " LEFT JOIN rule_approvals a ON a.tenant_id = v.tenant_id AND a.approval_id = v.approval_id"
                " LEFT JOIN users u ON u.tenant_id = a.tenant_id AND u.user_id = a.approved_by"
                " WHERE v.tenant_id = %s ORDER BY v.rule_id, v.version", (tenant_id,)).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for v in versions:
            r = out.setdefault(v["rule_id"], {"rule_id": v["rule_id"], "versions": [], "live": None})
            r["versions"].append(v)
            if v["status"] in ("active", "shadow"):
                r["live"] = v
        for r in out.values():
            latest = r["live"] or r["versions"][-1]
            r["name"] = latest["definition"]["name"]
            r["status"] = latest["status"] if r["live"] else "retired"
            r["severity"] = latest["definition"]["severity"]
            r["score"] = latest["definition"]["score"]
            r["typology"] = latest["definition"].get("typology")
            r["current_version"] = latest["version"]
        return sorted(out.values(), key=lambda r: r["rule_id"])

    def load_rule_set(self, tenant_id: str) -> RuleSet:
        with self.db.tenant_tx(tenant_id) as conn:
            head = conn.execute("SELECT version FROM rule_set_head WHERE tenant_id = %s", (tenant_id,)).fetchone()
            rows = self._live_rows(conn, tenant_id)
            st = conn.execute("SELECT settings FROM tenant_settings WHERE tenant_id = %s", (tenant_id,)).fetchone()
        thresholds = (st["settings"] if st else {}).get("band_thresholds", DEFAULT_THRESHOLDS)
        return RuleSet.build(tenant_id, int(head["version"]) if head else 0, rows, validate_thresholds(thresholds))

    @staticmethod
    def _live_rows(conn: Any, tenant_id: str) -> list[dict[str, Any]]:
        return conn.execute(
            "SELECT rule_id, version, status, definition, proposal_id FROM rule_versions "
            "WHERE tenant_id = %s AND status IN ('active', 'shadow') ORDER BY rule_id", (tenant_id,)).fetchall()

    def _live_definitions(self, conn: Any, tenant_id: str) -> list[dict[str, Any]]:
        return [r["definition"] for r in self._live_rows(conn, tenant_id)]

    @staticmethod
    def _live_row(conn: Any, tenant_id: str, rule_id: str) -> dict[str, Any] | None:
        return conn.execute(
            "SELECT * FROM rule_versions WHERE tenant_id = %s AND rule_id = %s AND status IN ('active','shadow')",
            (tenant_id, rule_id)).fetchone()

    @staticmethod
    def _next_version(conn: Any, tenant_id: str, rule_id: str) -> int:
        row = conn.execute("SELECT coalesce(max(version), 0) + 1 AS v FROM rule_versions "
                           "WHERE tenant_id = %s AND rule_id = %s", (tenant_id, rule_id)).fetchone()
        return int(row["v"])

    # ------------------------------------------------------------------ internals
    @staticmethod
    def _insert_approval(conn: Any, user: ConsoleUser, rule_id: str, version: int, decision: str,
                         proposal_id: str | None, note: str | None) -> str:
        aid = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO rule_approvals (tenant_id, approval_id, proposal_id, rule_id, version, decision,"
            " approved_by, approver_role, note) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (user.tenant_id, aid, proposal_id, rule_id, version, decision, user.user_id, user.role, note))
        return aid

    def _demote_live(self, conn: Any, user: ConsoleUser, rule_id: str, keep_version: int | None,
                     only_shadow: bool = False) -> None:
        live = self._live_row(conn, user.tenant_id, rule_id)
        if live is None or live["version"] == keep_version:
            return
        if only_shadow and live["status"] != "shadow":
            return
        conn.execute("UPDATE rule_versions SET status = 'retired' WHERE tenant_id = %s AND rule_id = %s AND version = %s",
                     (user.tenant_id, rule_id, live["version"]))

    def _retire(self, conn: Any, user: ConsoleUser, rule_id: str, note: str, proposal_id: str | None) -> dict[str, Any]:
        live = self._live_row(conn, user.tenant_id, rule_id)
        if live is None:
            raise ProposalStateError(f"{rule_id} has no live version to retire")
        approval_id = self._insert_approval(conn, user, rule_id, live["version"], "retire", proposal_id, note)
        conn.execute("UPDATE rule_versions SET status = 'retired' WHERE tenant_id = %s AND rule_id = %s AND version = %s",
                     (user.tenant_id, rule_id, live["version"]))
        _audit(conn, user.tenant_id, user.actor, "rule.retired", "rule", rule_id,
               {"version": live["version"], "approval_id": approval_id, "note": note, "proposal_id": proposal_id})
        return {"rule_id": rule_id, "version": live["version"], "status": "retired", "approval_id": approval_id}

    @staticmethod
    def _close_proposal(conn: Any, user: ConsoleUser, proposal_id: str, status: str, reason: str | None) -> None:
        conn.execute(
            "UPDATE rule_proposals SET status = %s, reviewed_by = %s, reviewed_at = now(), review_reason = %s "
            "WHERE tenant_id = %s AND proposal_id = %s",
            (status, user.user_id, reason, user.tenant_id, proposal_id))


class RuleSetCache:
    """Per-tenant compiled rule sets, reloaded when the database's rule-set version moves.

    The version check is one indexed primary-key read, done at most once per
    `check_interval` seconds per tenant, so an approval takes effect within about a
    second in every process without a restart.
    """

    def __init__(self, registry: RuleRegistry, check_interval: float = 1.0):
        self.registry = registry
        self.check_interval = check_interval
        self._sets: dict[str, RuleSet] = {}
        self._checked: dict[str, float] = {}
        self._lock = threading.Lock()

    def get(self, tenant_id: str) -> RuleSet:
        now = time.monotonic()
        cur = self._sets.get(tenant_id)
        if cur is not None and now - self._checked.get(tenant_id, 0) < self.check_interval:
            return cur
        with self.registry.db.tenant_tx(tenant_id) as conn:
            head = conn.execute("SELECT version FROM rule_set_head WHERE tenant_id = %s", (tenant_id,)).fetchone()
            settings_row = conn.execute("SELECT updated_at FROM tenant_settings WHERE tenant_id = %s",
                                        (tenant_id,)).fetchone()
        version = (int(head["version"]) if head else 0, settings_row["updated_at"] if settings_row else None)
        with self._lock:
            self._checked[tenant_id] = now
            if cur is None or getattr(cur, "_cache_key", None) != version:
                cur = self.registry.load_rule_set(tenant_id)
                cur._cache_key = version  # type: ignore[attr-defined]
                self._sets[tenant_id] = cur
        return cur

    def invalidate(self, tenant_id: str | None = None) -> None:
        with self._lock:
            if tenant_id is None:
                self._sets.clear()
                self._checked.clear()
            else:
                self._sets.pop(tenant_id, None)
                self._checked.pop(tenant_id, None)
