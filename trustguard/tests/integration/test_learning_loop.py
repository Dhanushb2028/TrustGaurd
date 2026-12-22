"""Onboarding and continuous learning, with TrustGuard Rule Intelligence and the baseline miner.

The feature frame is synthetic and built here so the expected patterns are known:
  A  new device + amount far above normal          -> mostly fraud
  B  burst of small online charges (card testing)  -> mostly fraud
  C  weekend in-person purchases                   -> never fraud (a useless rule an analyst might add)
Everything else in the run is real: Postgres, the generators, LightGBM, the linter, the backtests,
the approval queue and the audit log.
"""
from __future__ import annotations

import json
import uuid

import numpy as np
import pandas as pd
import pytest

from services.console.users import create_user
from services.rule_engine.registry import ConsoleUser, RuleRegistry
from services.rule_generator import service as gen_service
from services.rule_generator.service import RuleGenerationService

pytestmark = [pytest.mark.postgres]


def _frame(n: int = 12000, seed: int = 3) -> tuple[pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    ts = pd.date_range("2026-06-01", periods=n, freq="15min", tz="UTC")
    f = pd.DataFrame({
        "transaction_id": [f"X{i:06d}" for i in range(n)], "member_id": [f"m{i % 900}" for i in range(n)], "event_ts": ts,
        "amount": rng.lognormal(3.5, 0.8, n).round(2),
        "transaction_type": rng.choice(["card_present", "card_not_present", "p2p"], n, p=[0.55, 0.35, 0.10]),
        "channel": "pos", "is_new_device": rng.random(n) < 0.05, "amount_zscore_90d": rng.normal(0, 1, n),
        "small_amount_count_1h": rng.poisson(0.2, n), "is_weekend": ts.dayofweek >= 5,
        "device_member_count": 1, "txn_count_1h": rng.poisson(0.5, n),
    })
    f.loc[f.transaction_type == "card_not_present", "channel"] = "online"
    f.loc[f.transaction_type == "p2p", "channel"] = "mobile_app"
    y = np.zeros(n, dtype=bool)
    a = rng.random(n) < 0.012
    f.loc[a, ["is_new_device", "amount_zscore_90d"]] = [True, 6.0]
    f.loc[a, "amount"] = f.loc[a, "amount"] * 12
    y |= a & (rng.random(n) < 0.8)
    b = (rng.random(n) < 0.012) & (f.transaction_type == "card_not_present").to_numpy()
    f.loc[b, "small_amount_count_1h"] = rng.integers(6, 15, b.sum())
    f.loc[b, "amount"] = rng.uniform(0.5, 4.0, b.sum()).round(2)
    y |= b & (rng.random(n) < 0.85)
    labels = pd.DataFrame({"transaction_id": f.loc[y, "transaction_id"], "label": "fraud",
                           "available_at": f.loc[y, "event_ts"] + pd.Timedelta(days=2),
                           "labeled_at": f.loc[y, "event_ts"] + pd.Timedelta(days=2)})
    return f, labels


@pytest.fixture(params=["inhouse", "mock"])
def setup(db, pg, make_tenant, monkeypatch, request):
    frame, labels = _frame()
    monkeypatch.setattr(gen_service, "load_feature_frame", lambda *a, **k: frame.copy())
    monkeypatch.setattr(gen_service, "load_label_history", lambda *a, **k: labels.copy())
    tenant, _, _ = make_tenant()
    tid = str(tenant.tenant_id)
    uid = create_user(db, tid, f"senior-{uuid.uuid4().hex[:6]}@example.org", "Senior", "senior_analyst", "correct horse battery")
    senior = ConsoleUser(tid, uid, "senior@example.org", "Senior", "senior_analyst")
    return tid, senior, RuleGenerationService(db, pg.model_copy(update={"rule_generator_mode": request.param}))


def test_onboarding_proposes_a_backtested_rule_set_and_nothing_goes_live(db, setup):
    tid, senior, svc = setup
    out = svc.onboard(tid)
    mode = svc.generator_mode()
    assert out["status"] == "succeeded" and out["generator"] == mode and out["proposed"] >= 2
    reg = RuleRegistry(db)
    assert reg.load_rule_set(tid).rules == []                         # nothing live until approved
    props = reg.list_proposals(tid)
    feats = {c["feature"] for p in props for c in p["definition"]["conditions"]["all"]}
    assert {"small_amount_count_1h"} & feats and {"is_new_device", "amount_zscore_90d", "amount"} & feats
    for p in props:
        bt = p["backtest"]
        assert {"after", "training", "rule_set_before", "rule_set_after", "window"} <= set(bt)
        assert bt["after"]["precision"] is None or 0 <= bt["after"]["precision"] <= 1
        assert p["rationale"] and p["created_by"] == f"ai:{mode}"
    with db.tenant_tx(tid) as conn:
        run = conn.execute("SELECT * FROM generation_runs WHERE tenant_id = %s", (tid,)).fetchone()
    report = json.loads(run["prompt"])
    assert run["status"] == "succeeded" and run["cost_usd"] == 0 and run["model"] == svc.model_label()
    assert "data_profile" in report and (mode == "mock" or report["engine"]["rules_selected"] >= 2)
    assert "member_id" not in run["prompt"] and "X000" not in run["prompt"]   # aggregates only


def test_feedback_produces_rule_diffs_with_before_after_metrics(db, setup):
    tid, senior, svc = setup
    svc.onboard(tid)
    reg = RuleRegistry(db)
    props = reg.list_proposals(tid)
    # Approve only the new-device rule(s); leave card testing uncovered. Add a useless weekend rule by hand.
    for p in props:
        feats = {c["feature"] for c in p["definition"]["conditions"]["all"]}
        if "small_amount_count_1h" in feats:
            reg.reject(senior, str(p["proposal_id"]), "Holding off on card testing rules until next month.")
        else:
            reg.approve(senior, str(p["proposal_id"]))
    useless = reg.propose_manual(senior, {"id": "R-0001", "name": "Weekend purchases in person", "severity": "low",
                                          "score": 10, "typology": "general",
                                          "conditions": {"all": [{"feature": "is_weekend", "op": "eq", "value": True},
                                                                 {"feature": "channel", "op": "eq", "value": "pos"}]},
                                          "explanation_template": "Weekend purchase."}, "analyst hunch")
    weekend_rule = reg.approve(senior, useless)["rule_id"]

    out = svc.update(tid, "analyst_feedback_batch")
    assert out["status"] == "succeeded"
    new = reg.list_proposals(tid, "pending")
    kinds = {p["kind"] for p in new}
    assert "retire" in kinds                                           # the useless rule is called out
    retire = next(p for p in new if p["kind"] == "retire")
    assert retire["rule_id"] == weekend_rule and retire["backtest"]["before"]["precision"] < 0.05
    bt = retire["backtest"]
    assert bt["rule_set_before"]["alerts"] >= bt["rule_set_after"]["alerts"]
    # The rejected card-testing logic is not proposed again in the same form.
    rejected = {str(sorted((c["feature"], c["op"], str(c["value"])) for c in p["definition"]["conditions"]["all"]))
                for p in reg.list_proposals(tid, "rejected")}
    again = {str(sorted((c["feature"], c["op"], str(c["value"])) for c in p["definition"]["conditions"]["all"]))
             for p in new if p["definition"]}
    assert not (rejected & again)
    with db.tenant_tx(tid) as conn:
        runs = conn.execute("SELECT kind, trigger, summary FROM generation_runs WHERE tenant_id = %s ORDER BY created_at",
                            (tid,)).fetchall()
        audit = [r["action"] for r in conn.execute("SELECT action FROM audit_log WHERE tenant_id = %s AND action LIKE 'rules.generated%%' ORDER BY seq", (tid,))]
    assert [r["kind"] for r in runs] == ["onboarding", "update"] and runs[1]["trigger"] == "analyst_feedback_batch"
    assert audit == ["rules.generated.onboarding", "rules.generated.update"]
