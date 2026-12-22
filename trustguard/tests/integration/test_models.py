"""TrustGuard Sentinel: training, calibration, approval workflow, database guards, and live use."""
from __future__ import annotations

import uuid

import numpy as np
import psycopg
import pytest

from services.console.users import create_user
from services.models.registry import ModelRegistry, TenantModelRouter
from services.models.sentinel import SentinelModel, train_sentinel
from services.orchestrator.service import DecisionService
from services.rule_engine.registry import ApprovalError, ConsoleUser, ProposalStateError, RuleRegistry, RuleSetCache
from services.rule_generator.profile import split_train_holdout
from services.small_lm.second_opinion import validate_output
from tests.integration.test_learning_loop import _frame

pytestmark = [pytest.mark.postgres]


@pytest.fixture(scope="module")
def frames():
    frame, labels = _frame(n=16000, seed=5)
    return split_train_holdout(frame, labels)


@pytest.fixture
def world(db, make_tenant):
    tenant, _, _ = make_tenant()
    tid = str(tenant.tenant_id)
    users = {}
    for role in ("analyst", "senior_analyst", "admin"):
        uid = create_user(db, tid, f"{role}-{uuid.uuid4().hex[:6]}@example.org", role.title(), role,
                          "correct horse battery")
        users[role] = ConsoleUser(tid, uid, f"{role}@example.org", role.title(), role)
    return tid, users, ModelRegistry(db)


def test_sentinel_learns_calibrated_probabilities_and_explains_itself(frames):
    train, holdout = frames
    m = train_sentinel(train, holdout)
    h = m.metrics["holdout"]
    assert h["average_precision"] > 0.6 and h["roc_auc"] > 0.95
    assert h["calibration_error"] < 0.02                     # probabilities mean what they say
    p = m.predict_frame(holdout.frame)
    assert np.all((p >= 0) & (p <= 1))
    # Round trip through the stored artifact gives identical predictions.
    data = m.to_bytes()
    m2 = SentinelModel.from_bytes(data)
    assert np.allclose(m2.predict_frame(holdout.frame), p) and len(SentinelModel.digest(data)) == 64
    # A takeover-shaped transaction is explained by the signals that make it risky.
    row = {"amount": 900.0, "is_new_device": True, "amount_zscore_90d": 6.0, "transaction_type": "card_present",
           "channel": "pos", "small_amount_count_1h": 0, "txn_count_1h": 0, "device_member_count": 1}
    prob, up, down = m2.predict_one(row)
    assert prob > 0.3 and up and all(c > 0 for _, _, c in up) and all(c < 0 for _, _, c in down)


def test_needs_enough_confirmed_fraud(frames):
    train, _ = frames
    few = type(train)(train.frame.iloc[:400].reset_index(drop=True), train.y[:400] * 0, train.days)
    with pytest.raises(ValueError, match="at least 20"):
        train_sentinel(few)


def test_approval_workflow_and_champion_challenger(db, world, frames):
    tid, u, reg = world
    router = TenantModelRouter(reg, check_interval=0)
    assert router.for_tenant(tid) is None                      # no approved model: rules decide alone

    c1 = reg.train_candidate(tid, trigger="test", created_by="service:test", frames=frames)
    assert router.for_tenant(tid) is None                      # a candidate is not live
    with pytest.raises(ApprovalError):
        reg.approve(u["analyst"], c1["model_id"])
    reg.approve(u["senior_analyst"], c1["model_id"], "looks good")
    live = router.for_tenant(tid)
    assert live is not None and live.name.endswith("v1")

    c2 = reg.train_candidate(tid, trigger="test", created_by="service:test", frames=frames)
    assert c2["version"] == 2 and "champion" in c2["comparison"] and "average_precision_change" in c2["comparison"]
    with pytest.raises(ProposalStateError):
        reg.reject(u["admin"], c2["model_id"], "  ")
    reg.reject(u["admin"], c2["model_id"], "no improvement over the champion")
    with pytest.raises(ProposalStateError):
        reg.approve(u["admin"], c2["model_id"])                # rejected stays rejected

    c3 = reg.train_candidate(tid, trigger="test", created_by="service:test", frames=frames)
    reg.approve(u["admin"], c3["model_id"])
    st = {v["version"]: v["status"] for v in reg.list_versions(tid)}
    assert st == {1: "retired", 2: "rejected", 3: "active"} and router.for_tenant(tid).name.endswith("v3")

    reg.rollback(u["senior_analyst"], c1["model_id"], "back to v1 while we investigate")
    assert router.for_tenant(tid).name.endswith("v1")
    reg.turn_off(u["admin"], "pausing the second opinion")
    assert router.for_tenant(tid) is None

    with db.tenant_tx(tid) as conn:
        acts = [r["action"] for r in conn.execute(
            "SELECT action FROM audit_log WHERE tenant_id = %s AND action LIKE 'model.%%' ORDER BY seq", (tid,))]
    assert acts == ["model.trained", "model.activated", "model.trained", "model.rejected", "model.trained",
                    "model.activated", "model.rolled_back", "model.turned_off"]


def test_database_refuses_unapproved_or_tampered_models(db, pg, world, frames):
    tid, u, reg = world
    c = reg.train_candidate(tid, trigger="test", created_by="service:test", frames=frames)
    # The application role cannot rewrite the artifact at all.
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with db.tenant_tx(tid) as conn:
            conn.execute("UPDATE model_versions SET artifact = 'x' WHERE model_id = %s", (c["model_id"],))
    # Going live without an approver, or with an analyst as approver, is refused by the database itself.
    with pytest.raises((psycopg.errors.CheckViolation, psycopg.errors.InsufficientPrivilege)):
        with db.tenant_tx(tid) as conn:
            conn.execute("UPDATE model_versions SET status = 'active' WHERE model_id = %s", (c["model_id"],))
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="may not approve models"):
        with db.tenant_tx(tid) as conn:
            conn.execute("UPDATE model_versions SET status = 'active', approved_by = %s WHERE model_id = %s",
                         (u["analyst"].user_id, c["model_id"]))
    # Even the owner role cannot alter a stored model, and a digest mismatch is refused on insert.
    with psycopg.connect(pg.database_admin_url) as conn:
        with pytest.raises(psycopg.errors.CheckViolation, match="immutable"):
            conn.execute("UPDATE model_versions SET artifact = 'x' WHERE model_id = %s", (c["model_id"],))
    with pytest.raises(psycopg.errors.CheckViolation, match="SHA-256"):
        with db.tenant_tx(tid) as conn:
            conn.execute("INSERT INTO model_versions (tenant_id, model_id, family, version, status, artifact, sha256, "
                         "trigger, created_by) VALUES (%s, %s, 'sentinel', 99, 'candidate', 'abc', %s, 't', 't')",
                         (tid, str(uuid.uuid4()), "0" * 64))


def test_decisions_use_the_institutions_own_model(db, world, frames):
    tid, u, reg = world
    c = reg.train_candidate(tid, trigger="test", created_by="service:test", frames=frames)
    reg.approve(u["admin"], c["model_id"])
    svc = DecisionService(RuleSetCache(RuleRegistry(db), check_interval=0), TenantModelRouter(reg, check_interval=0))
    settings = svc.tenant_settings(db, tid)
    feats = {"amount": 1500.0, "is_new_device": True, "amount_zscore_90d": 6.5, "transaction_type": "card_present",
             "channel": "pos", "small_amount_count_1h": 0, "txn_count_1h": 0, "device_member_count": 1}
    txn = {"transaction_id": "T-1", "amount": 1500.0, "transaction_type": "card_present", "channel": "pos"}
    # Force the second opinion to run by putting this transaction in the QC sample.
    s = svc.score(tid, 1, txn, feats, {**settings, "qc_sample_rate": 1.0})
    assert s.lm is not None and s.lm["model"].startswith("trustguard-sentinel v") and s.lm["fallback"] is None
    v = validate_output({k: s.lm[k] for k in ("verdict", "confidence", "reasoning", "agrees_with_rules",
                                              "additional_signals")})
    assert "fraud probability" in v.reasoning
