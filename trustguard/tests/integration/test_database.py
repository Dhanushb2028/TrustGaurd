"""Database-enforced guarantees: tenant isolation, append-only audit, plan limits, token-only storage."""
from __future__ import annotations

import psycopg
import pytest
from psycopg.rows import dict_row

from services.audit.log import AuditEvent, PostgresAuditLog
from services.tenants.models import AutonomyNotAllowed, PlanTier

pytestmark = pytest.mark.postgres

_ROW = ("INSERT INTO transactions (tenant_id, transaction_id, member_id, account_id, ts, amount, currency, "
        "transaction_type, direction, channel, source) VALUES (%s, %s, 'M1', %s, now(), 10, 'USD', 'ach', 'debit', 'online', 'test')")
ACCT = "acct_" + "a" * 32


def _insert(db, tenant_id, txn_id="X1"):
    with db.tenant_tx(tenant_id) as conn:
        conn.execute(_ROW, (tenant_id, txn_id, ACCT))
        PostgresAuditLog.append(conn, tenant_id, AuditEvent("service:test", "transaction.ingested", "transaction", txn_id, {"n": 1}))


def test_data_plane_role_cannot_bypass_row_level_security(pg):
    with psycopg.connect(pg.database_url, row_factory=dict_row) as conn:
        role = conn.execute("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user").fetchone()
        owned = conn.execute("SELECT count(*) AS n FROM pg_tables WHERE schemaname = 'public' AND tableowner = current_user").fetchone()
    assert role == {"rolsuper": False, "rolbypassrls": False} and owned["n"] == 0


def test_tenant_isolation_for_reads_and_writes(db, make_tenant):
    (a, key_a, _), (b, _, _) = make_tenant(), make_tenant()
    _insert(db, a.tenant_id)
    _insert(db, b.tenant_id)
    tables = ["tenants", "transactions", "audit_log", "audit_chain_head"]
    with db.tenant_tx(a.tenant_id) as conn:
        for t in tables:
            seen = {str(r["tenant_id"]) for r in conn.execute(f"SELECT tenant_id FROM {t}")}   # no WHERE clause on purpose
            assert seen == {str(a.tenant_id)}, t
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM api_credentials")       # not even its own credentials
    # Writing a row for another tenant is refused by the policy's WITH CHECK.
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with db.tenant_tx(a.tenant_id) as conn:
            conn.execute(_ROW, (b.tenant_id, "X2", ACCT))
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with db.tenant_tx(a.tenant_id) as conn:
            conn.execute("INSERT INTO audit_log (tenant_id, actor, action, entity_type, entity_id, payload) "
                         "VALUES (%s, 'x', 'forged', 't', 'i', '{}')", (b.tenant_id,))
    # With no tenant context at all, every table is empty (fail closed).
    with db.system_tx() as conn:
        assert all(conn.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"] == 0 for t in tables)
        assert conn.execute("SELECT * FROM auth_lookup_credential(%s)", (key_a,)).fetchone()["tenant_id"] == a.tenant_id


def test_tenant_context_does_not_leak_between_pooled_connections(db, make_tenant):
    (a, _, _), (b, _, _) = make_tenant(), make_tenant()
    _insert(db, a.tenant_id)
    for _ in range(8):   # more iterations than pool connections, so connections are reused
        with db.tenant_tx(b.tenant_id) as conn:
            assert conn.execute("SELECT count(*) AS n FROM transactions").fetchone()["n"] == 0
        with db.system_tx() as conn:
            assert conn.execute("SELECT count(*) AS n FROM transactions").fetchone()["n"] == 0


def test_audit_log_is_append_only_for_every_role(pg, db, make_tenant):
    tenant, _, _ = make_tenant()
    _insert(db, tenant.tenant_id)
    for dsn in (pg.database_url, pg.database_admin_url):
        for stmt in ("UPDATE audit_log SET payload = '{}' WHERE tenant_id = %s",
                     "DELETE FROM audit_log WHERE tenant_id = %s", "TRUNCATE audit_log"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with psycopg.connect(dsn) as conn:
                    conn.execute("SELECT set_config('app.tenant_id', %s, false)", (str(tenant.tenant_id),))
                    conn.execute(stmt, (tenant.tenant_id,) if "%s" in stmt else None)


def test_database_chain_matches_python_verifier_and_tampering_is_detected(pg, db, make_tenant):
    tenant, _, _ = make_tenant()
    for i in range(5):
        _insert(db, tenant.tenant_id, f"X{i}")
    with db.tenant_tx(tenant.tenant_id) as conn:
        ok = PostgresAuditLog.verify(conn, tenant.tenant_id)
        checkpoint = {ok.head_seq: ok.head_hash}
    assert ok.ok and ok.entries_checked == 7           # tenant.created, api_key.issued, five transactions

    # Simulate an insider with owner rights who disables the guard trigger and edits history.
    with psycopg.connect(pg.database_admin_url) as conn:
        conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_no_update_delete")
        try:
            conn.execute("UPDATE audit_log SET payload = %s WHERE tenant_id = %s AND seq = 4", ('{"n":999}', tenant.tenant_id))
        finally:
            conn.execute("ALTER TABLE audit_log ENABLE TRIGGER audit_log_no_update_delete")
    with db.tenant_tx(tenant.tenant_id) as conn:
        bad = PostgresAuditLog.verify(conn, tenant.tenant_id, checkpoint)
    assert not bad.ok and bad.first_bad_seq == 4 and bad.entries_checked == 3


def test_autonomy_level_is_capped_by_plan_in_service_and_in_database(pg, admin, make_tenant):
    tenant, _, _ = make_tenant(PlanTier.STARTER)
    assert tenant.autonomy_level == 0 and tenant.status == "trial"          # every tenant starts observing
    assert admin.set_autonomy_level(tenant.tenant_id, 1, "admin:asmith", "trial complete").autonomy_level == 1
    with pytest.raises(AutonomyNotAllowed):
        admin.set_autonomy_level(tenant.tenant_id, 2, "admin:asmith", "want more")
    with pytest.raises(PermissionError):
        admin.set_autonomy_level(tenant.tenant_id, 0, "service:orchestrator", "the system may not promote itself")
    with pytest.raises(psycopg.errors.CheckViolation):                      # even a manual UPDATE by the owner
        with psycopg.connect(pg.database_admin_url) as conn:
            conn.execute("UPDATE tenants SET autonomy_level = 2 WHERE tenant_id = %s", (tenant.tenant_id,))
    with psycopg.connect(pg.database_admin_url, row_factory=dict_row) as conn:
        actions = [r["action"] for r in conn.execute("SELECT action FROM audit_log WHERE tenant_id = %s ORDER BY seq", (tenant.tenant_id,))]
    assert actions == ["tenant.created", "api_key.issued", "tenant.autonomy_changed"]


def test_database_refuses_untokenized_account_or_card_identifiers(db, make_tenant):
    tenant, _, _ = make_tenant()
    with pytest.raises(psycopg.errors.CheckViolation):
        with db.tenant_tx(tenant.tenant_id) as conn:
            conn.execute(_ROW, (tenant.tenant_id, "RAW", "0004410003170"))
