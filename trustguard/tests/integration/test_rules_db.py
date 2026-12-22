"""No rule without approval (service AND database), the registry workflow, hot reload, and
the full Level 2 flow: hold, member message, YES releases, all in the audit log."""
from __future__ import annotations

import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from services.audit.log import PostgresAuditLog
from services.console.users import create_user
from services.ingestion.app import create_app
from services.ingestion.client import TrustGuardClient
from services.rule_engine.registry import (
    ApprovalError,
    ConsoleUser,
    ProposalStateError,
    RuleRegistry,
    RuleSetCache,
)
from services.tenants.models import PlanTier
from tests.conftest import txn

pytestmark = [pytest.mark.postgres]

RULE = {"name": "High-value online purchase on a new device", "severity": "critical", "score": 85,
        "typology": "account_takeover", "description": "test",
        "conditions": {"all": [{"feature": "transaction_type", "op": "eq", "value": "card_not_present"},
                               {"feature": "amount", "op": "gte", "value": 500},
                               {"feature": "is_new_device", "op": "eq", "value": True}]},
        "explanation_template": "This ${amount} online purchase came from a device never seen before."}


@pytest.fixture
def people(db, make_tenant):
    def _make(plan=PlanTier.PRO):
        tenant, key_id, secret = make_tenant(plan)
        tid = str(tenant.tenant_id)
        users = {}
        for role in ("analyst", "senior_analyst", "admin", "auditor"):
            email = f"{role}-{uuid.uuid4().hex[:6]}@example.org"
            uid = create_user(db, tid, email, role.title(), role, "correct horse battery")
            users[role] = ConsoleUser(tid, uid, email, role.title(), role)
        return tenant, key_id, secret, users
    return _make


def _propose(registry: RuleRegistry, user: ConsoleUser, rule=RULE) -> str:
    return registry.propose_manual(user, {"id": "R-0001", **rule}, "Seen in recent takeover cases.")


def test_only_senior_analysts_and_admins_can_approve_service_layer(db, people):
    _, _, _, u = people()
    reg = RuleRegistry(db)
    pid = _propose(reg, u["analyst"])                    # anyone who works cases may propose
    for role in ("analyst", "auditor"):
        with pytest.raises(ApprovalError):
            reg.approve(u[role], pid)
    with pytest.raises(ApprovalError):
        reg.reject(u["analyst"], pid, "no")
    assert reg.load_rule_set(u["admin"].tenant_id).rules == []
    out = reg.approve(u["senior_analyst"], pid)
    assert out["status"] == "active" and out["version"] == 1
    rs = reg.load_rule_set(u["admin"].tenant_id)
    assert [r.rule_id for r in rs.rules] == ["R-0001"] and rs.version >= 1


def test_database_refuses_live_rule_without_approval(db, people, pg):
    """Bypass the service entirely, as a buggy or compromised caller would."""
    _, _, _, u = people()
    tid = u["admin"].tenant_id
    definition = {"id": "R-0007", **RULE}
    with db.tenant_tx(tid) as conn:
        conn.execute("INSERT INTO rules (tenant_id, rule_id, name, created_by) VALUES (%s,'R-0007','x','test')", (tid,))
    for status in ("active", "shadow"):
        with pytest.raises(psycopg.errors.CheckViolation):
            with db.tenant_tx(tid) as conn:
                conn.execute("INSERT INTO rule_versions (tenant_id, rule_id, version, definition, status, created_by)"
                             " VALUES (%s,'R-0007',1,%s,%s,'test')", (tid, Jsonb(definition), status))
    # A draft is fine; promoting it with a made-up approval id is not (foreign key).
    with db.tenant_tx(tid) as conn:
        conn.execute("INSERT INTO rule_versions (tenant_id, rule_id, version, definition, status, created_by)"
                     " VALUES (%s,'R-0007',1,%s,'pending_approval','test')", (tid, Jsonb(definition)))
    # (The trigger refuses first; the foreign key would refuse too if the trigger were dropped.)
    with pytest.raises((psycopg.errors.ForeignKeyViolation, psycopg.errors.CheckViolation),
                       match="approval"):
        with db.tenant_tx(tid) as conn:
            conn.execute("UPDATE rule_versions SET status='active', approval_id=%s WHERE tenant_id=%s AND rule_id='R-0007'",
                         (str(uuid.uuid4()), tid))
    # An approval row naming an analyst is refused by the database's role check.
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with db.tenant_tx(tid) as conn:
            conn.execute("INSERT INTO rule_approvals (tenant_id, approval_id, rule_id, version, decision, approved_by,"
                         " approver_role) VALUES (%s,%s,'R-0007',1,'activate',%s,'admin')",
                         (tid, str(uuid.uuid4()), u["analyst"].user_id))
    # A shadow approval cannot be used to go active.
    aid = str(uuid.uuid4())
    with db.tenant_tx(tid) as conn:
        conn.execute("INSERT INTO rule_approvals (tenant_id, approval_id, rule_id, version, decision, approved_by,"
                     " approver_role) VALUES (%s,%s,'R-0007',1,'shadow',%s,'x')", (tid, aid, u["senior_analyst"].user_id))
        role = conn.execute("SELECT approver_role FROM rule_approvals WHERE tenant_id=%s AND approval_id=%s",
                            (tid, aid)).fetchone()["approver_role"]
    assert role == "senior_analyst"   # recorded by the database, not taken from the caller
    with pytest.raises(psycopg.errors.CheckViolation, match="does not allow activation"):
        with db.tenant_tx(tid) as conn:
            conn.execute("UPDATE rule_versions SET status='active', approval_id=%s WHERE tenant_id=%s AND rule_id='R-0007'",
                         (aid, tid))
    with db.tenant_tx(tid) as conn:
        conn.execute("UPDATE rule_versions SET status='shadow', approval_id=%s WHERE tenant_id=%s AND rule_id='R-0007'",
                     (aid, tid))
    # Versions are immutable once written: the service role has no grant on the column at all,
    # and even the schema owner is stopped by the trigger.
    edit = ("UPDATE rule_versions SET definition = definition || '{\"score\": 99}' "
            "WHERE tenant_id=%s AND rule_id='R-0007'")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with db.tenant_tx(tid) as conn:
            conn.execute(edit, (tid,))
    with pytest.raises(psycopg.errors.CheckViolation, match="immutable"):
        with psycopg.connect(pg.database_admin_url) as conn:
            conn.execute(edit, (tid,))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with db.tenant_tx(tid) as conn:
            conn.execute("DELETE FROM rule_approvals WHERE tenant_id=%s", (tid,))


def test_workflow_edit_shadow_promote_reject_rollback_and_hot_reload(db, people):
    _, _, _, u = people()
    tid, senior = u["admin"].tenant_id, u["senior_analyst"]
    reg, cache = RuleRegistry(db), RuleSetCache(RuleRegistry(db), check_interval=0)
    assert cache.get(tid).rules == []

    pid = _propose(reg, u["analyst"])
    edited = {"id": "R-0001", **RULE, "score": 60}
    assert reg.approve(senior, pid, mode="shadow", edited_definition=edited)["status"] == "shadow"
    rs = cache.get(tid)
    assert rs.rules[0].status == "shadow" and rs.rules[0].score == 60      # reloaded without a restart
    assert reg.approve(senior, pid, mode="activate")["status"] == "active"  # promote from shadow
    assert cache.get(tid).rules[0].status == "active"

    with pytest.raises(ProposalStateError, match="reason"):
        reg.reject(senior, _propose(reg, u["analyst"], {**RULE, "score": 20,
                                                         "conditions": {"feature": "amount", "op": "gte", "value": 9000}}), " ")
    pid2 = reg.list_proposals(tid)[0]["proposal_id"]
    reg.reject(senior, pid2, "Too broad for our members; large purchases are normal for small businesses.")
    assert reg.list_proposals(tid, "rejected")[0]["review_reason"].startswith("Too broad")

    # A modification goes in as version 2; rollback re-activates version 1 under a new approval.
    with db.tenant_tx(tid) as conn:
        p3 = reg.insert_proposal(conn, tid, kind="modify", rule_id="R-0001", base_version=1, created_by="ai:mock",
                                 definition={**edited, "score": 70}, rationale="Raise weight.")
    assert reg.approve(senior, p3)["version"] == 2
    lib = {r["rule_id"]: r for r in reg.list_rules(tid)}["R-0001"]
    assert [v["status"] for v in lib["versions"]] == ["retired", "active"]
    reg.rollback(senior, "R-0001", 1, "v2 raised too many alerts")
    lib = {r["rule_id"]: r for r in reg.list_rules(tid)}["R-0001"]
    assert [v["status"] for v in lib["versions"]] == ["active", "retired"]
    assert lib["versions"][0]["approval_decision"] == "rollback"
    reg.retire(u["admin"], "R-0001", "Replaced by a newer rule")
    assert cache.get(tid).rules == []
    with db.tenant_tx(tid) as conn:
        actions = [r["action"] for r in conn.execute(
            "SELECT action FROM audit_log WHERE tenant_id=%s AND action LIKE 'rule.%%' ORDER BY seq", (tid,))]
    assert actions == ["rule.proposed", "rule.shadowed", "rule.activated", "rule.proposed", "rule.rejected",
                       "rule.proposed", "rule.activated", "rule.rolled_back", "rule.retired"]


def test_rule_tables_are_tenant_isolated(db, people):
    _, _, _, a = people()
    _, _, _, b = people()
    reg = RuleRegistry(db)
    _propose(reg, a["analyst"])
    assert reg.list_proposals(b["admin"].tenant_id) == []
    with db.tenant_tx(b["admin"].tenant_id) as conn:
        for t in ("rule_proposals", "users", "rule_versions", "decisions", "cases", "holds", "member_outreach"):
            assert conn.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"] == (4 if t == "users" else 0)
    with pytest.raises(ProposalStateError):   # b cannot approve a's proposal: it does not exist for b
        reg.approve(b["admin"], reg.list_proposals(a["admin"].tenant_id)[0]["proposal_id"])


@pytest.fixture(scope="module")
def http(pg, redis_client):
    with TestClient(create_app(pg)) as client:
        yield client


def test_level2_hold_member_yes_releases_and_everything_is_audited(db, admin, people, http, pg):
    tenant, key_id, secret, u = people(PlanTier.GROWTH)
    tid = str(tenant.tenant_id)
    admin.set_autonomy_level(tid, 2, actor="admin:test", reason="test")
    reg = RuleRegistry(db)
    reg.approve(u["senior_analyst"], _propose(reg, u["analyst"]))
    client = TrustGuardClient("", key_id, secret, http=http)
    http.app.state.directory.invalidate()

    # A normal purchase first, so the next device really is new to this member.
    assert client.post_transaction(txn(device_id="DEV-A", amount="25.00")).json()["decision"]["action"] == "approve"
    r = client.post_transaction(txn(device_id="DEV-B", amount="642.18", merchant_name="Gadget Hub"))
    d = r.json()["decision"]
    assert r.status_code == 200 and d["action"] == "hold" and d["band"] == "critical"
    assert d["fired_rules"][0]["rule_id"] == "R-0001"
    txn_id = r.json()["transaction_id"]
    with db.tenant_tx(tid) as conn:
        o = conn.execute("SELECT * FROM member_outreach WHERE tenant_id=%s AND transaction_id=%s", (tid, txn_id)).fetchone()
        hold = conn.execute("SELECT status FROM holds WHERE tenant_id=%s AND transaction_id=%s", (tid, txn_id)).fetchone()
    assert hold["status"] == "held" and o["status"] == "sent" and o["provider_ref"].startswith("sim-sms-")
    assert "Did you make a $642.18 purchase at Gadget Hub" in o["message"] and "http" not in o["message"]

    reply = client._post("/v1/outreach/replies", {"outreach_id": str(o["outreach_id"]), "text": "Yes!"})
    assert reply.status_code == 200 and reply.json()["hold"] == "released"
    with db.tenant_tx(tid) as conn:
        t = conn.execute("SELECT label, label_source FROM transactions WHERE tenant_id=%s AND transaction_id=%s",
                         (tid, txn_id)).fetchone()
        case = conn.execute("SELECT status, resolution FROM cases WHERE tenant_id=%s AND transaction_id=%s",
                            (tid, txn_id)).fetchone()
        acts = [r["action_type"] for r in conn.execute(
            "SELECT action_type FROM autonomous_actions WHERE tenant_id=%s AND transaction_id=%s ORDER BY created_at",
            (tid, txn_id))]
        trail = [r["action"] for r in conn.execute(
            "SELECT action FROM audit_log WHERE tenant_id=%s AND entity_id IN (%s, %s) ORDER BY seq",
            (tid, txn_id, str(o["outreach_id"])))]
    assert (t["label"], t["label_source"]) == ("legit", "member_confirmation")
    assert (case["status"], case["resolution"]) == ("closed", "legit")
    assert acts == ["hold", "member_outreach", "release_on_yes"]
    assert trail == ["autonomous.hold_and_outreach", "transaction.decided", "outreach.reply_yes"]
    with psycopg.connect(pg.database_admin_url, row_factory=dict_row) as conn:
        assert PostgresAuditLog.verify(conn, tid).ok


def test_member_no_declines_blocks_card_and_escalates(db, admin, people, http):
    tenant, key_id, secret, u = people(PlanTier.PRO)
    tid = str(tenant.tenant_id)
    admin.set_autonomy_level(tid, 3, actor="admin:test", reason="test")
    reg = RuleRegistry(db)
    reg.approve(u["admin"], _propose(reg, u["analyst"]))
    http.app.state.directory.invalidate()
    client = TrustGuardClient("", key_id, secret, http=http)
    client.post_transaction(txn(device_id="DEV-A", amount="25.00"))
    r = client.post_transaction(txn(device_id="DEV-Z", amount="900.00"))
    assert r.json()["decision"]["action"] == "hold"
    with db.tenant_tx(tid) as conn:
        oid = conn.execute("SELECT outreach_id FROM member_outreach WHERE tenant_id=%s", (tid,)).fetchone()["outreach_id"]
    out = client._post("/v1/outreach/replies", {"outreach_id": str(oid), "text": "NO"}).json()
    assert out == {"outreach_id": str(oid), "answer": "no", "hold": "declined", "holds_declined": 1, "card_blocked": True}
    with db.tenant_tx(tid) as conn:
        case = conn.execute("SELECT status, priority, origin FROM cases WHERE tenant_id=%s", (tid,)).fetchone()
        lab = conn.execute("SELECT label FROM transactions WHERE tenant_id=%s AND transaction_id=%s",
                           (tid, r.json()["transaction_id"])).fetchone()["label"]
    assert (case["status"], case["priority"], case["origin"]) == ("escalated", "urgent", "member_said_no")
    assert lab == "fraud"


def test_level0_records_only_and_level1_flags_but_never_holds(db, admin, people, http):
    tenant, key_id, secret, u = people(PlanTier.STARTER)
    tid = str(tenant.tenant_id)
    reg = RuleRegistry(db)
    reg.approve(u["senior_analyst"], _propose(reg, u["analyst"]))
    client = TrustGuardClient("", key_id, secret, http=http)
    client.post_transaction(txn(device_id="DEV-A", amount="25.00"))
    # Level 0 (trial): the decision TrustGuard would make is recorded, nothing else happens.
    d0 = client.post_transaction(txn(device_id="DEV-C", amount="700.00")).json()["decision"]
    assert d0["action"] == "flag_urgent" and d0["autonomy_level"] == 0
    with db.tenant_tx(tid) as conn:
        assert conn.execute("SELECT count(*) AS n FROM decisions").fetchone()["n"] == 2
        assert conn.execute("SELECT count(*) AS n FROM cases").fetchone()["n"] == 0
    # Level 1 (assist): an urgent case for an analyst; still no hold and no member contact.
    admin.set_autonomy_level(tid, 1, actor="admin:test", reason="trial complete")
    http.app.state.directory.invalidate()
    d1 = client.post_transaction(txn(device_id="DEV-D", amount="800.00")).json()["decision"]
    assert d1["action"] == "flag_urgent" and d1["autonomy_level"] == 1
    with db.tenant_tx(tid) as conn:
        case = conn.execute("SELECT priority, status, origin FROM cases").fetchone()
        assert (case["priority"], case["status"], case["origin"]) == ("urgent", "open", "rules")
        assert conn.execute("SELECT count(*) AS n FROM holds").fetchone()["n"] == 0
        assert conn.execute("SELECT count(*) AS n FROM member_outreach").fetchone()["n"] == 0


def test_a_burst_is_one_case_one_message_and_yes_never_releases_unasked_holds(db, admin, people, http):
    """Card testing produces many suspicious charges in minutes. The member must get ONE
    message, the analyst ONE case, and a YES about one charge must not release the others."""
    tenant, key_id, secret, u = people(PlanTier.GROWTH)
    tid = str(tenant.tenant_id)
    admin.set_autonomy_level(tid, 2, actor="admin:test", reason="test")
    reg = RuleRegistry(db)
    reg.approve(u["senior_analyst"], _propose(reg, u["analyst"]))
    http.app.state.directory.invalidate()
    client = TrustGuardClient("", key_id, secret, http=http)
    client.post_transaction(txn(device_id="DEV-A", amount="25.00"))
    ids = []
    for i in range(5):
        r = client.post_transaction(txn(device_id=f"DEV-N{i}", amount=f"{600 + i}.00"))
        assert r.json()["decision"]["action"] == "hold"
        ids.append(r.json()["transaction_id"])
    with db.tenant_tx(tid) as conn:
        assert conn.execute("SELECT count(*) AS n FROM cases").fetchone()["n"] == 1
        assert conn.execute("SELECT count(*) AS n FROM case_transactions").fetchone()["n"] == 5
        assert conn.execute("SELECT count(*) AS n FROM holds WHERE status = 'held'").fetchone()["n"] == 5
        o = conn.execute("SELECT * FROM member_outreach").fetchall()
    assert len(o) == 1 and o[0]["transaction_id"] == ids[0]           # one message, about the first charge
    yes = client.post_outreach_reply(str(o[0]["outreach_id"]), "yes").json()
    assert yes["hold"] == "released" and yes["related_holds_for_analyst"] == 4
    with db.tenant_tx(tid) as conn:
        assert conn.execute("SELECT count(*) AS n FROM holds WHERE status = 'held'").fetchone()["n"] == 4
        case = conn.execute("SELECT status FROM cases").fetchone()
    assert case["status"] == "open"                                   # back to a person for the rest
    case_id = None
    with db.tenant_tx(tid) as conn:
        case_id = str(conn.execute("SELECT case_id FROM cases").fetchone()["case_id"])
    from services.orchestrator.actions import ActionService
    res = ActionService(db).case_action(u["analyst"], case_id, "mark_fraud", "card testing burst")
    assert res["holds_resolved"] == 4 and res["transactions_labeled"] == 5
    with db.tenant_tx(tid) as conn:
        labels = {r["label"] for r in conn.execute("SELECT label FROM transactions WHERE transaction_id = ANY(%s)", (ids[1:],))}
    assert labels == {"fraud"}
