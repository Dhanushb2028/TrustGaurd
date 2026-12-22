-- TrustGuard AI, Phase 1 foundations.
-- Tenant model, canonical transaction store, member events, and the append-only
-- hash-chained audit log, all behind row-level security.
--
-- Two roles (created by infra/postgres/init/00_roles.sql):
--   trustguard_owner  owns every object; used only for migrations and tenant
--                     provisioning (the control plane).
--   trustguard_app    the data-plane login used by the services. It owns nothing
--                     and has no BYPASSRLS, so every policy below binds it.

-- ---------------------------------------------------------------------------
-- Tenant context
-- ---------------------------------------------------------------------------
-- The services set app.tenant_id with SET LOCAL at the start of each transaction.
-- Unset or empty yields NULL, and "tenant_id = NULL" is never true: fail closed.
CREATE FUNCTION app_current_tenant() RETURNS uuid
LANGUAGE sql STABLE
AS $$ SELECT nullif(current_setting('app.tenant_id', true), '')::uuid $$;

-- ---------------------------------------------------------------------------
-- Tenants
-- ---------------------------------------------------------------------------
CREATE TABLE tenants (
    tenant_id        UUID PRIMARY KEY,
    slug             TEXT NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9][a-z0-9-]{1,62}$'),
    display_name     TEXT NOT NULL,
    is_demo          BOOLEAN NOT NULL DEFAULT false,
    plan_tier        TEXT NOT NULL CHECK (plan_tier IN ('starter', 'growth', 'pro')),
    autonomy_level   SMALLINT NOT NULL DEFAULT 0 CHECK (autonomy_level BETWEEN 0 AND 3),
    status           TEXT NOT NULL DEFAULT 'trial' CHECK (status IN ('trial', 'active', 'suspended')),
    trial_ends_at    TIMESTAMPTZ,
    timezone         TEXT NOT NULL DEFAULT 'America/New_York',
    settings         JSONB NOT NULL DEFAULT '{}'::jsonb,
    wrapped_data_key BYTEA NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- The plan caps how much autonomy an institution can switch on:
    -- Starter: Levels 0 to 1, Growth: 0 to 2, Pro: all levels.
    -- Enforced here so no code path, admin tool or manual UPDATE can exceed it.
    CONSTRAINT autonomy_within_plan CHECK (
        autonomy_level <= CASE plan_tier WHEN 'starter' THEN 1 WHEN 'growth' THEN 2 ELSE 3 END
    )
);

-- API credentials for HMAC request signing. The secret is stored encrypted under
-- the tenant's own data key (it must be recoverable to verify signatures).
CREATE TABLE api_credentials (
    key_id            TEXT PRIMARY KEY CHECK (key_id ~ '^tgk_[a-f0-9]{24}$'),
    tenant_id         UUID NOT NULL REFERENCES tenants (tenant_id),
    label             TEXT NOT NULL,
    secret_ciphertext BYTEA NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at        TIMESTAMPTZ
);
CREATE INDEX api_credentials_tenant ON api_credentials (tenant_id);

-- Authentication happens before a tenant context exists, so the data-plane role
-- cannot read api_credentials at all. This function is the single, narrow door:
-- one key id in, one credential out.
CREATE FUNCTION auth_lookup_credential(p_key_id text)
RETURNS TABLE (tenant_id uuid, secret_ciphertext bytea, wrapped_data_key bytea, tenant_status text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public
AS $$
    SELECT c.tenant_id, c.secret_ciphertext, t.wrapped_data_key, t.status
    FROM api_credentials c
    JOIN tenants t ON t.tenant_id = c.tenant_id
    WHERE c.key_id = p_key_id AND c.revoked_at IS NULL
$$;

-- ---------------------------------------------------------------------------
-- Canonical transactions (build prompt section 3.2)
-- ---------------------------------------------------------------------------
CREATE TABLE transactions (
    tenant_id          UUID NOT NULL REFERENCES tenants (tenant_id),
    transaction_id     TEXT NOT NULL,
    member_id          TEXT NOT NULL,
    account_id         TEXT NOT NULL,
    card_id            TEXT,
    ts                 TIMESTAMPTZ NOT NULL,
    amount             NUMERIC(14, 2) NOT NULL CHECK (amount > 0),
    currency           CHAR(3) NOT NULL,
    transaction_type   TEXT NOT NULL CHECK (transaction_type IN (
                           'card_present', 'card_not_present', 'ach', 'wire', 'p2p',
                           'atm', 'check_deposit', 'bill_pay')),
    direction          TEXT NOT NULL CHECK (direction IN ('debit', 'credit')),
    merchant_id        TEXT,
    merchant_name      TEXT,
    mcc                CHAR(4),
    merchant_country   CHAR(2),
    merchant_city      TEXT,
    channel            TEXT NOT NULL CHECK (channel IN ('pos', 'online', 'mobile_app', 'branch', 'atm', 'phone')),
    device_id          TEXT,
    device_fingerprint TEXT,
    ip_address         INET,
    user_agent         TEXT,
    geo_lat            DOUBLE PRECISION,
    geo_lon            DOUBLE PRECISION,
    is_new_payee       BOOLEAN,
    payee_account_hash TEXT,
    auth_method        TEXT CHECK (auth_method IN ('chip', 'swipe', 'contactless', 'password', 'biometric', 'otp')),
    label              TEXT NOT NULL DEFAULT 'unknown' CHECK (label IN ('fraud', 'legit', 'unknown')),
    label_source       TEXT CHECK (label_source IN ('analyst', 'member_confirmation', 'chargeback', 'auto')),
    label_ts           TIMESTAMPTZ,
    source             TEXT NOT NULL,
    ingested_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, transaction_id),
    -- Last line of defense for "never store a raw PAN or account number": the
    -- tokenizer always emits prefixed tokens, so anything else here is a bug and
    -- the database refuses the row.
    CONSTRAINT account_id_is_token CHECK (account_id ~ '^acct_[a-f0-9]{32}$'),
    CONSTRAINT card_id_is_token CHECK (card_id IS NULL OR card_id ~ '^card_[a-f0-9]{32}$'),
    CONSTRAINT payee_is_token CHECK (payee_account_hash IS NULL OR payee_account_hash ~ '^payee_[a-f0-9]{32}$')
);
CREATE INDEX transactions_tenant_ts ON transactions (tenant_id, ts);
CREATE INDEX transactions_member_ts ON transactions (tenant_id, member_id, ts);

-- The exact feature vector used when a transaction was processed in real time.
-- Stored so that any later decision can be explained and reproduced from what
-- the system knew at that moment, not from what it knows today.
CREATE TABLE transaction_features (
    tenant_id       UUID NOT NULL,
    transaction_id  TEXT NOT NULL,
    feature_version TEXT NOT NULL,
    features        JSONB NOT NULL,
    computed_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, transaction_id),
    FOREIGN KEY (tenant_id, transaction_id) REFERENCES transactions (tenant_id, transaction_id)
);

CREATE TABLE member_events (
    tenant_id   UUID NOT NULL REFERENCES tenants (tenant_id),
    event_id    TEXT NOT NULL,
    member_id   TEXT NOT NULL,
    ts          TIMESTAMPTZ NOT NULL,
    event_type  TEXT NOT NULL CHECK (event_type IN (
                    'account_opened', 'email_changed', 'phone_changed', 'address_changed', 'password_reset')),
    home_lat    DOUBLE PRECISION,
    home_lon    DOUBLE PRECISION,
    source      TEXT NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, event_id)
);
CREATE INDEX member_events_tenant_ts ON member_events (tenant_id, ts);

CREATE TABLE ingest_batches (
    tenant_id    UUID NOT NULL REFERENCES tenants (tenant_id),
    batch_id     UUID NOT NULL,
    source       TEXT NOT NULL,
    mode         TEXT NOT NULL CHECK (mode IN ('historical', 'feed')),
    content_sha256 TEXT NOT NULL,
    received     INTEGER NOT NULL DEFAULT 0,
    accepted     INTEGER NOT NULL DEFAULT 0,
    duplicates   INTEGER NOT NULL DEFAULT 0,
    rejected     INTEGER NOT NULL DEFAULT 0,
    started_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, batch_id)
);

-- ---------------------------------------------------------------------------
-- Audit log: append-only and hash-chained per tenant
-- ---------------------------------------------------------------------------
-- Each entry's hash covers its own content plus the previous entry's hash, so
-- editing, deleting or reordering any entry breaks every hash after it.
-- The chain is built by a trigger, not by application code: a service cannot
-- insert an unchained entry even if it tries.
CREATE TABLE audit_chain_head (
    tenant_id  UUID PRIMARY KEY REFERENCES tenants (tenant_id),
    last_seq   BIGINT NOT NULL,
    last_hash  TEXT NOT NULL,
    last_ts_us BIGINT NOT NULL
);

CREATE TABLE audit_log (
    tenant_id   UUID NOT NULL REFERENCES tenants (tenant_id),
    seq         BIGINT NOT NULL,
    ts_us       BIGINT NOT NULL,              -- microseconds since epoch, assigned by the database
    actor       TEXT NOT NULL,                -- e.g. service:ingestion, analyst:jdoe, admin:asmith
    action      TEXT NOT NULL,                -- e.g. transaction.ingested, tenant.autonomy_changed
    entity_type TEXT NOT NULL,
    entity_id   TEXT NOT NULL,
    payload     TEXT NOT NULL,                -- canonical JSON (sorted keys, compact), hashed byte for byte
    prev_hash   TEXT NOT NULL CHECK (length(prev_hash) = 64),
    entry_hash  TEXT NOT NULL CHECK (length(entry_hash) = 64),
    PRIMARY KEY (tenant_id, seq)
);
CREATE INDEX audit_log_entity ON audit_log (tenant_id, entity_type, entity_id);

-- Length-prefixed fields make the hashed material unambiguous: no choice of
-- field values can make two different entries serialize to the same string.
CREATE FUNCTION audit_field(v text) RETURNS text
LANGUAGE sql IMMUTABLE
AS $$ SELECT char_length(v)::text || ':' || v $$;

CREATE FUNCTION audit_entry_hash(
    p_prev_hash text, p_tenant_id uuid, p_seq bigint, p_ts_us bigint,
    p_actor text, p_action text, p_entity_type text, p_entity_id text, p_payload text
) RETURNS text
LANGUAGE sql IMMUTABLE
AS $$
    SELECT encode(sha256(convert_to(
        audit_field(p_prev_hash) || audit_field(p_tenant_id::text) || audit_field(p_seq::text) ||
        audit_field(p_ts_us::text) || audit_field(p_actor) || audit_field(p_action) ||
        audit_field(p_entity_type) || audit_field(p_entity_id) || audit_field(p_payload),
        'UTF8')), 'hex')
$$;

CREATE FUNCTION audit_log_before_insert() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public
AS $$
DECLARE
    head audit_chain_head%ROWTYPE;
BEGIN
    PERFORM NEW.payload::jsonb;  -- raises if the payload is not valid JSON

    INSERT INTO audit_chain_head (tenant_id, last_seq, last_hash, last_ts_us)
    VALUES (NEW.tenant_id, 0, repeat('0', 64), 0)
    ON CONFLICT (tenant_id) DO NOTHING;

    -- Row lock: appends for one tenant are serialized, so sequence numbers are
    -- gapless and every entry links to exactly one predecessor.
    SELECT * INTO head FROM audit_chain_head WHERE tenant_id = NEW.tenant_id FOR UPDATE;

    NEW.seq := head.last_seq + 1;
    -- Never let the recorded time run backwards, even if the server clock is stepped.
    NEW.ts_us := GREATEST((extract(epoch FROM clock_timestamp()) * 1000000)::bigint, head.last_ts_us);
    NEW.prev_hash := head.last_hash;
    NEW.entry_hash := audit_entry_hash(
        NEW.prev_hash, NEW.tenant_id, NEW.seq, NEW.ts_us,
        NEW.actor, NEW.action, NEW.entity_type, NEW.entity_id, NEW.payload);

    UPDATE audit_chain_head
    SET last_seq = NEW.seq, last_hash = NEW.entry_hash, last_ts_us = NEW.ts_us
    WHERE tenant_id = NEW.tenant_id;
    RETURN NEW;
END
$$;

CREATE TRIGGER audit_log_chain BEFORE INSERT ON audit_log
FOR EACH ROW EXECUTE FUNCTION audit_log_before_insert();

CREATE FUNCTION audit_log_immutable() RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only: % is not permitted', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END
$$;

CREATE TRIGGER audit_log_no_update_delete BEFORE UPDATE OR DELETE ON audit_log
FOR EACH ROW EXECUTE FUNCTION audit_log_immutable();
CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON audit_log
FOR EACH STATEMENT EXECUTE FUNCTION audit_log_immutable();

-- ---------------------------------------------------------------------------
-- Row-level security: one policy per tenant-scoped table
-- ---------------------------------------------------------------------------
DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'tenants', 'api_credentials', 'transactions', 'transaction_features',
        'member_events', 'ingest_batches', 'audit_log', 'audit_chain_head'
    ] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I USING (tenant_id = app_current_tenant()) '
            'WITH CHECK (tenant_id = app_current_tenant())', t);
    END LOOP;
END
$$;

-- ---------------------------------------------------------------------------
-- Least-privilege grants for the data-plane role
-- ---------------------------------------------------------------------------
REVOKE ALL ON FUNCTION auth_lookup_credential(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION auth_lookup_credential(text) TO trustguard_app;

GRANT SELECT ON tenants, audit_chain_head TO trustguard_app;
GRANT SELECT, INSERT ON transactions, transaction_features, member_events, audit_log TO trustguard_app;
GRANT SELECT, INSERT, UPDATE ON ingest_batches TO trustguard_app;
-- Labels arrive after the fact (analyst review, chargebacks); nothing else on a
-- stored transaction may change.
GRANT UPDATE (label, label_source, label_ts) ON transactions TO trustguard_app;
-- Deliberately absent: any grant on api_credentials, any UPDATE or DELETE on
-- audit_log, any write on tenants or audit_chain_head.
