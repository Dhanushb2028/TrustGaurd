"""Shared fixtures.

Integration tests run against a real Postgres and a real Redis (the ones from
docker-compose, or scripts/local_services.sh). They are skipped, not faked, when
those are unreachable: row-level security, triggers and Lua-free Redis semantics
are exactly the things a mock would get wrong.

The suite uses its own database (trustguard_test, created by
infra/postgres/init/00_roles.sql) on the same server as TG_DATABASE_URL, and Redis
database 15. One test tampers with an audit chain on purpose, and audit rows can
never be deleted, so tests must not share a database with demo or real data.
Each test creates its own tenants with random slugs.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from services.common.config import Settings
from services.common.kms import LocalKms

os.environ.setdefault("TG_KMS_MASTER_KEY_B64", LocalKms.new_master_key_b64())


def _swap_db(url: str, name: str) -> str:
    return url.rsplit("/", 1)[0] + "/" + name


@pytest.fixture(scope="session")
def settings() -> Settings:
    base = Settings()
    test_db = os.environ.get("TG_TEST_DATABASE_NAME", "trustguard_test")
    return base.model_copy(update={
        "database_url": _swap_db(base.database_url, test_db),
        "database_admin_url": _swap_db(base.database_admin_url, test_db),
        "redis_url": _swap_db(base.redis_url, "15"),
    })


@pytest.fixture(scope="session")
def kms(settings) -> LocalKms:
    return LocalKms.from_b64(settings.kms_master_key_b64)


@pytest.fixture(scope="session")
def pg(settings):
    """Applies migrations once per session; skips dependent tests if Postgres is unreachable."""
    from services.common.migrate import apply_migrations
    try:
        psycopg.connect(settings.database_admin_url, connect_timeout=3).close()
    except psycopg.OperationalError as exc:
        pytest.skip(f"Postgres not reachable: {exc}")
    apply_migrations(settings.database_admin_url, settings.migrations_path)
    return settings


@pytest.fixture(scope="session")
def redis_client(settings):
    from services.features.backends import make_redis
    client = make_redis(settings.redis_url)
    try:
        client.ping()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Redis not reachable: {exc}")
    return client


@pytest.fixture(scope="session")
def db(pg):
    from services.common.db import Database
    d = Database(pg.database_url, 1, 4)
    d.open()
    yield d
    d.close()


@pytest.fixture(scope="session")
def admin(pg, kms):
    from services.tenants.admin import TenantAdmin
    return TenantAdmin(pg.database_admin_url, kms)


@pytest.fixture
def make_tenant(admin):
    from services.tenants.models import PlanTier, TenantSettings

    def _make(plan: PlanTier = PlanTier.PRO, **settings_kw):
        slug = "t-" + uuid.uuid4().hex[:12]
        tenant = admin.create_tenant(slug, f"Test {slug} (DEMO)", plan, is_demo=True,
                                     settings=TenantSettings(**settings_kw))
        key_id, secret = admin.issue_api_key(tenant.tenant_id, "test")
        return tenant, key_id, secret
    return _make


def txn(**overrides) -> dict:
    """A valid canonical transaction; tests override what they care about."""
    base = {
        "transaction_id": "T-" + uuid.uuid4().hex[:16],
        "member_id": "M0001",
        "account_id": "0004410003170",
        "card_id": "4111111111111111",  # a well-known Luhn-valid test number, never a real card
        "timestamp": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
        "amount": "42.50",
        "currency": "USD",
        "transaction_type": "card_not_present",
        "channel": "online",
        "merchant_id": "MER1",
        "merchant_name": "Example Online Store",
        "mcc": "5999",
        "merchant_country": "US",
        "device_id": "DEV-1",
        "auth_method": "password",
    }
    base.update(overrides)
    return base
