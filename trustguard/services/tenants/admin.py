"""Control plane: tenant provisioning, API credentials, autonomy level changes.

Runs on the owner connection (TG_DATABASE_ADMIN_URL), never inside a request to
the ingestion API. Every operation writes an audit entry in the same transaction
as the change, so there is no window in which a change exists without its record.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from services.audit.log import AuditEvent, PostgresAuditLog
from services.common.kms import Kms, TenantKeyring
from services.tenants.models import (
    PLAN_LIMITS,
    TRIAL_DAYS,
    AutonomyNotAllowed,
    PlanTier,
    Tenant,
    TenantSettings,
)

_TENANT_COLUMNS = (
    "tenant_id, slug, display_name, is_demo, plan_tier, autonomy_level, status, "
    "trial_ends_at, timezone, settings, created_at"
)


class TenantAdmin:
    def __init__(self, admin_dsn: str, kms: Kms):
        self._dsn = admin_dsn
        self._kms = kms

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(self._dsn, row_factory=dict_row)

    def create_tenant(
        self,
        slug: str,
        display_name: str,
        plan_tier: PlanTier = PlanTier.STARTER,
        timezone_name: str = "America/New_York",
        is_demo: bool = False,
        settings: TenantSettings | None = None,
        actor: str = "admin:provisioning",
    ) -> Tenant:
        ZoneInfo(timezone_name)  # reject unknown zones before anything is written
        tenant_id = uuid4()
        # A fresh data key per tenant, bound to the tenant id. Only the wrapped form is stored.
        _, wrapped = self._kms.generate_data_key(str(tenant_id))
        settings = settings or TenantSettings()
        # New tenants start in the 60-day trial at autonomy Level 0 (observe only),
        # running alongside the institution's existing process.
        trial_ends = datetime.now(timezone.utc) + timedelta(days=TRIAL_DAYS)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO tenants (tenant_id, slug, display_name, is_demo, plan_tier, autonomy_level, "
                "status, trial_ends_at, timezone, settings, wrapped_data_key) "
                "VALUES (%s, %s, %s, %s, %s, 0, 'trial', %s, %s, %s, %s)",
                (tenant_id, slug, display_name, is_demo, plan_tier.value, trial_ends, timezone_name,
                 Jsonb(settings.model_dump()), wrapped),
            )
            PostgresAuditLog.append(conn, tenant_id, AuditEvent(
                actor=actor, action="tenant.created", entity_type="tenant", entity_id=str(tenant_id),
                payload={"slug": slug, "plan_tier": plan_tier.value, "is_demo": is_demo,
                         "autonomy_level": 0, "trial_days": TRIAL_DAYS},
            ))
        return self.get_tenant(tenant_id)

    def get_tenant(self, tenant_id: UUID | str) -> Tenant:
        with self._connect() as conn:
            row = conn.execute(f"SELECT {_TENANT_COLUMNS} FROM tenants WHERE tenant_id = %s", (str(tenant_id),)).fetchone()
        if row is None:
            raise KeyError(f"unknown tenant {tenant_id}")
        return Tenant.model_validate(row)

    def get_tenant_by_slug(self, slug: str) -> Tenant | None:
        with self._connect() as conn:
            row = conn.execute(f"SELECT {_TENANT_COLUMNS} FROM tenants WHERE slug = %s", (slug,)).fetchone()
        return Tenant.model_validate(row) if row else None

    def list_tenants(self) -> list[Tenant]:
        with self._connect() as conn:
            rows = conn.execute(f"SELECT {_TENANT_COLUMNS} FROM tenants ORDER BY created_at").fetchall()
        return [Tenant.model_validate(r) for r in rows]

    def issue_api_key(self, tenant_id: UUID | str, label: str, actor: str = "admin:provisioning") -> tuple[str, str]:
        """Create an HMAC signing credential. The secret is returned once and never shown again."""
        key_id = "tgk_" + secrets.token_hex(12)
        secret = secrets.token_urlsafe(32)
        with self._connect() as conn:
            row = conn.execute("SELECT wrapped_data_key FROM tenants WHERE tenant_id = %s", (str(tenant_id),)).fetchone()
            if row is None:
                raise KeyError(f"unknown tenant {tenant_id}")
            keyring = TenantKeyring(self._kms.decrypt_data_key(bytes(row["wrapped_data_key"]), str(tenant_id)))
            conn.execute(
                "INSERT INTO api_credentials (key_id, tenant_id, label, secret_ciphertext) VALUES (%s, %s, %s, %s)",
                (key_id, str(tenant_id), label, keyring.encrypt_field(secret.encode(), aad=key_id)),
            )
            PostgresAuditLog.append(conn, tenant_id, AuditEvent(
                actor=actor, action="api_key.issued", entity_type="api_credential", entity_id=key_id,
                payload={"label": label},
            ))
        return key_id, secret

    def revoke_api_key(self, key_id: str, actor: str) -> None:
        with self._connect() as conn:
            row = conn.execute(
                "UPDATE api_credentials SET revoked_at = now() WHERE key_id = %s AND revoked_at IS NULL "
                "RETURNING tenant_id", (key_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown or already revoked key {key_id}")
            PostgresAuditLog.append(conn, row["tenant_id"], AuditEvent(
                actor=actor, action="api_key.revoked", entity_type="api_credential", entity_id=key_id, payload={},
            ))

    def set_autonomy_level(self, tenant_id: UUID | str, level: int, actor: str, reason: str) -> Tenant:
        """Change how much TrustGuard may do on its own (build prompt section 9).

        Only a human tenant admin may raise or set the level; the actor and their stated
        reason are recorded. The one exception is the graduation monitor, which may only
        step the level DOWN when measured performance falls below target (section 9).
        The plan tier caps the level here and again in the database.
        """
        system_downgrade = actor == "service:graduation"
        if not actor.startswith("admin:") and not system_downgrade:
            raise PermissionError("autonomy level can only be changed by a tenant admin")
        if not reason.strip():
            raise ValueError("a reason is required to change the autonomy level")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT plan_tier, autonomy_level FROM tenants WHERE tenant_id = %s FOR UPDATE", (str(tenant_id),)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown tenant {tenant_id}")
            if system_downgrade and level >= row["autonomy_level"]:
                raise PermissionError("the graduation monitor can only lower the autonomy level")
            cap = PLAN_LIMITS[PlanTier(row["plan_tier"])].max_autonomy_level
            if not 0 <= level <= cap:
                raise AutonomyNotAllowed(
                    f"autonomy level {level} is not available on the {row['plan_tier']} plan (maximum {cap})"
                )
            conn.execute("UPDATE tenants SET autonomy_level = %s WHERE tenant_id = %s", (level, str(tenant_id)))
            PostgresAuditLog.append(conn, tenant_id, AuditEvent(
                actor=actor, action="tenant.autonomy_changed", entity_type="tenant", entity_id=str(tenant_id),
                payload={"from": row["autonomy_level"], "to": level, "reason": reason},
            ))
        return self.get_tenant(tenant_id)
