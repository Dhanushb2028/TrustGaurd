"""The Analyst Console API: sign-in, role-based access, case work, rules, admin, audit, ROI."""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from services.console.app import create_app as create_console
from services.console.users import create_user
from services.ingestion.app import create_app as create_ingestion
from services.ingestion.client import TrustGuardClient
from services.tenants.models import PlanTier
from tests.conftest import txn

pytestmark = [pytest.mark.postgres, pytest.mark.redis]
PW = "correct horse battery"
RULE = {"name": "High-value online purchase on a new device", "severity": "critical", "score": 85,
        "typology": "account_takeover",
        "conditions": {"all": [{"feature": "transaction_type", "op": "eq", "value": "card_not_present"},
                               {"feature": "amount", "op": "gte", "value": 500},
                               {"feature": "is_new_device", "op": "eq", "value": True}]},
        "explanation_template": "This ${amount} online purchase came from a device never seen before."}


@pytest.fixture(scope="module")
def console(pg, redis_client):
    with TestClient(create_console(pg)) as c:
        yield c


@pytest.fixture(scope="module")
def ingest(pg, redis_client):
    with TestClient(create_ingestion(pg)) as c:
        yield c


@pytest.fixture
def inst(db, make_tenant, console):
    tenant, key_id, secret = make_tenant(PlanTier.GROWTH)
    tid = str(tenant.tenant_id)
    emails = {}
    for role in ("analyst", "senior_analyst", "admin", "auditor"):
        emails[role] = f"{role}-{uuid.uuid4().hex[:6]}@example.org"
        create_user(db, tid, emails[role], role.title(), role, PW)

    def as_(role: str) -> dict[str, str]:
        r = console.post("/api/login", json={"tenant": tenant.slug, "email": emails[role], "password": PW})
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json()['token']}"}
    return tenant, key_id, secret, as_


def test_sign_in_and_session(console, inst):
    tenant, _, _, as_ = inst
    assert console.post("/api/login", json={"tenant": tenant.slug, "email": "nobody@example.org", "password": PW}).status_code == 401
    assert console.post("/api/login", json={"tenant": tenant.slug, "email": "x@example.org", "password": "wrong-password"}).status_code == 401
    assert console.get("/api/me").status_code == 401
    assert console.get("/api/me", headers={"Authorization": "Bearer forged.token"}).status_code == 401
    me = console.get("/api/me", headers=as_("analyst")).json()
    assert me["user"]["role"] == "analyst" and me["tenant"]["slug"] == tenant.slug and me["tenant"]["is_demo"]


def test_roles_are_enforced(console, inst):
    _, _, _, as_ = inst
    analyst, auditor = as_("analyst"), as_("auditor")
    pid = console.post("/api/rules/proposals", headers=analyst, json={"definition": RULE, "rationale": "takeovers"}).json()["proposal_id"]
    assert console.post(f"/api/rules/proposals/{pid}/approve", headers=analyst, json={}).status_code == 403
    assert console.post(f"/api/rules/proposals/{pid}/reject", headers=auditor, json={"reason": "nope"}).status_code == 403
    assert console.put("/api/admin/settings", headers=analyst, json={"qc_sample_rate": 0.1}).status_code == 403
    assert console.get("/api/audit", headers=analyst).status_code == 403
    assert console.post("/api/rules/proposals", headers=auditor, json={"definition": RULE, "rationale": "x" * 5}).status_code == 403
    assert console.get("/api/audit", headers=auditor).status_code == 200
    assert console.get("/api/audit/verify", headers=auditor).json()["ok"] is True
    bad = {**RULE, "conditions": {"feature": "zip_code", "op": "eq", "value": "19801"}}
    r = console.post("/api/rules/proposals", headers=analyst, json={"definition": bad, "rationale": "proxy"})
    assert r.status_code == 422 and "protected characteristic" in r.text


def test_rule_to_alert_to_case_decision(console, ingest, inst, admin):
    tenant, key_id, secret, as_ = inst
    senior, analyst = as_("senior_analyst"), as_("analyst")
    pid = console.post("/api/rules/proposals", headers=analyst, json={"definition": RULE, "rationale": "takeovers"}).json()["proposal_id"]
    lint = console.post("/api/rules/lint", headers=senior, json={"definition": {**RULE, "id": "R-0001"}}).json()
    assert lint["issues"] == []
    assert console.post(f"/api/rules/proposals/{pid}/approve", headers=senior, json={"mode": "activate"}).json()["status"] == "active"
    rules = console.get("/api/rules", headers=analyst).json()["rules"]
    assert rules[0]["status"] == "active" and rules[0]["versions"][0]["approved_by_name"] == "Senior_Analyst"

    admin.set_autonomy_level(tenant.tenant_id, 1, actor="admin:test", reason="test")
    ingest.app.state.directory.invalidate()
    client = TrustGuardClient("", key_id, secret, http=ingest)
    client.post_transaction(txn(device_id="DEV-A", amount="20.00"))
    tid_ = client.post_transaction(txn(device_id="DEV-NEW", amount="750.00")).json()["transaction_id"]

    alerts = console.get("/api/alerts", headers=analyst).json()["alerts"]
    assert len(alerts) == 1 and alerts[0]["transaction_id"] == tid_ and alerts[0]["priority"] == "urgent"
    case_id = alerts[0]["case_id"]
    d = console.get(f"/api/cases/{case_id}", headers=analyst).json()
    assert d["decision"]["action"] == "flag_urgent" and d["explanation" if "explanation" in d else "decision"]
    assert d["decision"]["explanation"]["analyst"]["rules"][0]["rule_id"] == "R-0001"
    assert len(d["timeline"]) == 2 and {x["device_id"] for x in d["devices"]} == {"DEV-A", "DEV-NEW"}
    assert console.post(f"/api/cases/{case_id}/actions", headers=as_("auditor"), json={"action": "mark_fraud"}).status_code == 403
    r = console.post(f"/api/cases/{case_id}/actions", headers=analyst, json={"action": "mark_fraud", "note": "member confirmed by phone"})
    assert r.status_code == 200 and r.json()["label"] == "fraud"
    assert console.get("/api/alerts", headers=analyst).json()["alerts"] == []
    assert console.post(f"/api/cases/{case_id}/actions", headers=analyst, json={"action": "escalate"}).status_code == 409

    dash = console.get("/api/dashboard?days=30", headers=analyst).json()
    assert dash["transactions"] == 2 and dash["fraud_caught"] == 1 and dash["recall"] == 1.0
    assert dash["graduation"]["recommend_upgrade"] is False
    roi = console.get("/api/roi?days=60", headers=analyst).json()
    assert roi["trustguard"]["fraud_caught"] == 1 and roi["baseline"]["fraud_caught"] == 0
    assert roi["fraud_caught_only_by_trustguard"] == 1 and roi["annual_subscription_cost"] == 24000
    pdf = console.get("/api/roi.pdf", headers=analyst)
    assert pdf.headers["content-type"] == "application/pdf" and pdf.content.startswith(b"%PDF")
    audit = console.get("/api/audit?action=case.", headers=as_("auditor")).json()["entries"]
    assert audit[0]["action"] == "case.mark_fraud" and "member confirmed by phone" in audit[0]["payload"]


def test_admin_settings_autonomy_users_and_keys(console, inst, make_tenant):
    tenant, _, _, as_ = inst
    adm = as_("admin")
    assert console.put("/api/admin/settings", headers=adm, json={"band_thresholds": {"uncertain": 60, "suspicious": 50}}).status_code == 422
    assert console.put("/api/admin/settings", headers=adm, json={"no_such_setting": 1}).status_code == 422
    s = console.put("/api/admin/settings", headers=adm, json={"hold_min_confidence": 0.9, "outreach": {"reply_window_minutes": 45}}).json()
    assert s["settings"]["hold_min_confidence"] == 0.9 and s["settings"]["outreach"] == {"channel": "sms", "reply_window_minutes": 45}
    # Growth plan caps autonomy at Level 2, in the service and in the database.
    assert console.post("/api/admin/autonomy", headers=adm, json={"level": 3, "reason": "try"}).status_code == 409
    assert console.post("/api/admin/autonomy", headers=adm, json={"level": 2, "reason": "trial complete"}).json()["autonomy_level"] == 2
    assert console.post("/api/admin/autonomy", headers=as_("senior_analyst"), json={"level": 1, "reason": "x" * 3}).status_code == 403
    # Break-glass support access must expire.
    assert console.post("/api/admin/users", headers=adm, json={"email": "sup@example.org", "display_name": "Support",
                                                               "role": "trustguard_support", "password": PW}).status_code == 422
    assert console.post("/api/admin/users", headers=adm, json={"email": "sup@example.org", "display_name": "Support",
                                                               "role": "trustguard_support", "password": PW, "access_hours": 4}).status_code == 200
    sup = console.post("/api/login", json={"tenant": tenant.slug, "email": "sup@example.org", "password": PW}).json()["token"]
    h = {"Authorization": f"Bearer {sup}"}
    assert console.get("/api/audit", headers=h).status_code == 200
    assert console.put("/api/admin/settings", headers=h, json={"qc_sample_rate": 0.5}).status_code == 403
    overview = console.get("/api/admin", headers=adm).json()
    me_id = console.get("/api/me", headers=adm).json()["user"]["id"]
    assert console.patch(f"/api/admin/users/{me_id}", headers=adm, json={"active": False}).status_code == 409
    key = console.post("/api/admin/api-keys", headers=adm, json={"label": "core"}).json()
    assert key["secret"] and key["key_id"].startswith("tgk_")
    other, other_key, _ = make_tenant()
    assert console.delete(f"/api/admin/api-keys/{other_key}", headers=adm).status_code == 404   # not ours
    assert console.delete(f"/api/admin/api-keys/{key['key_id']}", headers=adm).status_code == 200
    assert overview["plan_limits"]["max_autonomy_level"] == 2 and len(overview["policy_table"]) == 6


def test_model_endpoints_need_an_approver(console, inst, db):
    """The Models page API: anyone signed in can read; only a senior analyst or admin can approve."""
    from services.models.registry import ModelRegistry
    from services.rule_generator.profile import split_train_holdout
    from tests.integration.test_learning_loop import _frame
    tenant, _, _, as_ = inst
    tid = str(tenant.tenant_id)
    frame, labels = _frame(n=9000, seed=9)
    c = ModelRegistry(db).train_candidate(tid, trigger="test", created_by="service:test",
                                          frames=split_train_holdout(frame, labels))
    analyst, senior = as_("analyst"), as_("senior_analyst")
    data = console.get("/api/models", headers=analyst).json()
    assert data["versions"][0]["status"] == "candidate" and "artifact" not in data["versions"][0]
    assert console.get("/api/me", headers=analyst).json()["counts"]["pending_models"] == 1
    note = {"note": "reviewed the held-out results"}
    assert console.post(f"/api/models/{c['model_id']}/approve", headers=analyst, json=note).status_code == 403
    assert console.post("/api/models/train", headers=analyst, json={}).status_code == 403
    assert console.post(f"/api/models/{c['model_id']}/approve", headers=senior, json=note).status_code == 200
    assert console.post(f"/api/models/{c['model_id']}/approve", headers=senior, json=note).status_code == 409
    adm = console.get("/api/admin", headers=as_("admin")).json()
    assert adm["data_connections"]["second_opinion"].startswith("trustguard-sentinel v1")
    assert adm["data_connections"]["rule_model"].startswith("trustguard-rule-intelligence")
