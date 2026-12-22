"""Rule generation service: onboarding (a full starting rule set) and continuous learning
(rule diffs from analyst feedback, member confirmations and chargebacks).

    feature frame (offline Parquet + real-time vectors) + labels known so far
        │  time split: train | holdout
        ▼
    TrustGuard Rule Intelligence (in-house, default):
        tuned LightGBM teacher ─► decision-path extraction ─► beam refinement
        ─► stability across time periods ─► rule-set selection under the alert budget
        ─► points from each rule's conservative precision        ──►  proposals in the rule DSL
    (or the baseline single-pass miner, mode "mock")
        ▼
    analysis report stored with the run (aggregates only, PII-checked)
        ▼
    compile + lint (reject unsafe / unknown / contradictory / duplicate)
        ▼
    backtest on the holdout window: rule metrics + rule-set before/after
        ▼
    rule_proposals (pending)  ──►  analyst approval queue          nothing is live yet
"""
from __future__ import annotations

import logging
import threading
import uuid
from datetime import timedelta
from typing import Any

import numpy as np
import json

from psycopg.types.json import Jsonb

from services.audit.log import AuditEvent, PostgresAuditLog
from services.common.config import Settings
from services.common.db import Database
from services.features.offline import OfflineFeatureStore
from services.rule_engine.dsl import RuleDefinition, evaluate_vector
from services.rule_engine.linter import has_errors, lint_rule_set
from services.rule_engine.registry import RuleRegistry
from services.rule_generator.backtest import LabeledFrame, backtest_rule, backtest_rule_set, metrics_for_mask
from services.common.redaction import assert_no_pii
from services.rule_generator.generators import PROMPT_VERSION, GenerationFailed, GenerationResult, MinerGenerator
from services.rule_generator.rule_intelligence import ENGINE_NAME, ENGINE_VERSION, RuleIntelligence, analysis_report
from services.rule_generator.miner import Atom, atom_signature, mine_rules
from services.rule_generator.profile import (
    anomaly_summary,
    build_profile,
    candidate_summaries,
    load_feature_frame,
    load_label_history,
    mineable_features,
    shap_importance,
    split_train_holdout,
)

log = logging.getLogger("trustguard.rule_generator")
ACTOR = "service:rule_generator"


class RuleGenerationService:
    def __init__(self, db: Database, settings: Settings, offline: OfflineFeatureStore | None = None):
        self.db, self.settings = db, settings
        self.offline = offline or OfflineFeatureStore(settings.offline_store_path)
        self.registry = RuleRegistry(db)
        self._locks: dict[str, threading.Lock] = {}

    # ------------------------------------------------------------------ public
    def onboard(self, tenant_id: str, trigger: str = "onboarding") -> dict[str, Any]:
        return self._run(tenant_id, "onboarding", trigger)

    def update(self, tenant_id: str, trigger: str) -> dict[str, Any]:
        return self._run(tenant_id, "update", trigger)

    def generator_mode(self) -> str:
        mode = self.settings.rule_generator_mode
        if mode not in ("inhouse", "mock"):
            raise ValueError(f"unknown rule generator mode {mode!r} (inhouse, mock)")
        return mode

    def model_label(self, mode: str | None = None) -> str:
        return (f"{ENGINE_NAME} {ENGINE_VERSION}" if (mode or self.generator_mode()) == "inhouse"
                else "trustguard-baseline-miner")

    # ------------------------------------------------------------------ core
    def _run(self, tenant_id: str, kind: str, trigger: str) -> dict[str, Any]:
        lock = self._locks.setdefault(tenant_id, threading.Lock())
        if not lock.acquire(blocking=False):
            return {"status": "skipped", "reason": "a rule generation run is already in progress"}
        try:
            return self._run_locked(tenant_id, kind, trigger)
        finally:
            lock.release()

    def _run_locked(self, tenant_id: str, kind: str, trigger: str) -> dict[str, Any]:
        mode = self.generator_mode()
        run_id = str(uuid.uuid4())
        with self.db.tenant_tx(tenant_id) as conn:
            conn.execute(
                "INSERT INTO generation_runs (tenant_id, run_id, kind, trigger, generator, model, prompt_version, status)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,'running')",
                (tenant_id, run_id, kind, trigger, mode, self.model_label(mode), PROMPT_VERSION))
            tenant = conn.execute("SELECT * FROM tenants WHERE tenant_id = %s", (tenant_id,)).fetchone()
            st = conn.execute("SELECT settings FROM tenant_settings WHERE tenant_id = %s", (tenant_id,)).fetchone()
            live = self.registry._live_rows(conn, tenant_id)
            rejected = conn.execute(
                "SELECT rule_id, kind, definition, review_reason FROM rule_proposals "
                "WHERE tenant_id = %s AND status = 'rejected' ORDER BY reviewed_at DESC LIMIT 30", (tenant_id,)).fetchall()
        settings = (st["settings"] if st else {}) or {}
        budget = float(settings.get("max_alerts_per_day", 40))
        try:
            frame = load_feature_frame(self.db, self.offline, tenant_id)
            labels = load_label_history(self.db, tenant_id)
            train, holdout = split_train_holdout(frame, labels)
            if train.n_fraud < 5:
                raise RuntimeError(f"only {train.n_fraud} confirmed fraud cases in the training window; "
                                   "load more history with labels before generating rules")
            shap = shap_importance(train)
            anomalies = anomaly_summary(train)
            features = mineable_features(shap)
            live_defs = [r["definition"] for r in live]
            uncovered = None
            if kind == "update" and live_defs:
                caught = np.zeros(len(train), dtype=bool)
                for d in live_defs:
                    caught |= evaluate_vector(d["conditions"], train.frame)
                uncovered = ~caught
            exclude = {atom_signature(r["definition"]["conditions"]) for r in rejected if r["definition"]}
            mined: list = []
            candidates: list[dict[str, Any]] = []
            if mode == "mock":
                mined, candidates = candidate_summaries(train, holdout, features, budget / 3, exclude)
            if mode == "mock" and uncovered is not None:
                mined = mine_rules(train, features, max_rules=6, max_alerts_per_day=budget / 4,
                                   exclude_fingerprints=exclude, initial_remaining=uncovered)
            institution = {
                "type": "credit union" if "cu" in tenant["slug"] or "fcu" in tenant["slug"] else "community bank",
                "plan_tier": tenant["plan_tier"], "autonomy_level": tenant["autonomy_level"],
                "monthly_transactions_estimate": int(len(frame) / max(1.0, (train.days + holdout.days) / 30)),
            }
            risk = {"max_alerts_per_day": budget, "target_precision": settings.get("target_precision", 0.3),
                    "analyst_team_size": settings.get("analyst_team_size", 2)}
            feedback = [{"rule_logic": r["definition"]["conditions"] if r["definition"] else None,
                         "kind": r["kind"], "analyst_reason": r["review_reason"]} for r in rejected]
            profile = build_profile(train, holdout, institution=institution, risk_appetite=risk, shap=shap,
                                    candidates=candidates, anomalies=anomalies, rejected_feedback=feedback)
            payload: dict[str, Any] = {"data_profile": profile}
            extra: list[dict[str, Any]] = []
            if kind == "update":
                payload["current_rules"] = [{"rule_id": r["rule_id"], "version": r["version"], "status": r["status"],
                                             "rule": {k: v for k, v in r["definition"].items() if k != "rationale"},
                                             "holdout": metrics_for_mask(
                                                 evaluate_vector(r["definition"]["conditions"], holdout.frame), holdout)}
                                            for r in live]
                payload["feedback_since_last_update"] = self._feedback_clusters(tenant_id)
                extra = self._mock_diffs(live, train, holdout) if mode == "mock" else []

            task = ("Propose a complete starting rule set for this institution." if kind == "onboarding" else
                    "Review the live rules against recent feedback and propose only the changes that are warranted.")
            if mode == "inhouse":
                result = self._generate_inhouse(kind, task, train, profile, live, uncovered, exclude, budget,
                                                float(settings.get("target_precision", 0.3)))
            else:
                result = MinerGenerator().generate_from_mined(task, payload, mined, extra)
            inserted = self._store(tenant_id, run_id, result, live, holdout, train, kind, budget)
            with self.db.tenant_tx(tenant_id) as conn:
                conn.execute(
                    "UPDATE generation_runs SET status='succeeded', prompt=%s, response=%s, input_tokens=%s,"
                    " output_tokens=%s, cost_usd=%s, attempts=%s, summary=%s, finished_at=now()"
                    " WHERE tenant_id=%s AND run_id=%s",
                    (result.prompt, result.response, result.input_tokens, result.output_tokens, result.cost_usd,
                     result.attempts, Jsonb({"summary": result.summary, **inserted,
                                             "training_window": train.window, "holdout_window": holdout.window}),
                     tenant_id, run_id))
                PostgresAuditLog.append(conn, tenant_id, AuditEvent(
                    actor=ACTOR, action=f"rules.generated.{kind}", entity_type="generation_run", entity_id=run_id,
                    payload={"generator": result.generator, "model": result.model, "trigger": trigger,
                             "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
                             "cost_usd": result.cost_usd, "attempts": result.attempts, **inserted}))
            return {"status": "succeeded", "run_id": run_id, "generator": result.generator, **inserted,
                    "summary": result.summary}
        except Exception as exc:  # noqa: BLE001
            log.exception("rule generation failed tenant=%s", tenant_id)
            res = exc.result if isinstance(exc, GenerationFailed) else None
            with self.db.tenant_tx(tenant_id) as conn:
                conn.execute(
                    "UPDATE generation_runs SET status='failed', error=%s, prompt=%s, response=%s, input_tokens=%s,"
                    " output_tokens=%s, cost_usd=%s, attempts=%s, finished_at=now() WHERE tenant_id=%s AND run_id=%s",
                    (str(exc)[:2000], res.prompt if res else None, res.response if res else None,
                     res.input_tokens if res else 0, res.output_tokens if res else 0, res.cost_usd if res else 0,
                     res.attempts if res else 0, tenant_id, run_id))
            return {"status": "failed", "run_id": run_id, "error": str(exc)}

    def _generate_inhouse(self, kind: str, task: str, train: LabeledFrame, profile: dict[str, Any],
                          live: list[dict[str, Any]], uncovered: np.ndarray | None, exclude: set[str],
                          budget: float, target_precision: float) -> GenerationResult:
        engine = RuleIntelligence(target_precision=target_precision)
        proposals: list[dict[str, Any]] = []
        if kind == "update":
            proposals += engine.review_live(live, train)
            # New rules only for fraud the live rules miss, inside a quarter of the alert budget.
            proposals += engine.discover(train, budget / 4, uncovered=uncovered, exclude=exclude, max_rules=6)
        else:
            proposals += engine.discover(train, budget, exclude=exclude)
        report = analysis_report({"task": task, **engine.stats}, profile)
        assert_no_pii(report)
        n_new = sum(1 for p in proposals if p["action"] == "new")
        n_mod = sum(1 for p in proposals if p["action"] == "modify")
        n_ret = sum(1 for p in proposals if p["action"] == "retire")
        st = engine.stats
        summary = (f"Rule Intelligence proposed {n_new} new rule(s)"
                   + (f", {n_mod} change(s) and {n_ret} retirement(s)" if kind == "update" else "")
                   + (f". {st.get('decision_paths_extracted', 0):,} decision paths from the teacher model and "
                      f"{st.get('candidate_rules_evaluated', 0):,} candidate rules evaluated; "
                      f"{st.get('dropped_as_unstable', 0):,} dropped as unstable over time; the selected rules cover "
                      f"{st.get('fraud_covered_in_training', 0) * 100:.0f}% of training-window fraud."
                      if st else "."))
        return GenerationResult(proposals, summary, "inhouse", self.model_label("inhouse"), report,
                                json.dumps({"proposals": proposals}, default=str), stats=st)

    # ------------------------------------------------------------------ storing proposals
    def _store(self, tenant_id: str, run_id: str, result: GenerationResult, live: list[dict[str, Any]],
               holdout: LabeledFrame, train: LabeledFrame, kind: str, budget: float) -> dict[str, Any]:
        live_by_id = {r["rule_id"]: r for r in live}
        live_defs = [r["definition"] for r in live if r["status"] == "active"]
        before_set = backtest_rule_set(live_defs, holdout)
        counts = {"proposed": 0, "rejected_by_linter": 0, "lint_errors": []}
        with self.db.tenant_tx(tenant_id) as conn:
            new_ids = iter(self.registry.allocate_rule_ids(
                conn, tenant_id, sum(1 for p in result.proposals if p.get("action") == "new")))
            accepted_defs: list[dict[str, Any]] = []
            for p in result.proposals:
                act = p.get("action")
                rid = next(new_ids) if act == "new" else p.get("rule_id")
                if act == "retire":
                    cur = live_by_id.get(rid)
                    if cur is None:
                        continue
                    remaining = [d for d in live_defs if d["id"] != rid]
                    bt = {"window": holdout.window,
                          "before": backtest_rule(cur["definition"], holdout)[0], "after": None,
                          "rule_set_before": before_set, "rule_set_after": backtest_rule_set(remaining, holdout)}
                    self.registry.insert_proposal(conn, tenant_id, kind="retire", rule_id=rid, definition=None,
                                                  base_version=cur["version"], rationale=p.get("rationale", ""),
                                                  expected={}, backtest=bt, created_by=f"ai:{result.generator}",
                                                  run_id=run_id)
                    counts["proposed"] += 1
                    continue
                definition = {**(p.get("rule") or {}), "id": rid}
                definition.setdefault("typology", "general")
                definition["rationale"] = p.get("rationale", "")
                others = [d for d in live_defs if d["id"] != rid] + accepted_defs
                issues = lint_rule_set([definition], frame=holdout.frame, days_in_frame=holdout.days,
                                       max_alerts_per_day=budget, existing=others)
                if has_errors(issues):
                    counts["rejected_by_linter"] += 1
                    counts["lint_errors"] += [i.message for i in issues if i.level == "error"][:3]
                    continue
                rm, samples = backtest_rule(definition, holdout)
                trm, _ = backtest_rule(definition, train)
                after_defs = [d for d in live_defs if d["id"] != rid] + [definition]
                cur = live_by_id.get(rid)
                bt = {"window": holdout.window, "training": trm, "after": rm,
                      "before": backtest_rule(cur["definition"], holdout)[0] if cur else None,
                      "rule_set_before": before_set, "rule_set_after": backtest_rule_set(after_defs, holdout)}
                expected = {k: p.get(k) for k in ("expected_precision", "expected_alerts_per_day") if p.get(k) is not None}
                if p.get("addresses_rejection"):
                    expected["addresses_rejection"] = p["addresses_rejection"]
                self.registry.insert_proposal(
                    conn, tenant_id, kind="modify" if act == "modify" and cur else "new", rule_id=rid,
                    definition=RuleDefinition.parse(definition).to_dict(), base_version=cur["version"] if cur else None,
                    rationale=definition["rationale"] or "No rationale supplied.", expected=expected, backtest=bt,
                    samples=samples, lint=[i.as_dict() for i in issues], created_by=f"ai:{result.generator}",
                    run_id=run_id)
                accepted_defs.append(definition)
                counts["proposed"] += 1
        return counts

    # ------------------------------------------------------------------ learning inputs
    def _feedback_clusters(self, tenant_id: str, days: int = 30) -> dict[str, Any]:
        with self.db.tenant_tx(tenant_id) as conn:
            fp = conn.execute(
                "SELECT t.transaction_type, t.channel, count(*) AS n, round(sum(t.amount)::numeric, 2) AS dollars "
                "FROM decisions d JOIN transactions t USING (tenant_id, transaction_id) "
                "WHERE d.tenant_id = %s AND d.action IN ('flag','flag_urgent','hold') AND t.label = 'legit' "
                "AND d.txn_ts > now() - make_interval(days => %s) GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 10",
                (tenant_id, days)).fetchall()
            fn = conn.execute(
                "SELECT t.transaction_type, t.channel, count(*) AS n, round(sum(t.amount)::numeric, 2) AS dollars "
                "FROM decisions d JOIN transactions t USING (tenant_id, transaction_id) "
                "WHERE d.tenant_id = %s AND d.action IN ('approve','approve_logged') AND t.label = 'fraud' "
                "AND d.txn_ts > now() - make_interval(days => %s) GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 10",
                (tenant_id, days)).fetchall()
            rules_fp = conn.execute(
                "SELECT r->>'rule_id' AS rule_id, count(*) FILTER (WHERE t.label = 'legit') AS cleared, "
                "count(*) FILTER (WHERE t.label = 'fraud') AS confirmed FROM decisions d "
                "JOIN transactions t USING (tenant_id, transaction_id), jsonb_array_elements(d.fired) r "
                "WHERE d.tenant_id = %s GROUP BY 1 ORDER BY 2 DESC LIMIT 20", (tenant_id,)).fetchall()
        return {"false_positive_clusters": [dict(r, dollars=float(r["dollars"])) for r in fp],
                "false_negative_clusters": [dict(r, dollars=float(r["dollars"])) for r in fn],
                "per_rule_outcomes": rules_fp}

    def _mock_diffs(self, live: list[dict[str, Any]], train: LabeledFrame, holdout: LabeledFrame) -> list[dict]:
        """Offline-mode threshold changes and retirements, decided by measurement."""
        out: list[dict[str, Any]] = []
        base_rate = train.n_fraud / max(1, len(train))
        for r in live:
            if r["status"] != "active":
                continue
            d = r["definition"]
            m_train = metrics_for_mask(evaluate_vector(d["conditions"], train.frame), train)
            # No better than picking transactions at random: the rule adds analyst work, not detection.
            if m_train["alerts"] >= 15 and (m_train["precision"] or 0) <= base_rate * 1.5:
                out.append({"action": "retire", "rule_id": r["rule_id"],
                            "rationale": (f"In the training window this rule raised {m_train['alerts']} alerts, of which "
                                          f"{m_train['true_positives']} were confirmed fraud ({(m_train['precision'] or 0) * 100:.1f}%). "
                                          f"That is no better than the overall fraud rate ({base_rate * 100:.2f}%), so it adds "
                                          "analyst work without improving detection.")})
                continue
            if (m_train["precision"] or 0) >= 0.15 or m_train["alerts"] < 10:
                continue
            leaves = d["conditions"].get("all", [])
            for i, leaf in enumerate(leaves):
                if not isinstance(leaf, dict) or leaf.get("op") not in ("gte", "gt"):
                    continue
                new_v = round(float(leaf["value"]) * 1.5, 2)
                cand = [dict(x) for x in leaves]
                cand[i] = {**leaf, "value": int(new_v) if isinstance(leaf["value"], int) else new_v}
                mask = np.ones(len(train), dtype=bool)
                for x in cand:
                    if isinstance(x, dict) and "feature" in x:
                        mask &= Atom(x["feature"], x["op"] if x["op"] in ("gte", "lte", "eq") else "gte",
                                     x["value"]).mask(train.frame)
                m_new = metrics_for_mask(mask, train)
                if (m_new["precision"] or 0) > (m_train["precision"] or 0) * 1.3 and m_new["true_positives"] >= 3:
                    rule = {k: v for k, v in d.items() if k not in ("id", "rationale")}
                    rule["conditions"] = {"all": cand}
                    out.append({"action": "modify", "rule_id": r["rule_id"], "rule": rule,
                                "rationale": (f"Raising the {leaf['feature']} threshold from {leaf['value']} to "
                                              f"{cand[i]['value']} lifts training precision from "
                                              f"{(m_train['precision'] or 0) * 100:.0f}% to {(m_new['precision'] or 0) * 100:.0f}% "
                                              f"while keeping {m_new['true_positives']} of {m_train['true_positives']} "
                                              "confirmed fraud cases."),
                                "expected_precision": m_new["precision"]})
                    break
        return out


def labels_since_last_update(db: Database, tenant_id: str) -> int:
    with db.tenant_tx(tenant_id) as conn:
        last = conn.execute("SELECT max(created_at) AS t FROM generation_runs WHERE tenant_id = %s",
                            (tenant_id,)).fetchone()["t"]
        row = conn.execute(
            "SELECT count(*) AS n FROM transactions WHERE tenant_id = %s AND label <> 'unknown' "
            "AND label_source IN ('analyst', 'member_confirmation', 'chargeback') AND label_ts > coalesce(%s, 'epoch')",
            (tenant_id, last)).fetchone()
    return int(row["n"])


