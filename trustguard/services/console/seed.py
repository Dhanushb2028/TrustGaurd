"""Demo setup for the analyst console (fictional demo institutions only).

    python -m services.console.seed demo            # everything below, for both demo tenants
    python -m services.console.seed users           # console users for each role
    python -m services.console.seed onboard --tenant first-state-ccu
    python -m services.console.seed trial --tenant brandywine-valley-fcu --days 60
    python -m services.console.seed replay --tenant brandywine-valley-fcu
    python -m services.console.seed feedback --tenant brandywine-valley-fcu

What `demo` leaves behind:
  * First State CCU (Starter, Level 1): a starting rule set proposed by TrustGuard Rule
    Intelligence and a first Sentinel model, all PENDING approval. Nothing is live until
    someone approves it in the console. This is the onboarding moment of the demo.
  * Brandywine Valley FCU (Growth, Level 2): the proposed rules and its own trained
    Sentinel model approved by the demo senior analyst account, so the approval records
    name a real (demo) person, then
      - a 60-day observe-mode trial over the end of its history (decisions only, no
        cases), which feeds the trial ROI report, and
      - the live week replayed through the real scoring path, which creates alerts,
        holds and "Was this you?" messages;
      - a simulated chargeback feed and simulated member replies for older holds,
        clearly labeled as simulations in the audit log.

None of this runs for a non-demo tenant: every command refuses one.
"""
from __future__ import annotations

import argparse
import heapq
import json
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import orjson
import pandas as pd
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from services.audit.log import AuditEvent, PostgresAuditLog
from services.common.config import get_settings
from services.common.db import Database
from services.common.kms import LocalKms
from services.console.users import create_user
from services.features.backends import RedisBackend, make_redis
from services.features.offline import OfflineFeatureStore
from services.ingestion.adapters import ADAPTERS, SimulatedCoreBankingAdapter
from services.ingestion.bulk import iter_parquet, member_events_from_dataset
from services.ingestion.pipeline import IngestionPipeline
from services.orchestrator.actions import ActionService
from services.orchestrator.service import DecisionService
from services.rule_engine.registry import ConsoleUser, RuleRegistry, RuleSetCache
from services.rule_generator.service import RuleGenerationService
from services.models.registry import make_router
from services.tenants.directory import load_runtime
from services.tenants.settings import DEFAULTS

DEMO_PASSWORD = "1234"
DEMO_USERS = [
    ("analyst", "Avery Analyst", "analyst"),
    ("senior", "Sam Senior", "senior_analyst"),
    ("admin", "Ada Admin", "admin"),
    ("auditor", "Ari Auditor", "auditor"),
]
DEMO_TENANTS = {"first-state-ccu": {"level": 1}, "brandywine-valley-fcu": {"level": 2}}


class Ctx:
    def __init__(self) -> None:
        self.s = get_settings()
        self.db = Database(self.s.database_url, 1, 8)
        self.db.open()
        self.kms = LocalKms.from_b64(self.s.kms_master_key_b64)
        from services.tenants.admin import TenantAdmin
        self.admin = TenantAdmin(self.s.database_admin_url, self.kms)

    def tenant(self, slug: str) -> Any:
        t = self.admin.get_tenant_by_slug(slug)
        if t is None:
            raise SystemExit(f"unknown tenant {slug}; run make demo first")
        if not t.is_demo:
            raise SystemExit(f"{slug} is not a demo tenant; demo seeding refuses to touch it")
        return t

    def user(self, tid: str, role: str) -> ConsoleUser:
        with self.db.tenant_tx(tid) as conn:
            u = conn.execute("SELECT * FROM users WHERE tenant_id = %s AND role = %s AND active ORDER BY created_at LIMIT 1",
                             (tid, role)).fetchone()
        if u is None:
            raise SystemExit("run `seed users` first")
        return ConsoleUser(tid, str(u["user_id"]), u["email"], u["display_name"], u["role"])


def users(ctx: Ctx, slug: str) -> None:
    t = ctx.tenant(slug)
    tid = str(t.tenant_id)
    domain = slug.replace("-", "") + ".demo"
    with ctx.db.tenant_tx(tid) as conn:
        have = {r["email"] for r in conn.execute("SELECT email FROM users WHERE tenant_id = %s", (tid,))}
        conn.execute("INSERT INTO tenant_settings (tenant_id, settings, updated_by) VALUES (%s, %s, 'admin:demo-setup')"
                     " ON CONFLICT (tenant_id) DO NOTHING", (tid, Jsonb({"learning": DEFAULTS["learning"]})))
    for local, name, role in DEMO_USERS:
        email = f"{local}@{domain}"
        if email not in have:
            create_user(ctx.db, tid, email, name, role, DEMO_PASSWORD)
    print(f"{slug}: users {', '.join(f'{u}@{domain}' for u, _, _ in DEMO_USERS)} (password {DEMO_PASSWORD})")


def onboard(ctx: Ctx, slug: str) -> dict[str, Any]:
    t = ctx.tenant(slug)
    r = RuleGenerationService(ctx.db, ctx.s).onboard(str(t.tenant_id), "demo-onboarding")
    print(f"{slug}: onboarding {r['status']}: {r.get('proposed', 0)} proposals ({r.get('generator')}), "
          f"{r.get('rejected_by_linter', 0)} refused by the linter")
    return r


def approve_as_demo_senior(ctx: Ctx, slug: str) -> int:
    """Demo only: approve pending proposals with the demo senior analyst's account.
    The approval records name that account and carry a note saying a setup script did it."""
    t = ctx.tenant(slug)
    tid = str(t.tenant_id)
    reg = RuleRegistry(ctx.db)
    senior = ctx.user(tid, "senior_analyst")
    n = 0
    for p in reg.list_proposals(tid, "pending"):
        after = (p["backtest"] or {}).get("after") or {}
        mode = "activate" if (after.get("precision") or 0) >= 0.1 else "shadow"
        reg.approve(senior, str(p["proposal_id"]), mode=mode,
                    note="Demo setup script, using the demo senior analyst account. "
                         + ("Activated." if mode == "activate" else "Low measured precision: shadow mode first."))
        n += 1
    print(f"{slug}: {n} proposals approved by {senior.email} (demo setup)")
    return n


def train_model(ctx: Ctx, slug: str, approve: bool) -> dict[str, Any]:
    """Train the institution's own Sentinel model. Demo only: optionally approve it with
    the demo senior analyst's account (the approval record says a setup script did it)."""
    from services.features.offline import OfflineFeatureStore
    from services.models.registry import ModelRegistry
    tid = str(ctx.tenant(slug).tenant_id)
    reg = ModelRegistry(ctx.db, OfflineFeatureStore(ctx.s.offline_store_path))
    r = reg.train_candidate(tid, trigger="demo-onboarding", created_by="service:model_trainer")
    h = (r["metrics"].get("holdout") or {})
    print(f"{slug}: Sentinel v{r['version']} trained in {r['metrics']['seconds_to_train']}s, "
          f"held-out average precision {h.get('average_precision')}, ROC AUC {h.get('roc_auc')}")
    if approve:
        reg.approve(ctx.user(tid, "senior_analyst"), r["model_id"],
                    "Demo setup script, using the demo senior analyst account.")
        print(f"{slug}: Sentinel v{r['version']} approved (demo setup)")
    return r


def trial(ctx: Ctx, slug: str, days: int | None = None) -> int:
    """Observe-mode trial over the end of history: what TrustGuard would have decided.

    By default the window is the rule generator's held-out window, so the trial never
    scores transactions the rules were mined from (an out-of-sample trial)."""
    t = ctx.tenant(slug)
    tid = str(t.tenant_id)
    offline = OfflineFeatureStore(ctx.s.offline_store_path)
    frame = offline.read(tid)
    if not len(frame):
        raise SystemExit("no offline features; run make demo first")
    end = frame["event_ts"].max()
    if days is None:
        with ctx.db.tenant_tx(tid) as conn:
            run = conn.execute("SELECT summary FROM generation_runs WHERE tenant_id = %s AND status = 'succeeded'"
                               " ORDER BY created_at LIMIT 1", (tid,)).fetchone()
        start = pd.Timestamp((run["summary"].get("holdout_window") or {}).get("start")) if run else end - pd.Timedelta(days=60)
        days = int((end - start).total_seconds() // 86400) + 1
    else:
        start = end - pd.Timedelta(days=days)
    frame = frame[frame["event_ts"] >= start].reset_index(drop=True)
    ids = frame["transaction_id"].tolist()
    with ctx.db.tenant_tx(tid) as conn:
        done = {r["transaction_id"] for r in conn.execute(
            "SELECT transaction_id FROM decisions WHERE tenant_id = %s AND transaction_id = ANY(%s)", (tid, ids))}
        info = {r["transaction_id"]: r for r in conn.execute(
            "SELECT transaction_id, member_id, ts, amount, transaction_type, channel, merchant_name, merchant_city"
            " FROM transactions WHERE tenant_id = %s AND transaction_id = ANY(%s)", (tid, ids))}
    svc = DecisionService(RuleSetCache(RuleRegistry(ctx.db)),
                          make_router(ctx.s, ctx.db))
    settings = svc.tenant_settings(ctx.db, tid)
    cols = [c for c in frame.columns if c not in ("transaction_id", "member_id", "event_ts")]
    rows_d, rows_f = [], []
    recs = frame[cols].astype(object).where(frame[cols].notna(), None).to_dict("records")
    for txn_id, feats in zip(ids, recs):
        if txn_id in done or txn_id not in info:
            continue
        feats = {k: (v.item() if isinstance(v, np.generic) else v) for k, v in feats.items()}
        tv = dict(info[txn_id])
        s = svc.score(tid, 0, tv, feats, settings)  # Level 0: observe only, exactly as in a real trial
        rows_d.append((tid, txn_id, tv["ts"], tv["member_id"], tv["amount"], s.score, s.band, s.action, s.policy_row,
                       Jsonb(s.fired), Jsonb(s.shadow_fired), Jsonb(s.lm) if s.lm else None, Jsonb(s.explanation),
                       0, s.rule_set_version, s.lm["model"] if s.lm else None, Jsonb({**s.latency_ms, "trial_backfill": True})))
        rows_f.append((tid, txn_id, "1.0.0", Jsonb(feats, dumps=lambda o: orjson.dumps(o, default=str).decode())))
    with ctx.db.tenant_tx(tid) as conn:
        cur = conn.cursor()
        cur.executemany("INSERT INTO transaction_features (tenant_id, transaction_id, feature_version, features)"
                        " VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING", rows_f)
        cur.executemany(
            "INSERT INTO decisions (tenant_id, transaction_id, txn_ts, member_id, amount, score, band, action, policy_row,"
            " fired, shadow_fired, lm, explanation, autonomy_level, rule_set_version, lm_model, latency_ms)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING", rows_d)
        PostgresAuditLog.append(conn, tid, AuditEvent(
            actor="service:demo-setup", action="trial.observe_backfill", entity_type="tenant", entity_id=tid,
            payload={"days": days, "decisions": len(rows_d), "autonomy_level": 0,
                     "note": "Observe-mode trial over historical transactions using point-in-time features."}))
    print(f"{slug}: observe-mode trial recorded {len(rows_d)} decisions over {days} days")
    return len(rows_d)


def replay(ctx: Ctx, slug: str, limit: int = 0) -> dict[str, Any]:
    t = ctx.tenant(slug)
    rt = load_runtime(ctx.s.database_admin_url, ctx.kms, slug)
    backend = RedisBackend(make_redis(ctx.s.redis_url))
    svc = DecisionService(RuleSetCache(RuleRegistry(ctx.db)),
                          make_router(ctx.s, ctx.db))
    pipe = IngestionPipeline(ctx.db, backend, svc)
    dataset = Path("var/synth") / slug
    adapter = ADAPTERS["simcore"]
    txns = ((row["timestamp"], 1, row) for row in iter_parquet(dataset / "live" / "transactions.parquet"))
    events = ((e.timestamp, 0, e) for e in member_events_from_dataset(dataset, part="live"))
    out: dict[str, int] = {}
    lat: list[float] = []
    n = 0
    t0 = time.time()
    for _, kind, item in heapq.merge(txns, events, key=lambda x: (x[0], x[1])):
        if kind == 0:
            pipe.process_member_event(rt, item, "replay:simcore")
            continue
        r = pipe.process(rt, adapter.to_canonical(SimulatedCoreBankingAdapter.encode(item)), "replay:simcore")
        out[r["decision"]["action"]] = out.get(r["decision"]["action"], 0) + 1
        if r.get("latency_ms"):
            lat.append(r["latency_ms"]["total"])
        n += 1
        if limit and n >= limit:
            break
    res = {"transactions": n, "actions": out, "seconds": round(time.time() - t0, 1),
           "p50_ms": round(float(np.percentile(lat, 50)), 2) if lat else None,
           "p99_ms": round(float(np.percentile(lat, 99)), 2) if lat else None}
    print(f"{slug}: replayed live slice {json.dumps(res)}")
    _ = t
    return res


def feedback(ctx: Ctx, slug: str) -> dict[str, int]:
    """Simulated outcomes that a real institution receives over time: chargebacks and fraud
    reports (from the synthetic ground truth, only once their report date has passed) and
    member replies to holds older than a day (answering truthfully). Recent holds are left
    waiting so the demo can answer them live."""
    t = ctx.tenant(slug)
    tid = str(t.tenant_id)
    truth = pd.read_parquet(Path("var/synth") / slug / "truth" / "ground_truth.parquet")
    with ctx.db.tenant_tx(tid) as conn:
        last = conn.execute("SELECT max(ts) AS m FROM transactions WHERE tenant_id = %s", (tid,)).fetchone()["m"]
        decided = {r["transaction_id"]: r for r in conn.execute(
            "SELECT d.transaction_id, d.txn_ts, t.label FROM decisions d JOIN transactions t USING (tenant_id, transaction_id)"
            " WHERE d.tenant_id = %s", (tid,))}
    fraud = truth[truth["is_fraud"] & truth["transaction_id"].isin(list(decided))]
    reported = fraud[pd.to_datetime(fraud["reported_at"], utc=True) <= pd.Timestamp(last)]
    n_cb = 0
    with ctx.db.tenant_tx(tid) as conn:
        for r in reported.itertuples():
            if decided[r.transaction_id]["label"] == "unknown":
                conn.execute("UPDATE transactions SET label = 'fraud', label_source = 'chargeback', label_ts = %s"
                             " WHERE tenant_id = %s AND transaction_id = %s",
                             (pd.Timestamp(r.reported_at).to_pydatetime(), tid, r.transaction_id))
                conn.execute("UPDATE cases SET status = 'closed', resolution = 'fraud', closed_at = now()"
                             " WHERE tenant_id = %s AND transaction_id = %s AND status <> 'closed'", (tid, r.transaction_id))
                n_cb += 1
        PostgresAuditLog.append(conn, tid, AuditEvent(
            actor="service:demo-simulated-chargeback-feed", action="labels.ingested", entity_type="tenant", entity_id=tid,
            payload={"applied": n_cb, "simulated": True}))
        pending = conn.execute(
            "SELECT o.outreach_id, o.transaction_id, t.ts FROM member_outreach o JOIN transactions t USING (tenant_id, transaction_id)"
            " WHERE o.tenant_id = %s AND o.status = 'sent'", (tid,)).fetchall()
    is_fraud = set(truth.loc[truth["is_fraud"], "transaction_id"])
    actions = ActionService(ctx.db)
    n_reply = 0
    for p in pending:
        if p["ts"] < last - timedelta(days=1):
            actions.member_reply(tid, str(p["outreach_id"]), "NO" if p["transaction_id"] in is_fraud else "YES",
                                 via="demo-simulated-member")
            n_reply += 1
    print(f"{slug}: simulated chargebacks applied {n_cb}, simulated member replies {n_reply}, "
          f"{len(pending) - n_reply} holds left waiting for a reply")
    return {"chargebacks": n_cb, "replies": n_reply}


def set_level(ctx: Ctx, slug: str, level: int) -> None:
    t = ctx.tenant(slug)
    if t.autonomy_level != level:
        ctx.admin.set_autonomy_level(t.tenant_id, level, actor="admin:demo-setup", reason="demo configuration")
    print(f"{slug}: autonomy level {level}")


def demo(ctx: Ctx) -> None:
    for slug in DEMO_TENANTS:
        users(ctx, slug)
    # First State: onboarding proposals left pending for the live approval demo.
    with ctx.db.tenant_tx(str(ctx.tenant("first-state-ccu").tenant_id)) as conn:
        has = conn.execute("SELECT count(*) AS n FROM rule_proposals").fetchone()["n"]
        models = conn.execute("SELECT count(*) AS n FROM model_versions").fetchone()["n"]
    if not has:
        onboard(ctx, "first-state-ccu")
    if not models:
        train_model(ctx, "first-state-ccu", approve=False)
    set_level(ctx, "first-state-ccu", 1)
    # Brandywine: a running institution.
    bv = str(ctx.tenant("brandywine-valley-fcu").tenant_id)
    with ctx.db.tenant_tx(bv) as conn:
        live = conn.execute("SELECT count(*) AS n FROM rule_versions WHERE status IN ('active','shadow')").fetchone()["n"]
        decided = conn.execute("SELECT count(*) AS n FROM decisions").fetchone()["n"]
        models = conn.execute("SELECT count(*) AS n FROM model_versions WHERE status = 'active'").fetchone()["n"]
    if not live:
        onboard(ctx, "brandywine-valley-fcu")
        approve_as_demo_senior(ctx, "brandywine-valley-fcu")
    if not models:
        train_model(ctx, "brandywine-valley-fcu", approve=True)
    if not decided:
        set_level(ctx, "brandywine-valley-fcu", 0)
        trial(ctx, "brandywine-valley-fcu")
        set_level(ctx, "brandywine-valley-fcu", 2)
        replay(ctx, "brandywine-valley-fcu")
        feedback(ctx, "brandywine-valley-fcu")
    print("Console demo ready. Sign in at the console with the users above.")


def main() -> None:
    ap = argparse.ArgumentParser(prog="services.console.seed")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo")
    p = sub.add_parser("users")
    p.add_argument("--tenant")
    for name in ("onboard", "approve", "train-model", "trial", "replay", "feedback"):
        p = sub.add_parser(name)
        p.add_argument("--tenant", required=True)
        if name == "trial":
            p.add_argument("--days", type=int, default=None, help="default: the rule generator's held-out window")
        if name == "train-model":
            p.add_argument("--approve", action="store_true", help="approve as the demo senior analyst")
        if name == "replay":
            p.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    ctx = Ctx()
    try:
        if a.cmd == "demo":
            demo(ctx)
        elif a.cmd == "users":
            for slug in ([a.tenant] if a.tenant else DEMO_TENANTS):
                users(ctx, slug)
        elif a.cmd == "onboard":
            onboard(ctx, a.tenant)
        elif a.cmd == "approve":
            approve_as_demo_senior(ctx, a.tenant)
        elif a.cmd == "train-model":
            train_model(ctx, a.tenant, a.approve)
        elif a.cmd == "trial":
            trial(ctx, a.tenant, a.days)
        elif a.cmd == "replay":
            replay(ctx, a.tenant, a.limit)
        elif a.cmd == "feedback":
            feedback(ctx, a.tenant)
    finally:
        ctx.db.close()


if __name__ == "__main__":
    main()

