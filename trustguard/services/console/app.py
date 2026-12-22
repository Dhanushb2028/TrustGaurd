"""Analyst Console API (build prompt section 10) and static host for the web console.

Roles (RBAC, checked on every request with the role re-read from the database):
  analyst            work cases, review autonomous actions, propose rules
  senior_analyst     + approve, reject, edit, shadow, roll back and retire rules
  admin              + users, autonomy level, settings, API keys
  auditor            read-only everywhere, including the audit log
  trustguard_support break-glass, read-only, time-limited (access_expires_at), every login audited

Run:  uvicorn --factory services.console.app:create_app --host 0.0.0.0 --port 8080
"""
from __future__ import annotations

import logging
import os
import shutil
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from services.audit.log import AuditEvent, PostgresAuditLog
from services.common.config import Settings, get_settings
from services.common.db import Database
from services.common.kms import LocalKms
from services.console import data_import as _di
from services.console import metrics, roi_pdf
from services.console.users import ROLES, create_user, hash_password, issue_token, read_token, verify_password
from services.features.backends import RedisBackend, make_redis
from services.orchestrator.actions import ActionError, ActionService, graduation_status
from services.models.sentinel import LIKELY_FRAUD, LIKELY_LEGIT, MODEL_NAME
from services.orchestrator.policy import POLICY_TABLE
from services.rule_engine.dsl import RuleDefinition, RuleSyntaxError
from services.rule_engine.linter import lint_rule_set
from services.rule_engine.registry import ApprovalError, ConsoleUser, ProposalStateError, RuleRegistry
from services.rule_generator.backtest import backtest_rule
from services.rule_generator.profile import load_feature_frame, load_label_history, split_train_holdout
from services.models.registry import ModelRegistry
from services.rule_generator.service import RuleGenerationService, labels_since_last_update
from services.tenants.admin import TenantAdmin
from services.tenants.models import AUTONOMY_LEVEL_NAMES, PLAN_LIMITS, PlanTier
from services.tenants.settings import merged, validate_update

log = logging.getLogger("trustguard.console")
# The built console: ./web/console/dist from the working directory (Docker: /app), else next to the source tree.
WEB_DIST = next((p for p in (Path("web/console/dist").resolve(), Path(__file__).resolve().parents[2] / "web" / "console" / "dist")
                 if p.exists()), Path("web/console/dist").resolve())
WORKERS = {"analyst", "senior_analyst", "admin"}
APPROVERS = {"senior_analyst", "admin"}
AUDIT_READERS = {"admin", "auditor", "trustguard_support"}


class LoginIn(BaseModel):
    tenant: str
    email: str
    password: str


class CaseActionIn(BaseModel):
    action: str
    note: str | None = Field(default=None, max_length=2000)


class ApproveIn(BaseModel):
    mode: str = "activate"
    definition: dict[str, Any] | None = None
    note: str | None = Field(default=None, max_length=2000)


class RejectIn(BaseModel):
    reason: str = Field(min_length=3, max_length=2000)


class ManualRuleIn(BaseModel):
    definition: dict[str, Any]
    rationale: str = Field(min_length=3, max_length=2000)


class RollbackIn(BaseModel):
    version: int
    note: str = Field(min_length=3, max_length=2000)


class NoteIn(BaseModel):
    note: str = Field(min_length=3, max_length=2000)


class ReviewIn(BaseModel):
    verdict: str
    note: str | None = None


class ReplyIn(BaseModel):
    text: str = Field(max_length=400)


class AutonomyIn(BaseModel):
    level: int = Field(ge=0, le=3)
    reason: str = Field(min_length=3, max_length=500)


class UserIn(BaseModel):
    email: str
    display_name: str = Field(min_length=1, max_length=120)
    role: str
    password: str = Field(min_length=10)
    access_hours: int | None = Field(default=None, ge=1, le=72)


class UserPatch(BaseModel):
    role: str | None = None
    active: bool | None = None


class KeyIn(BaseModel):
    label: str = Field(min_length=1, max_length=80)


class GenerateIn(BaseModel):
    kind: str = "update"


def _jsonable(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, datetime):
        return v.isoformat()
    if hasattr(v, "is_finite") or type(v).__name__ == "Decimal":
        return float(v)
    if type(v).__name__ in ("UUID", "IPv4Address", "IPv6Address", "IPv4Interface", "IPv6Interface"):
        return str(v)
    return v


def ok(data: Any) -> JSONResponse:
    return JSONResponse(_jsonable(data))


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    secret = (settings.console_session_secret or settings.kms_master_key_b64 or "dev-only-secret").encode()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db = Database(settings.database_url, settings.db_pool_min, settings.db_pool_max)
        db.open()
        app.state.db = db
        app.state.admin = TenantAdmin(settings.database_admin_url, LocalKms.from_b64(settings.kms_master_key_b64))
        try:
            backend = RedisBackend(make_redis(settings.redis_url))
        except Exception:  # noqa: BLE001
            backend = None
        app.state.registry = RuleRegistry(db)
        app.state.actions = ActionService(db, backend)
        app.state.generator = RuleGenerationService(db, settings)
        app.state.models = ModelRegistry(db, app.state.generator.offline)
        app.state.jobs = {}
        app.state.model_jobs = {}
        app.state.import_jobs: dict = {}
        app.state.import_uploads: dict = {}
        stop = threading.Event()
        app.state.stop = stop
        t = threading.Thread(target=_background_loop, args=(app, settings, stop), daemon=True, name="console-sweeper")
        t.start()
        yield
        stop.set()
        db.close()

    app = FastAPI(title="TrustGuard AI Analyst Console API", version="0.2.0", lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=[settings.console_origin], allow_credentials=False,
                       allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"], allow_headers=["Authorization", "Content-Type"])

    # ------------------------------------------------------------------ auth
    def current_user(request: Request, authorization: str | None = Header(default=None)) -> ConsoleUser:
        token = (authorization or "").removeprefix("Bearer ").strip()
        claims = read_token(secret, token) if token else None
        if not claims:
            raise HTTPException(401, "sign in required")
        with request.app.state.db.tenant_tx(claims["tid"]) as conn:
            u = conn.execute("SELECT * FROM users WHERE tenant_id = %s AND user_id = %s", (claims["tid"], claims["uid"])).fetchone()
        if not u or not u["active"]:
            raise HTTPException(401, "account disabled")
        if u["access_expires_at"] and u["access_expires_at"] < datetime.now(timezone.utc):
            raise HTTPException(401, "break-glass access has expired")
        return ConsoleUser(str(u["tenant_id"]), str(u["user_id"]), u["email"], u["display_name"], u["role"])

    def need(*roles: str):
        def dep(user: ConsoleUser = Depends(current_user)) -> ConsoleUser:
            if user.role not in roles:
                raise HTTPException(403, f"your role ({user.role}) cannot do this")
            return user
        return dep

    @app.get("/api/login/tenants")
    def login_tenants(request: Request):
        with request.app.state.db.system_tx() as conn:
            return ok(conn.execute("SELECT * FROM list_login_tenants()").fetchall())

    @app.post("/api/login")
    def login(body: LoginIn, request: Request):
        with request.app.state.db.system_tx() as conn:
            row = conn.execute("SELECT * FROM auth_lookup_user(%s, %s)", (body.tenant, body.email)).fetchone()
        # Same answer and similar time for unknown user and wrong password.
        good = verify_password(body.password, row["password_hash"] if row else hash_password("x" * 12))
        if not row or not good or not row["active"] or row["tenant_status"] == "suspended":
            raise HTTPException(401, "email or password is incorrect")
        if row["access_expires_at"] and row["access_expires_at"] < datetime.now(timezone.utc):
            raise HTTPException(401, "break-glass access has expired")
        tid = str(row["tenant_id"])
        with request.app.state.db.tenant_tx(tid) as conn:
            conn.execute("UPDATE users SET last_login_at = now() WHERE tenant_id = %s AND user_id = %s", (tid, row["user_id"]))
            PostgresAuditLog.append(conn, tid, AuditEvent(
                actor=f"{row['role']}:{body.email.lower()}", action="console.login", entity_type="user",
                entity_id=str(row["user_id"]), payload={"break_glass": row["role"] == "trustguard_support"}))
        token = issue_token(secret, {"tid": tid, "uid": str(row["user_id"])}, settings.console_session_hours)
        return ok({"token": token, "user": {"name": row["display_name"], "role": row["role"], "email": body.email.lower()}})

    @app.get("/api/me")
    def me(request: Request, user: ConsoleUser = Depends(current_user)):
        t = request.app.state.admin.get_tenant(user.tenant_id)
        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            pending = conn.execute("SELECT count(*) AS n FROM rule_proposals WHERE tenant_id = %s AND status = 'pending'",
                                   (user.tenant_id,)).fetchone()["n"]
            open_cases = conn.execute("SELECT count(*) AS n FROM cases WHERE tenant_id = %s AND status <> 'closed'",
                                      (user.tenant_id,)).fetchone()["n"]
            unread = conn.execute("SELECT count(*) AS n FROM notifications WHERE tenant_id = %s AND read_at IS NULL",
                                  (user.tenant_id,)).fetchone()["n"]
            pending_models = conn.execute("SELECT count(*) AS n FROM model_versions WHERE tenant_id = %s "
                                          "AND status = 'candidate'", (user.tenant_id,)).fetchone()["n"]
        return ok({"user": {"name": user.display_name, "email": user.email, "role": user.role, "id": user.user_id},
                   "tenant": {"id": user.tenant_id, "slug": t.slug, "name": t.display_name, "is_demo": t.is_demo,
                              "plan": t.plan_tier.value, "autonomy_level": t.autonomy_level,
                              "autonomy_name": AUTONOMY_LEVEL_NAMES[t.autonomy_level], "status": t.status},
                   "counts": {"pending_rules": pending, "pending_models": pending_models, "open_cases": open_cases,
                              "unread_notifications": unread}})

    # ------------------------------------------------------------------ alert queue and cases
    @app.get("/api/alerts")
    def alerts(request: Request, status: str = "open", severity: str | None = None, q: str | None = None,
               limit: int = Query(200, le=1000), user: ConsoleUser = Depends(current_user)):
        where, args = ["c.tenant_id = %s"], [user.tenant_id]
        if status == "open":
            where.append("c.status <> 'closed'")
        elif status == "new":
            where.append("c.status = 'open'")
        elif status != "all":
            where.append("c.status = %s")
            args.append(status)
        if severity:
            where.append("c.severity = %s")
            args.append(severity)
        if q:
            where.append("(c.member_id ILIKE %s OR c.transaction_id ILIKE %s OR c.summary ILIKE %s)")
            args += [f"%{q}%"] * 3
        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            rows = conn.execute(
                "SELECT c.case_id, c.transaction_id, c.member_id, c.severity, c.priority, c.status, c.origin, c.summary,"
                " c.opened_at, c.sla_due_at, c.resolution, t.amount, t.ts AS txn_ts, t.transaction_type, t.channel,"
                " d.score, d.band, d.action, u.display_name AS assignee,"
                " (SELECT count(*) FROM case_transactions ct WHERE ct.tenant_id = c.tenant_id AND ct.case_id = c.case_id"
                "  AND ct.role = 'related') AS related_count"
                " FROM cases c JOIN transactions t USING (tenant_id, transaction_id)"
                " JOIN decisions d USING (tenant_id, transaction_id)"
                " LEFT JOIN users u ON u.tenant_id = c.tenant_id AND u.user_id = c.assigned_to"
                f" WHERE {' AND '.join(where)}"
                " ORDER BY (c.priority = 'urgent') DESC, c.sla_due_at ASC LIMIT %s", (*args, limit)).fetchall()
        return ok({"alerts": rows, "now": datetime.now(timezone.utc)})

    @app.get("/api/cases/{case_id}")
    def case_detail(case_id: str, request: Request, user: ConsoleUser = Depends(current_user)):
        tid = user.tenant_id
        with request.app.state.db.tenant_tx(tid) as conn:
            case = conn.execute("SELECT * FROM cases WHERE tenant_id = %s AND case_id = %s", (tid, case_id)).fetchone()
            if not case:
                raise HTTPException(404, "case not found")
            txn_id, member = case["transaction_id"], case["member_id"]
            t = conn.execute(
                "SELECT transaction_id, member_id, ts, amount, currency, transaction_type, direction, merchant_id,"
                " merchant_name, mcc, merchant_country, merchant_city, channel, device_id, ip_address::text AS ip_address,"
                " geo_lat, geo_lon, auth_method, is_new_payee, label, label_source, label_ts"
                " FROM transactions WHERE tenant_id = %s AND transaction_id = %s", (tid, txn_id)).fetchone()
            d = conn.execute("SELECT * FROM decisions WHERE tenant_id = %s AND transaction_id = %s", (tid, txn_id)).fetchone()
            f = conn.execute("SELECT features FROM transaction_features WHERE tenant_id = %s AND transaction_id = %s",
                             (tid, txn_id)).fetchone()
            timeline = conn.execute(
                "SELECT t.transaction_id, t.ts, t.amount, t.transaction_type, t.channel, t.merchant_name, t.merchant_city,"
                " t.geo_lat, t.geo_lon, t.device_id, t.label, d.action, d.score"
                " FROM transactions t LEFT JOIN decisions d USING (tenant_id, transaction_id)"
                " WHERE t.tenant_id = %s AND t.member_id = %s AND t.ts BETWEEN %s - interval '90 days' AND %s + interval '1 day'"
                " ORDER BY t.ts DESC LIMIT 300", (tid, member, t["ts"], t["ts"])).fetchall()
            devices = conn.execute(
                "SELECT device_id, min(ts) AS first_seen, max(ts) AS last_seen, count(*) AS transactions,"
                " array_agg(DISTINCT channel) AS channels FROM transactions WHERE tenant_id = %s AND member_id = %s"
                " AND device_id IS NOT NULL GROUP BY device_id ORDER BY first_seen", (tid, member)).fetchall()
            events = conn.execute("SELECT ts, actor, action, note FROM case_events WHERE tenant_id = %s AND case_id = %s"
                                  " ORDER BY event_no", (tid, case_id)).fetchall()
            hold = conn.execute("SELECT * FROM holds WHERE tenant_id = %s AND transaction_id = %s", (tid, txn_id)).fetchone()
            outreach = conn.execute(
                "SELECT o.* FROM member_outreach o JOIN case_transactions ct USING (tenant_id, transaction_id)"
                " WHERE o.tenant_id = %s AND ct.case_id = %s ORDER BY o.sent_at", (tid, case_id)).fetchall()
            related = conn.execute(
                "SELECT ct.transaction_id, ct.role, t.ts, t.amount, t.transaction_type, t.merchant_name, t.label,"
                " d.score, d.action, d.explanation->>'one_line' AS summary, h.status AS hold_status"
                " FROM case_transactions ct JOIN transactions t USING (tenant_id, transaction_id)"
                " JOIN decisions d USING (tenant_id, transaction_id)"
                " LEFT JOIN holds h ON h.tenant_id = ct.tenant_id AND h.transaction_id = ct.transaction_id"
                " WHERE ct.tenant_id = %s AND ct.case_id = %s ORDER BY t.ts", (tid, case_id)).fetchall()
            member_events = conn.execute(
                "SELECT ts, event_type FROM member_events WHERE tenant_id = %s AND member_id = %s"
                " AND ts BETWEEN %s - interval '30 days' AND %s ORDER BY ts", (tid, member, t["ts"], t["ts"])).fetchall()
        return ok({"case": case, "transaction": t, "decision": d, "features": f["features"] if f else {},
                   "timeline": timeline, "devices": devices, "events": events, "hold": hold, "outreach": outreach,
                   "related": related,
                   "member_events": member_events})

    @app.post("/api/cases/{case_id}/actions")
    def case_action(case_id: str, body: CaseActionIn, request: Request, user: ConsoleUser = Depends(need(*WORKERS))):
        t = request.app.state.admin.get_tenant(user.tenant_id)
        try:
            r = request.app.state.actions.case_action(user, case_id, body.action, body.note,
                                                      t.display_name.replace(" (DEMO)", ""))
        except ActionError as exc:
            raise HTTPException(409, str(exc)) from None
        _maybe_learn(request.app, settings, user.tenant_id)
        return ok(r)

    @app.post("/api/outreach/{outreach_id}/simulate-reply")
    def simulate_reply(outreach_id: str, body: ReplyIn, request: Request, user: ConsoleUser = Depends(need(*WORKERS))):
        """Demo tenants only: stands in for the member's phone. Real replies arrive at the
        signed ingestion endpoint POST /v1/outreach/replies."""
        if not request.app.state.admin.get_tenant(user.tenant_id).is_demo:
            raise HTTPException(403, "the member simulator is only available for demo institutions")
        try:
            r = request.app.state.actions.member_reply(user.tenant_id, outreach_id, body.text, via="demo-simulator")
        except ActionError as exc:
            raise HTTPException(404, str(exc)) from None
        _maybe_learn(request.app, settings, user.tenant_id)
        return ok(r)

    # ------------------------------------------------------------------ rules
    @app.get("/api/rules/proposals")
    def proposals(request: Request, status: str = "pending", user: ConsoleUser = Depends(current_user)):
        rows = request.app.state.registry.list_proposals(user.tenant_id, None if status == "all" else status)
        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            runs = {str(r["run_id"]): r for r in conn.execute(
                "SELECT run_id, kind, generator, model, created_at, summary FROM generation_runs WHERE tenant_id = %s",
                (user.tenant_id,)).fetchall()}
        for r in rows:
            r["run"] = runs.get(str(r["run_id"])) if r["run_id"] else None
        return ok({"proposals": rows})

    def _rule_error(exc: Exception) -> HTTPException:
        if isinstance(exc, ApprovalError):
            return HTTPException(403, str(exc))
        return HTTPException(409, str(exc))

    # ------------------------------------------------------------------ own models (Sentinel)
    @app.get("/api/models")
    def models(request: Request, user: ConsoleUser = Depends(current_user)):
        reg: ModelRegistry = request.app.state.models
        return ok({"versions": reg.list_versions(user.tenant_id),
                   "training": request.app.state.model_jobs.get(user.tenant_id) is not None,
                   "mode": settings.small_lm_mode,
                   "thresholds": {"likely_fraud": LIKELY_FRAUD, "likely_legit": LIKELY_LEGIT}})

    @app.post("/api/models/train")
    def train_model(request: Request, user: ConsoleUser = Depends(need(*APPROVERS))):
        started = _start_model_training(request.app, user.tenant_id, f"manual:{user.actor}")
        return ok({"status": "started" if started else "already_running"})

    @app.post("/api/models/{model_id}/approve")
    def approve_model(model_id: str, body: NoteIn, request: Request, user: ConsoleUser = Depends(need(*APPROVERS))):
        try:
            return ok(request.app.state.models.approve(user, model_id, body.note))
        except (ApprovalError, ProposalStateError) as exc:
            raise _rule_error(exc) from None

    @app.post("/api/models/{model_id}/reject")
    def reject_model(model_id: str, body: RejectIn, request: Request, user: ConsoleUser = Depends(need(*APPROVERS))):
        try:
            request.app.state.models.reject(user, model_id, body.reason)
        except (ApprovalError, ProposalStateError) as exc:
            raise _rule_error(exc) from None
        return ok({"status": "rejected"})

    @app.post("/api/models/{model_id}/rollback")
    def rollback_model(model_id: str, body: NoteIn, request: Request, user: ConsoleUser = Depends(need(*APPROVERS))):
        try:
            return ok(request.app.state.models.rollback(user, model_id, body.note))
        except (ApprovalError, ProposalStateError) as exc:
            raise _rule_error(exc) from None

    @app.post("/api/models/turn-off")
    def turn_off_model(body: NoteIn, request: Request, user: ConsoleUser = Depends(need(*APPROVERS))):
        try:
            return ok({"retired": request.app.state.models.turn_off(user, body.note)})
        except ApprovalError as exc:
            raise _rule_error(exc) from None

    @app.post("/api/rules/proposals/{proposal_id}/approve")
    def approve(proposal_id: str, body: ApproveIn, request: Request, user: ConsoleUser = Depends(need(*APPROVERS))):
        try:
            return ok(request.app.state.registry.approve(user, proposal_id, body.mode, body.definition, body.note))
        except (ApprovalError, ProposalStateError, RuleSyntaxError, ValueError) as exc:
            raise _rule_error(exc) from None

    @app.post("/api/rules/proposals/{proposal_id}/reject")
    def reject(proposal_id: str, body: RejectIn, request: Request, user: ConsoleUser = Depends(need(*APPROVERS))):
        try:
            request.app.state.registry.reject(user, proposal_id, body.reason)
        except (ApprovalError, ProposalStateError) as exc:
            raise _rule_error(exc) from None
        return ok({"status": "rejected"})

    @app.post("/api/rules/proposals")
    def propose(body: ManualRuleIn, request: Request, user: ConsoleUser = Depends(need(*WORKERS))):
        try:
            return ok({"proposal_id": request.app.state.registry.propose_manual(user, body.definition, body.rationale)})
        except (ProposalStateError, RuleSyntaxError) as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/rules/lint")
    def lint(body: dict[str, Any], request: Request, user: ConsoleUser = Depends(current_user)):
        definition = body.get("definition") or {}
        issues = lint_rule_set([definition], existing=[r["definition"] for r in
                                                       request.app.state.registry.list_proposals(user.tenant_id, "approved")
                                                       if r.get("definition") and r["rule_id"] != definition.get("id")])
        result: dict[str, Any] = {"issues": [i.as_dict() for i in issues]}
        if not any(i.level == "error" for i in issues) and body.get("backtest"):
            db = request.app.state.db
            frame = load_feature_frame(db, request.app.state.generator.offline, user.tenant_id)
            _, holdout = split_train_holdout(frame, load_label_history(db, user.tenant_id))
            if len(holdout):
                m, samples = backtest_rule(definition, holdout)
                result["backtest"] = {"after": m, "window": holdout.window}
                result["samples"] = samples
        return ok(result)

    @app.get("/api/rules")
    def rules(request: Request, user: ConsoleUser = Depends(current_user)):
        lib = request.app.state.registry.list_rules(user.tenant_id)
        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            perf = conn.execute(
                "SELECT r->>'rule_id' AS rule_id, date_trunc('week', d.txn_ts) AS week, count(*) AS fired,"
                " count(*) FILTER (WHERE t.label = 'fraud') AS confirmed, count(*) FILTER (WHERE t.label = 'legit') AS cleared"
                " FROM decisions d JOIN transactions t USING (tenant_id, transaction_id), jsonb_array_elements(d.fired) r"
                " WHERE d.tenant_id = %s GROUP BY 1, 2 ORDER BY 2", (user.tenant_id,)).fetchall()
            shadow = conn.execute(
                "SELECT r->>'rule_id' AS rule_id, count(*) AS would_fire, count(*) FILTER (WHERE t.label = 'fraud') AS confirmed"
                " FROM decisions d JOIN transactions t USING (tenant_id, transaction_id), jsonb_array_elements(d.shadow_fired) r"
                " WHERE d.tenant_id = %s GROUP BY 1", (user.tenant_id,)).fetchall()
        by: dict[str, list] = {}
        for p in perf:
            by.setdefault(p["rule_id"], []).append({"week": p["week"], "fired": p["fired"], "confirmed": p["confirmed"],
                                                    "cleared": p["cleared"]})
        sh = {s["rule_id"]: s for s in shadow}
        for r in lib:
            r["performance"] = by.get(r["rule_id"], [])
            r["shadow_stats"] = sh.get(r["rule_id"])
        return ok({"rules": lib})

    @app.post("/api/rules/{rule_id}/rollback")
    def rollback(rule_id: str, body: RollbackIn, request: Request, user: ConsoleUser = Depends(need(*APPROVERS))):
        try:
            return ok(request.app.state.registry.rollback(user, rule_id, body.version, body.note))
        except (ApprovalError, ProposalStateError) as exc:
            raise _rule_error(exc) from None

    @app.post("/api/rules/{rule_id}/retire")
    def retire(rule_id: str, body: NoteIn, request: Request, user: ConsoleUser = Depends(need(*APPROVERS))):
        try:
            return ok(request.app.state.registry.retire(user, rule_id, body.note))
        except (ApprovalError, ProposalStateError) as exc:
            raise _rule_error(exc) from None

    @app.post("/api/rules/generate")
    def generate(body: GenerateIn, request: Request, user: ConsoleUser = Depends(need(*APPROVERS))):
        if body.kind not in ("onboarding", "update"):
            raise HTTPException(422, "kind must be onboarding or update")
        _start_generation(request.app, user.tenant_id, body.kind, f"manual:{user.actor}")
        return ok({"status": "started"})

    @app.get("/api/rules/runs")
    def runs(request: Request, user: ConsoleUser = Depends(current_user)):
        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            rows = conn.execute(
                "SELECT run_id, kind, trigger, generator, model, prompt_version, input_tokens, output_tokens, cost_usd,"
                " attempts, status, error, summary, created_at, finished_at FROM generation_runs WHERE tenant_id = %s"
                " ORDER BY created_at DESC LIMIT 50", (user.tenant_id,)).fetchall()
        return ok({"runs": rows, "running": request.app.state.jobs.get(user.tenant_id) is not None,
                   "generator_mode": request.app.state.generator.generator_mode(),
                   "model": request.app.state.generator.model_label()})

    @app.get("/api/rules/runs/{run_id}/prompt")
    def run_prompt(run_id: str, request: Request, user: ConsoleUser = Depends(need("admin", "auditor", "senior_analyst"))):
        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            r = conn.execute("SELECT prompt, response FROM generation_runs WHERE tenant_id = %s AND run_id = %s",
                             (user.tenant_id, run_id)).fetchone()
        if not r:
            raise HTTPException(404, "not found")
        return ok(r)

    # ------------------------------------------------------------------ autonomous actions
    @app.get("/api/autonomous-actions")
    def autonomous(request: Request, user: ConsoleUser = Depends(current_user)):
        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            rows = conn.execute(
                "SELECT a.*, t.amount, t.transaction_type, t.member_id, t.merchant_name, c.case_id, c.status AS case_status,"
                " u.display_name AS reviewer FROM autonomous_actions a"
                " JOIN transactions t USING (tenant_id, transaction_id)"
                " LEFT JOIN cases c ON c.tenant_id = a.tenant_id AND c.transaction_id = a.transaction_id"
                " LEFT JOIN users u ON u.tenant_id = a.tenant_id AND u.user_id = a.reviewed_by"
                " WHERE a.tenant_id = %s ORDER BY a.created_at DESC LIMIT 500", (user.tenant_id,)).fetchall()
        return ok({"actions": rows})

    @app.post("/api/autonomous-actions/{action_id}/review")
    def review(action_id: str, body: ReviewIn, request: Request, user: ConsoleUser = Depends(need(*WORKERS))):
        try:
            request.app.state.actions.review_autonomous(user, action_id, body.verdict, body.note)
        except ActionError as exc:
            raise HTTPException(409, str(exc)) from None
        return ok({"status": "reviewed"})

    # ------------------------------------------------------------------ dashboard and ROI
    def _settings(request: Request, tid: str) -> dict[str, Any]:
        with request.app.state.db.tenant_tx(tid) as conn:
            row = conn.execute("SELECT settings FROM tenant_settings WHERE tenant_id = %s", (tid,)).fetchone()
        return merged(row["settings"] if row else None)

    @app.get("/api/dashboard")
    def dashboard(request: Request, days: int = Query(30, ge=1, le=365), user: ConsoleUser = Depends(current_user)):
        s = _settings(request, user.tenant_id)
        data = metrics.dashboard(request.app.state.db, user.tenant_id, days, float(s.get("minutes_per_review", 6)))
        t = request.app.state.admin.get_tenant(user.tenant_id)
        data["graduation"] = graduation_status(request.app.state.db, user.tenant_id, s, t.autonomy_level,
                                               PLAN_LIMITS[t.plan_tier].max_autonomy_level)
        return ok(data)

    def _roi(request: Request, user: ConsoleUser, days: int) -> tuple[dict[str, Any], Any]:
        t = request.app.state.admin.get_tenant(user.tenant_id)
        report = metrics.trial_roi(request.app.state.db, user.tenant_id, _settings(request, user.tenant_id),
                                   PLAN_LIMITS[t.plan_tier].monthly_price_usd, days)
        return report, t

    @app.get("/api/roi")
    def roi(request: Request, days: int = Query(60, ge=1, le=365), user: ConsoleUser = Depends(current_user)):
        report, t = _roi(request, user, days)
        return ok({**report, "plan": t.plan_tier.value, "institution": t.display_name, "is_demo": t.is_demo})

    @app.get("/api/roi.pdf")
    def roi_pdf_export(request: Request, days: int = Query(60, ge=1, le=365), user: ConsoleUser = Depends(current_user)):
        report, t = _roi(request, user, days)
        pdf = roi_pdf.render(report, t.display_name, t.plan_tier.value, t.is_demo)
        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            PostgresAuditLog.append(conn, user.tenant_id, AuditEvent(
                actor=user.actor, action="report.roi_exported", entity_type="tenant", entity_id=user.tenant_id,
                payload={"days": days}))
        return Response(pdf, media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="trustguard-trial-roi-{t.slug}.pdf"'})

    # ------------------------------------------------------------------ tenant admin
    @app.get("/api/admin")
    def admin_overview(request: Request, user: ConsoleUser = Depends(current_user)):
        t = request.app.state.admin.get_tenant(user.tenant_id)
        s = _settings(request, user.tenant_id)
        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            users = conn.execute("SELECT user_id, email, display_name, role, active, mfa_enabled, last_login_at,"
                                 " access_expires_at, created_at FROM users WHERE tenant_id = %s ORDER BY role, email",
                                 (user.tenant_id,)).fetchall()
            notes = conn.execute("SELECT * FROM notifications WHERE tenant_id = %s ORDER BY created_at DESC LIMIT 30",
                                 (user.tenant_id,)).fetchall()
            counts = conn.execute("SELECT (SELECT count(*) FROM transactions WHERE tenant_id = %s) AS transactions,"
                                  " (SELECT max(ts) FROM transactions WHERE tenant_id = %s) AS last_txn",
                                  (user.tenant_id, user.tenant_id)).fetchone()
        with psycopg.connect(settings.database_admin_url, row_factory=dict_row) as conn:
            keys = conn.execute("SELECT key_id, label, created_at, revoked_at FROM api_credentials WHERE tenant_id = %s"
                                " ORDER BY created_at", (user.tenant_id,)).fetchall()
        limits = PLAN_LIMITS[t.plan_tier]
        return ok({
            "tenant": {"name": t.display_name, "slug": t.slug, "plan": t.plan_tier.value, "status": t.status,
                       "trial_ends_at": t.trial_ends_at, "autonomy_level": t.autonomy_level, "is_demo": t.is_demo,
                       "timezone": t.timezone},
            "plan_limits": {"monthly_price_usd": limits.monthly_price_usd, "max_members": limits.max_members,
                            "max_autonomy_level": limits.max_autonomy_level},
            "plans": {p.value: {"monthly_price_usd": v.monthly_price_usd, "max_members": v.max_members,
                                "max_autonomy_level": v.max_autonomy_level} for p, v in PLAN_LIMITS.items()},
            "autonomy_levels": AUTONOMY_LEVEL_NAMES, "settings": s, "users": users if user.role in ("admin", "auditor") else [],
            "api_keys": keys if user.role == "admin" else [], "notifications": notes,
            "graduation": graduation_status(request.app.state.db, user.tenant_id, s, t.autonomy_level,
                                            limits.max_autonomy_level),
            "data_connections": {"transactions": counts["transactions"], "last_transaction": counts["last_txn"],
                                 "realtime_endpoint": "POST /v1/transactions (HMAC-signed)",
                                 "batch_endpoint": "POST /v1/transactions/batch (CSV or JSON Lines)",
                                 "generator_mode": request.app.state.generator.generator_mode(),
                                 "rule_model": request.app.state.generator.model_label(),
                                 "second_opinion": _second_opinion_label(request, settings, user.tenant_id)},
            "policy_table": POLICY_TABLE, "roles": ROLES,
        })

    @app.put("/api/admin/settings")
    def put_settings(body: dict[str, Any], request: Request, user: ConsoleUser = Depends(need("admin"))):
        try:
            patch = validate_update(body)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            cur = conn.execute("SELECT settings FROM tenant_settings WHERE tenant_id = %s FOR UPDATE",
                               (user.tenant_id,)).fetchone()
            new = {**(cur["settings"] if cur else {}), **patch}
            conn.execute("INSERT INTO tenant_settings (tenant_id, settings, updated_by) VALUES (%s,%s,%s)"
                         " ON CONFLICT (tenant_id) DO UPDATE SET settings = EXCLUDED.settings, updated_at = now(),"
                         " updated_by = EXCLUDED.updated_by", (user.tenant_id, Jsonb(new), user.actor))
            PostgresAuditLog.append(conn, user.tenant_id, AuditEvent(
                actor=user.actor, action="tenant.settings_changed", entity_type="tenant", entity_id=user.tenant_id,
                payload={"changed": patch}))
        return ok({"settings": merged(new)})

    @app.post("/api/admin/autonomy")
    def set_autonomy(body: AutonomyIn, request: Request, user: ConsoleUser = Depends(need("admin"))):
        try:
            t = request.app.state.admin.set_autonomy_level(user.tenant_id, body.level, actor=user.actor, reason=body.reason)
        except Exception as exc:  # noqa: BLE001 - plan cap (service and database) or bad level
            raise HTTPException(409, str(exc)) from None
        return ok({"autonomy_level": t.autonomy_level})

    @app.post("/api/admin/users")
    def add_user(body: UserIn, request: Request, user: ConsoleUser = Depends(need("admin"))):
        if body.role not in ROLES:
            raise HTTPException(422, "unknown role")
        if body.role == "trustguard_support" and not body.access_hours:
            raise HTTPException(422, "break-glass support access needs an expiry (access_hours)")
        try:
            uid = create_user(request.app.state.db, user.tenant_id, body.email, body.display_name, body.role,
                              body.password, body.access_hours)
        except (ValueError, psycopg.errors.UniqueViolation, psycopg.errors.CheckViolation) as exc:
            raise HTTPException(409, str(exc).splitlines()[0]) from None
        return ok({"user_id": uid})

    @app.patch("/api/admin/users/{user_id}")
    def patch_user(user_id: str, body: UserPatch, request: Request, user: ConsoleUser = Depends(need("admin"))):
        if body.role is not None and body.role not in ROLES:
            raise HTTPException(422, "unknown role")
        if user_id == user.user_id and (body.active is False or (body.role and body.role != "admin")):
            raise HTTPException(409, "you cannot remove your own admin access")
        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            if body.role is not None:
                conn.execute("UPDATE users SET role = %s WHERE tenant_id = %s AND user_id = %s", (body.role, user.tenant_id, user_id))
            if body.active is not None:
                conn.execute("UPDATE users SET active = %s WHERE tenant_id = %s AND user_id = %s", (body.active, user.tenant_id, user_id))
            PostgresAuditLog.append(conn, user.tenant_id, AuditEvent(
                actor=user.actor, action="user.changed", entity_type="user", entity_id=user_id,
                payload={"role": body.role, "active": body.active}))
        return ok({"status": "updated"})

    @app.post("/api/admin/api-keys")
    def add_key(body: KeyIn, request: Request, user: ConsoleUser = Depends(need("admin"))):
        key_id, secret_ = request.app.state.admin.issue_api_key(user.tenant_id, body.label, actor=user.actor)
        return ok({"key_id": key_id, "secret": secret_, "note": "Copy the secret now. It is not shown again."})

    @app.delete("/api/admin/api-keys/{key_id}")
    def revoke_key(key_id: str, request: Request, user: ConsoleUser = Depends(need("admin"))):
        with psycopg.connect(settings.database_admin_url) as conn:
            row = conn.execute("SELECT tenant_id FROM api_credentials WHERE key_id = %s", (key_id,)).fetchone()
        if not row or str(row[0]) != user.tenant_id:
            raise HTTPException(404, "no such key")
        request.app.state.admin.revoke_api_key(key_id, actor=user.actor)
        return ok({"status": "revoked"})

    @app.post("/api/notifications/read")
    def read_notifications(request: Request, user: ConsoleUser = Depends(current_user)):
        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            conn.execute("UPDATE notifications SET read_at = now() WHERE tenant_id = %s AND read_at IS NULL", (user.tenant_id,))
        return ok({"status": "ok"})

    # ------------------------------------------------------------------ audit log
    @app.get("/api/audit")
    def audit(request: Request, before: int | None = None, limit: int = Query(100, le=500), action: str | None = None,
              user: ConsoleUser = Depends(need(*AUDIT_READERS))):
        where, args = ["tenant_id = %s"], [user.tenant_id]
        if before:
            where.append("seq < %s")
            args.append(before)
        if action:
            where.append("action LIKE %s")
            args.append(action + "%")
        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            rows = conn.execute(f"SELECT seq, ts_us, actor, action, entity_type, entity_id, payload, prev_hash, entry_hash"
                                f" FROM audit_log WHERE {' AND '.join(where)} ORDER BY seq DESC LIMIT %s",
                                (*args, limit)).fetchall()
        return ok({"entries": rows})

    @app.get("/api/audit/verify")
    def audit_verify(request: Request, user: ConsoleUser = Depends(need(*AUDIT_READERS))):
        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            res = PostgresAuditLog.verify(conn, user.tenant_id)
        return ok({"ok": res.ok, "entries": res.entries_checked, "head_seq": res.head_seq, "head_hash": res.head_hash,
                   "error": res.error})

    @app.get("/api/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok"}

    # ------------------------------------------------------------------ data import (admin only)
    _IMPORT_MAX_BYTES = int(os.environ.get("TG_IMPORT_MAX_BYTES", _di.DEFAULT_MAX_BYTES))
    _UPLOAD_DIR = Path("var/uploads")

    class ImportJobIn(BaseModel):
        upload_id: str
        sandbox_name: str = Field(min_length=2, max_length=80)
        sandbox_password: str = Field(min_length=10, max_length=128)
        max_months: int | None = Field(default=None, ge=1, le=120)
        sample_customers: int | None = Field(default=None, ge=1000, le=5_000_000)
        run_benchmarks: bool = True

    @app.post("/api/import/uploads")
    async def import_upload(request: Request, filename: str = Query(..., max_length=256),
                            user: ConsoleUser = Depends(need("admin"))):
        """Stream a CSV or zip file to var/uploads/<id>/.

        Accepts raw body (Content-Type: application/octet-stream). XHR progress
        events fire on the upload bytes, so the browser progress bar works with
        any HTTP client that sends the file as the request body.
        """
        upload_id = str(uuid.uuid4())
        upload_dir = _UPLOAD_DIR / upload_id
        upload_dir.mkdir(parents=True, exist_ok=True)
        is_zip = filename.lower().endswith(".zip")
        raw_path = upload_dir / ("upload.zip" if is_zip else "data.csv")
        total = 0
        try:
            with open(raw_path, "wb") as fh:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > _IMPORT_MAX_BYTES:
                        fh.close()
                        shutil.rmtree(upload_dir, ignore_errors=True)
                        raise HTTPException(413, f"File exceeds the maximum allowed size "
                                                 f"({_IMPORT_MAX_BYTES:,} bytes).")
                    fh.write(chunk)
            if is_zip:
                try:
                    csv_path = _di.extract_zip(raw_path, upload_dir, _IMPORT_MAX_BYTES)
                    raw_path.unlink(missing_ok=True)
                except ValueError as exc:
                    shutil.rmtree(upload_dir, ignore_errors=True)
                    raise HTTPException(422, str(exc)) from None
            else:
                csv_path = raw_path

            fmt, _ = _di.detect_format(csv_path)
        except HTTPException:
            raise
        except ValueError as exc:
            shutil.rmtree(upload_dir, ignore_errors=True)
            raise HTTPException(422, str(exc)) from None
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(upload_dir, ignore_errors=True)
            raise HTTPException(500, f"Upload failed: {type(exc).__name__}") from None

        scan = _di.quick_scan(csv_path, fmt)
        meta = {
            "upload_id": upload_id,
            "format": fmt,
            "file_bytes": total,
            **scan,
        }
        request.app.state.import_uploads[upload_id] = {
            **meta,
            "csv_path": str(csv_path),
            "tenant_id": user.tenant_id,
            "created_by": user.user_id,
        }

        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            PostgresAuditLog.append(conn, user.tenant_id, AuditEvent(
                actor=user.actor, action="import.upload_created",
                entity_type="import_upload", entity_id=upload_id,
                payload={"format": fmt, "file_bytes": total,
                         "row_estimate": scan["row_estimate"]},
            ))
        return ok(meta)

    @app.post("/api/import/jobs")
    def import_start(body: ImportJobIn, request: Request, user: ConsoleUser = Depends(need("admin"))):
        up = request.app.state.import_uploads.get(body.upload_id)
        if not up:
            raise HTTPException(404, "Upload not found. It may have already been used or expired.")
        if up["tenant_id"] != user.tenant_id:
            raise HTTPException(403, "This upload belongs to a different tenant.")

        if not _di.acquire_import_slot():
            raise HTTPException(409, "Another import is already running on this server. "
                                     "Wait for it to finish before starting a new one.")

        job_id = str(uuid.uuid4())
        csv_path = Path(up["csv_path"])
        fmt = up["format"]
        date_range = up.get("date_range", {})

        # Remove from uploads dict so it can't be started twice
        del request.app.state.import_uploads[body.upload_id]

        jobs = request.app.state.import_jobs
        jobs[job_id] = {
            "job_id": job_id,
            "upload_id": body.upload_id,
            "format": fmt,
            "status": "running",
            "stage": "starting",
            "sandbox_name": body.sandbox_name,
            "rows_accepted": 0,
            "rows_rejected": 0,
            "members_loaded": 0,
            "sandbox_slug": None,
            "sandbox_tenant_id": None,
            "sandbox_users": [],
            "benchmark": {},
            "error": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

        with request.app.state.db.tenant_tx(user.tenant_id) as conn:
            PostgresAuditLog.append(conn, user.tenant_id, AuditEvent(
                actor=user.actor, action="import.job_queued",
                entity_type="import_job", entity_id=job_id,
                payload={"format": fmt, "sandbox_name": body.sandbox_name,
                         "run_benchmarks": body.run_benchmarks},
            ))

        def _run():
            _di.run_job(
                job_id=job_id,
                upload_id=body.upload_id,
                csv_path=csv_path,
                fmt=fmt,
                date_range=date_range,
                sandbox_name=body.sandbox_name,
                sandbox_password=body.sandbox_password,
                max_months=body.max_months,
                sample_customers=body.sample_customers,
                run_benchmarks=body.run_benchmarks,
                actor=user.actor,
                jobs=jobs,
                settings=settings,
            )

        t = threading.Thread(target=_run, daemon=True, name=f"import-{job_id[:8]}")
        t.start()
        return ok({"job_id": job_id, "status": "running"})

    @app.get("/api/import/jobs")
    def import_jobs(request: Request, user: ConsoleUser = Depends(need("admin"))):
        return ok({"jobs": list(request.app.state.import_jobs.values())})

    @app.get("/api/import/jobs/{job_id}")
    def import_job_detail(job_id: str, request: Request, user: ConsoleUser = Depends(need("admin"))):
        job = request.app.state.import_jobs.get(job_id)
        if not job:
            raise HTTPException(404, "Job not found.")
        return ok(job)

    # ------------------------------------------------------------------ web console
    if WEB_DIST.exists():
        app.mount("/assets", StaticFiles(directory=WEB_DIST / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str):
            if path.startswith("api/"):
                raise HTTPException(404)
            f = WEB_DIST / path
            return FileResponse(f if path and f.is_file() else WEB_DIST / "index.html")
    return app


# ---------------------------------------------------------------------------
# Background work: learning updates, reply-window expiry, automatic step-down
# ---------------------------------------------------------------------------
def _start_generation(app: FastAPI, tenant_id: str, kind: str, trigger: str) -> None:
    if app.state.jobs.get(tenant_id):
        return

    def run() -> None:
        try:
            gen = app.state.generator
            gen.onboard(tenant_id, trigger) if kind == "onboarding" else gen.update(tenant_id, trigger)
        finally:
            app.state.jobs.pop(tenant_id, None)
    t = threading.Thread(target=run, daemon=True, name=f"rulegen-{tenant_id[:8]}")
    app.state.jobs[tenant_id] = t
    t.start()


def _second_opinion_label(request: Request, settings: Settings, tenant_id: str) -> str:
    if settings.small_lm_mode != "sentinel":
        return f"self-hosted {settings.small_lm_mode} ({settings.small_lm_model})"
    av = request.app.state.models.active_version(tenant_id)
    return f"{MODEL_NAME} v{av[1]} (approved)" if av else "none approved yet: rules decide alone"


def _start_model_training(app: FastAPI, tenant_id: str, trigger: str) -> bool:
    """Train a challenger in the background. It waits as a candidate for approval."""
    if app.state.model_jobs.get(tenant_id):
        return False

    def run() -> None:
        try:
            app.state.models.train_candidate(tenant_id, trigger=trigger, created_by="service:model_trainer")
        except Exception:  # noqa: BLE001
            log.exception("model training failed tenant=%s", tenant_id)
        finally:
            app.state.model_jobs.pop(tenant_id, None)
    t = threading.Thread(target=run, daemon=True, name=f"modeltrain-{tenant_id[:8]}")
    app.state.model_jobs[tenant_id] = t
    t.start()
    return True


def _maybe_learn(app: FastAPI, settings: Settings, tenant_id: str) -> None:
    """Enough new labels since the last run: propose rule updates (they still need approval)."""
    try:
        with app.state.db.tenant_tx(tenant_id) as conn:
            row = conn.execute("SELECT settings FROM tenant_settings WHERE tenant_id = %s", (tenant_id,)).fetchone()
        s = merged(row["settings"] if row else None)
        if s["learning"].get("auto_update") and \
                labels_since_last_update(app.state.db, tenant_id) >= int(s["learning"]["labels_per_update"]):
            _start_generation(app, tenant_id, "update", "analyst_feedback_batch")
            if settings.small_lm_mode == "sentinel":
                _start_model_training(app, tenant_id, "analyst_feedback_batch")
    except Exception:  # noqa: BLE001
        log.exception("learning trigger check failed")


def _background_loop(app: FastAPI, settings: Settings, stop: threading.Event, every: float = 30.0) -> None:
    while not stop.wait(every):
        try:
            with psycopg.connect(settings.database_admin_url, row_factory=dict_row) as conn:
                tenants = conn.execute("SELECT tenant_id, plan_tier, autonomy_level FROM tenants WHERE status <> 'suspended'").fetchall()
        except Exception:  # noqa: BLE001
            continue
        for t in tenants:
            tid = str(t["tenant_id"])
            try:
                app.state.actions.expire_outreach(tid)
                if t["autonomy_level"] >= 2:
                    with app.state.db.tenant_tx(tid) as c:
                        row = c.execute("SELECT settings FROM tenant_settings WHERE tenant_id = %s", (tid,)).fetchone()
                    s = merged(row["settings"] if row else None)
                    g = graduation_status(app.state.db, tid, s, t["autonomy_level"],
                                          PLAN_LIMITS[PlanTier(t["plan_tier"])].max_autonomy_level)
                    if g["recommend_downgrade"]:
                        app.state.admin.set_autonomy_level(tid, t["autonomy_level"] - 1, actor="service:graduation",
                                                           reason=f"automatic step-down: precision "
                                                                  f"{g['precision_autonomous']} below target")
                        with app.state.db.tenant_tx(tid) as c:
                            c.execute("INSERT INTO notifications (tenant_id, notification_id, kind, audience, message)"
                                      " VALUES (%s, gen_random_uuid(), 'autonomy_downgrade', 'admin', %s)",
                                      (tid, f"Autonomy stepped down to level {t['autonomy_level'] - 1}: measured precision "
                                            f"{g['precision_autonomous']} fell below the target."))
                _maybe_learn(app, settings, tid)
            except Exception:  # noqa: BLE001
                log.exception("background sweep failed for %s", tid)
        time.sleep(0)
