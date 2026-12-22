"""Data plane: resolve an API key id to a tenant runtime (tenant row, signing secret, tokenizer).

Results are cached in process for a short time so the hot path does not pay a
database round trip and a KMS unwrap on every transaction. The trade-off is that
a revoked key or a settings change takes up to `ttl_seconds` to take effect.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from services.common.db import Database
from services.common.kms import Kms, TenantKeyring
from services.common.tokenization import Tokenizer
from services.tenants.models import Tenant

_TENANT_COLUMNS = (
    "tenant_id, slug, display_name, is_demo, plan_tier, autonomy_level, status, "
    "trial_ends_at, timezone, settings, created_at"
)


@dataclass(frozen=True)
class TenantRuntime:
    tenant: Tenant
    tokenizer: Tokenizer
    tz: ZoneInfo

    @property
    def tenant_id(self) -> str:
        return str(self.tenant.tenant_id)


class TenantDirectory:
    def __init__(self, db: Database, kms: Kms, ttl_seconds: float = 60.0, negative_ttl_seconds: float = 5.0):
        self._db, self._kms = db, kms
        self._ttl, self._neg_ttl = ttl_seconds, negative_ttl_seconds
        self._cache: dict[str, tuple[float, tuple[TenantRuntime, bytes] | None]] = {}
        self._lock = threading.Lock()

    def authenticate(self, key_id: str) -> tuple[TenantRuntime, bytes] | None:
        """Return (runtime, signing_secret) for an active key, or None."""
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key_id)
            if hit and hit[0] > now:
                return hit[1]
        resolved = self._load(key_id)
        with self._lock:
            if len(self._cache) > 10_000:  # unknown key ids must not grow the cache without bound
                self._cache.clear()
            self._cache[key_id] = (now + (self._ttl if resolved else self._neg_ttl), resolved)
        return resolved

    def invalidate(self) -> None:
        with self._lock:
            self._cache.clear()

    def _load(self, key_id: str) -> tuple[TenantRuntime, bytes] | None:
        with self._db.system_tx() as conn:
            cred = conn.execute("SELECT * FROM auth_lookup_credential(%s)", (key_id,)).fetchone()
        if cred is None or cred["tenant_status"] == "suspended":
            return None
        tenant_id = str(cred["tenant_id"])
        keyring = TenantKeyring(self._kms.decrypt_data_key(bytes(cred["wrapped_data_key"]), tenant_id))
        secret = keyring.decrypt_field(bytes(cred["secret_ciphertext"]), aad=key_id)
        with self._db.tenant_tx(tenant_id) as conn:
            row = conn.execute(f"SELECT {_TENANT_COLUMNS} FROM tenants WHERE tenant_id = %s", (tenant_id,)).fetchone()
        tenant = Tenant.model_validate(row)
        return TenantRuntime(tenant, Tokenizer(keyring.tokenization_key), ZoneInfo(tenant.timezone)), secret


def load_runtime(admin_dsn: str, kms: Kms, slug_or_id: str) -> TenantRuntime:
    """Build a tenant runtime for operator tools (bulk load, replay) that do not hold an API key.
    Uses the control-plane connection; request handling always goes through TenantDirectory."""
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(admin_dsn, row_factory=dict_row) as conn:
        row = conn.execute(
            f"SELECT {_TENANT_COLUMNS}, wrapped_data_key FROM tenants WHERE slug = %s OR tenant_id::text = %s",
            (slug_or_id, slug_or_id),
        ).fetchone()
    if row is None:
        raise KeyError(f"unknown tenant {slug_or_id}")
    wrapped = bytes(row.pop("wrapped_data_key"))
    tenant = Tenant.model_validate(row)
    keyring = TenantKeyring(kms.decrypt_data_key(wrapped, str(tenant.tenant_id)))
    return TenantRuntime(tenant, Tokenizer(keyring.tokenization_key), ZoneInfo(tenant.timezone))
