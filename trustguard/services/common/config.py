"""Runtime configuration, read from TG_* environment variables (or a .env file).

Every tunable that differs between local, demo and production lives here so that
nothing in the code base hardcodes a hostname, key or limit.
"""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TG_", env_file=".env", extra="ignore")

    env: str = "local"

    # Data plane: the ingestion service connects as a role that is subject to
    # row-level security. Control plane (migrations, tenant provisioning) uses
    # the owner role. Keeping the two DSNs separate means a bug or injection in
    # the request path cannot reach across tenants.
    database_url: str = "postgresql://trustguard_app:trustguard_app@localhost:5432/trustguard"
    database_admin_url: str = "postgresql://trustguard_owner:trustguard_owner@localhost:5432/trustguard"
    db_pool_min: int = 2
    db_pool_max: int = 16

    redis_url: str = "redis://localhost:6379/0"

    # Base64 of a 32-byte key. LocalKms wraps per-tenant data keys with it.
    # In production this setting is unused: swap LocalKms for a cloud KMS client.
    kms_master_key_b64: str = ""

    # Request signing: how far a client clock may drift before we reject (replay guard).
    hmac_tolerance_seconds: int = 300
    idempotency_ttl_seconds: int = 86_400
    max_realtime_body_bytes: int = 64 * 1024
    max_batch_body_bytes: int = 100 * 1024 * 1024

    # Online behavioural state for a member who goes quiet is dropped after this long.
    feature_state_ttl_days: int = 180
    offline_store_path: str = "var/offline"
    migrations_path: str = "infra/postgres/migrations"

    # Tier 3: rule generation, done entirely inside TrustGuard.
    #   inhouse  TrustGuard Rule Intelligence (default)
    #   mock     the baseline single-pass rule miner (fast; tests and comparison)
    rule_generator_mode: str = "inhouse"

    # Tier 2: second opinions. Default: each institution's own approved Sentinel model.
    small_lm_mode: str = "sentinel"            # sentinel (own model per institution) | ollama | openai_compatible
    small_lm_endpoint: str = "http://localhost:11434"
    small_lm_model: str = "llama3.1:8b-instruct-q4_K_M"
    small_lm_timeout_ms: int = 300

    # Console
    console_session_secret: str = ""           # HMAC key for console session tokens
    console_session_hours: int = 10
    console_origin: str = "http://127.0.0.1:5173"


@lru_cache
def get_settings() -> Settings:
    return Settings()
