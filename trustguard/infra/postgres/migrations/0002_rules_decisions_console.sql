-- TrustGuard AI, migration 0002: rule registry with enforced approval, rule generation
-- runs, decisions, cases, holds, member outreach, autonomous actions, console users.
--
-- The central guarantee of the product lives here, in the database, where no code
-- path can skip it:
--
--     A rule version can be active (or in shadow mode) only if it points at an
--     approval record for exactly that rule and version, made by an active user
--     whose role may approve rules (senior_analyst or admin). An approval to run in
--     shadow mode cannot be used to go active.
--
-- The service checks the same thing first (services/rule_engine/registry.py) and a
-- test proves both layers refuse (tests/integration/test_rules_db.py).

-- ---------------------------------------------------------------------------
-- Console users and roles (RBAC)
-- ---------------------------------------------------------------------------
CREATE TABLE users (
    tenant_id     UUID NOT NULL REFERENCES tenants (tenant_id),
    user_id       UUID NOT NULL,
    email         TEXT NOT NULL CHECK (email = lower(email) AND email ~ '^[^@\s]+@[^@\s]+$'),
    display_name  TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('analyst', 'senior_analyst', 'admin', 'auditor', 'trustguard_support')),
    password_hash TEXT NOT NULL,
    mfa_enabled   BOOLEAN NOT NULL DEFAULT false,
    active        BOOLEAN NOT NULL DEFAULT true,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at TIMESTAMPTZ,
    -- Break-glass support access is time-limited by construction.
    access_expires_at TIMESTAMPTZ,
    CONSTRAINT support_access_expires CHECK (role <> 'trustguard_support' OR access_expires_at IS NOT NULL),
    PRIMARY KEY (tenant_id, user_id),
    UNIQUE (tenant_id, email)
);

-- Login happens before a tenant context exists; same narrow-door pattern as API keys.
CREATE FUNCTION auth_lookup_user(p_tenant_slug text, p_email text)
RETURNS TABLE (tenant_id uuid, user_id uuid, role text, display_name text, password_hash text,
               active boolean, access_expires_at timestamptz, tenant_status text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public
AS $$
    SELECT u.tenant_id, u.user_id, u.role, u.display_name, u.password_hash, u.active,
           u.access_expires_at, t.status
    FROM users u JOIN tenants t ON t.tenant_id = u.tenant_id
    WHERE t.slug = p_tenant_slug AND u.email = lower(p_email)
$$;

CREATE FUNCTION list_login_tenants()
RETURNS TABLE (slug text, display_name text, is_demo boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public
AS $$ SELECT slug, display_name, is_demo FROM tenants WHERE is_demo ORDER BY display_name $$;

-- ---------------------------------------------------------------------------
-- Rule registry
-- ---------------------------------------------------------------------------
CREATE TABLE rules (
    tenant_id  UUID NOT NULL REFERENCES tenants (tenant_id),
    rule_id    TEXT NOT NULL CHECK (rule_id ~ '^R-[0-9]{4,6}$'),
    name       TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, rule_id)
);

-- One row per proposed change, AI-generated or written by a person.
CREATE TABLE generation_runs (
    tenant_id      UUID NOT NULL REFERENCES tenants (tenant_id),
    run_id         UUID NOT NULL,
    kind           TEXT NOT NULL CHECK (kind IN ('onboarding', 'update')),
    trigger        TEXT NOT NULL,
    generator      TEXT NOT NULL CHECK (generator IN ('claude', 'mock')),
    model          TEXT,
    prompt_version TEXT NOT NULL,
    prompt         TEXT,               -- the exact text sent (data profile only, never raw PII)
    response       TEXT,
    input_tokens   INTEGER NOT NULL DEFAULT 0,
    output_tokens  INTEGER NOT NULL DEFAULT 0,
    cost_usd       NUMERIC(12, 6) NOT NULL DEFAULT 0,
    attempts       INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed')),
    error          TEXT,
    summary        JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at    TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, run_id)
);

CREATE TABLE rule_proposals (
    tenant_id     UUID NOT NULL REFERENCES tenants (tenant_id),
    proposal_id   UUID NOT NULL,
    run_id        UUID,
    kind          TEXT NOT NULL CHECK (kind IN ('new', 'modify', 'retire')),
    rule_id       TEXT NOT NULL,
    base_version  INTEGER,             -- the live version a modify/retire was computed against
    definition    JSONB,               -- proposed rule (null for retire)
    rationale     TEXT NOT NULL,
    expected      JSONB NOT NULL DEFAULT '{}'::jsonb,   -- what the generator claimed
    backtest      JSONB NOT NULL DEFAULT '{}'::jsonb,   -- what we measured: {before, after, window}
    samples       JSONB NOT NULL DEFAULT '{}'::jsonb,   -- {caught: [...], false_positives: [...]}
    lint          JSONB NOT NULL DEFAULT '[]'::jsonb,
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'approved', 'shadow', 'rejected', 'superseded')),
    created_by    TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    reviewed_by   UUID,
    reviewed_at   TIMESTAMPTZ,
    review_reason TEXT,
    PRIMARY KEY (tenant_id, proposal_id),
    FOREIGN KEY (tenant_id, run_id) REFERENCES generation_runs (tenant_id, run_id),
    CONSTRAINT reject_needs_reason CHECK (status <> 'rejected' OR length(coalesce(review_reason, '')) >= 3),
    CONSTRAINT retire_has_no_definition CHECK ((kind = 'retire') = (definition IS NULL))
);
CREATE INDEX rule_proposals_status ON rule_proposals (tenant_id, status, created_at);

CREATE TABLE rule_approvals (
    tenant_id     UUID NOT NULL REFERENCES tenants (tenant_id),
    approval_id   UUID NOT NULL,
    proposal_id   UUID,
    rule_id       TEXT NOT NULL,
    version       INTEGER NOT NULL,
    decision      TEXT NOT NULL CHECK (decision IN ('activate', 'shadow', 'retire', 'rollback')),
    approved_by   UUID NOT NULL,
    approver_role TEXT NOT NULL,
    approved_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    note          TEXT,
    PRIMARY KEY (tenant_id, approval_id),
    UNIQUE (tenant_id, approval_id, rule_id, version),
    FOREIGN KEY (tenant_id, approved_by) REFERENCES users (tenant_id, user_id),
    FOREIGN KEY (tenant_id, proposal_id) REFERENCES rule_proposals (tenant_id, proposal_id)
);

CREATE FUNCTION rule_approvals_check() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public
AS $$
DECLARE
    u users%ROWTYPE;
BEGIN
    SELECT * INTO u FROM users WHERE tenant_id = NEW.tenant_id AND user_id = NEW.approved_by;
    IF NOT FOUND OR NOT u.active THEN
        RAISE EXCEPTION 'rule approval refused: approver is not an active user of this institution'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF u.role NOT IN ('senior_analyst', 'admin') THEN
        RAISE EXCEPTION 'rule approval refused: role % may not approve rules', u.role
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.approver_role := u.role;   -- recorded from the database, not trusted from the caller
    NEW.approved_at := now();
    RETURN NEW;
END
$$;
CREATE TRIGGER rule_approvals_check BEFORE INSERT ON rule_approvals
FOR EACH ROW EXECUTE FUNCTION rule_approvals_check();

CREATE TABLE rule_versions (
    tenant_id   UUID NOT NULL,
    rule_id     TEXT NOT NULL,
    version     INTEGER NOT NULL CHECK (version >= 1),
    definition  JSONB NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('draft', 'pending_approval', 'active', 'shadow', 'retired')),
    proposal_id UUID,
    approval_id UUID,
    backtest    JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_by  TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    activated_at TIMESTAMPTZ,
    retired_at  TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, rule_id, version),
    FOREIGN KEY (tenant_id, rule_id) REFERENCES rules (tenant_id, rule_id),
    -- Layer 1: a live version must name an approval ...
    CONSTRAINT live_needs_approval CHECK (status NOT IN ('active', 'shadow') OR approval_id IS NOT NULL),
    -- ... and that approval must be for exactly this rule and version.
    CONSTRAINT approval_matches_version
        FOREIGN KEY (tenant_id, approval_id, rule_id, version)
        REFERENCES rule_approvals (tenant_id, approval_id, rule_id, version)
);
-- At most one live (active or shadow) version per rule.
CREATE UNIQUE INDEX rule_versions_one_live ON rule_versions (tenant_id, rule_id) WHERE status IN ('active', 'shadow');

-- Layer 2: a shadow approval cannot be used to go active.
CREATE FUNCTION rule_versions_check() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public
AS $$
DECLARE
    d text;
BEGIN
    IF NEW.status IN ('active', 'shadow') THEN
        SELECT decision INTO d FROM rule_approvals
        WHERE tenant_id = NEW.tenant_id AND approval_id = NEW.approval_id
          AND rule_id = NEW.rule_id AND version = NEW.version;
        IF d IS NULL THEN
            RAISE EXCEPTION 'rule % v% cannot go live without an approval record', NEW.rule_id, NEW.version
                USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.status = 'active' AND d NOT IN ('activate', 'rollback') THEN
            RAISE EXCEPTION 'rule % v%: a % approval does not allow activation', NEW.rule_id, NEW.version, d
                USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.status = 'active' AND (TG_OP = 'INSERT' OR OLD.status IS DISTINCT FROM 'active') THEN
            NEW.activated_at := now();
        END IF;
    END IF;
    IF TG_OP = 'UPDATE' AND NEW.definition IS DISTINCT FROM OLD.definition THEN
        RAISE EXCEPTION 'rule versions are immutable: create a new version instead'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.status = 'retired' AND NEW.retired_at IS NULL THEN
        NEW.retired_at := now();
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER rule_versions_check BEFORE INSERT OR UPDATE ON rule_versions
FOR EACH ROW EXECUTE FUNCTION rule_versions_check();

-- Rule-set version counter: every change to what is live bumps it, and the scoring
-- path reloads when it moves (hot reload without a restart).
CREATE TABLE rule_set_head (
    tenant_id  UUID PRIMARY KEY REFERENCES tenants (tenant_id),
    version    BIGINT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE FUNCTION rule_set_bump() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public
AS $$
BEGIN
    INSERT INTO rule_set_head (tenant_id, version) VALUES (NEW.tenant_id, 1)
    ON CONFLICT (tenant_id) DO UPDATE SET version = rule_set_head.version + 1, updated_at = now();
    RETURN NULL;
END
$$;
CREATE TRIGGER rule_versions_bump AFTER INSERT OR UPDATE OF status ON rule_versions
FOR EACH ROW EXECUTE FUNCTION rule_set_bump();

-- ---------------------------------------------------------------------------
-- Decisions, cases, holds, outreach, autonomous actions
-- ---------------------------------------------------------------------------
CREATE TABLE decisions (
    tenant_id        UUID NOT NULL,
    transaction_id   TEXT NOT NULL,
    decided_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    txn_ts           TIMESTAMPTZ NOT NULL,
    member_id        TEXT NOT NULL,
    amount           NUMERIC(14, 2) NOT NULL,
    score            SMALLINT NOT NULL CHECK (score BETWEEN 0 AND 100),
    band             TEXT NOT NULL CHECK (band IN ('approve', 'uncertain', 'suspicious', 'critical')),
    action           TEXT NOT NULL CHECK (action IN ('approve', 'approve_logged', 'flag', 'flag_urgent', 'hold')),
    policy_row       TEXT NOT NULL,
    fired            JSONB NOT NULL DEFAULT '[]'::jsonb,
    shadow_fired     JSONB NOT NULL DEFAULT '[]'::jsonb,
    lm               JSONB,
    explanation      JSONB NOT NULL,
    autonomy_level   SMALLINT NOT NULL,
    rule_set_version BIGINT NOT NULL,
    lm_model         TEXT,
    latency_ms       JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (tenant_id, transaction_id),
    FOREIGN KEY (tenant_id, transaction_id) REFERENCES transactions (tenant_id, transaction_id)
);
CREATE INDEX decisions_tenant_time ON decisions (tenant_id, txn_ts);
CREATE INDEX decisions_tenant_action ON decisions (tenant_id, action, txn_ts);

CREATE TABLE cases (
    tenant_id      UUID NOT NULL,
    case_id        UUID NOT NULL,
    transaction_id TEXT NOT NULL,
    member_id      TEXT NOT NULL,
    severity       TEXT NOT NULL CHECK (severity IN ('low', 'medium', 'high', 'critical')),
    priority       TEXT NOT NULL CHECK (priority IN ('normal', 'urgent')),
    status         TEXT NOT NULL CHECK (status IN ('open', 'in_review', 'awaiting_member', 'escalated', 'closed')),
    resolution     TEXT CHECK (resolution IN ('fraud', 'legit')),
    origin         TEXT NOT NULL CHECK (origin IN ('rules', 'autonomous_hold', 'member_said_no', 'member_no_reply', 'qc_sample')),
    summary        TEXT NOT NULL,
    assigned_to    UUID,
    opened_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    sla_due_at     TIMESTAMPTZ NOT NULL,
    closed_at      TIMESTAMPTZ,
    closed_by      UUID,
    PRIMARY KEY (tenant_id, case_id),
    UNIQUE (tenant_id, transaction_id),
    FOREIGN KEY (tenant_id, transaction_id) REFERENCES transactions (tenant_id, transaction_id),
    CONSTRAINT closed_has_resolution CHECK ((status = 'closed') = (resolution IS NOT NULL))
);
CREATE INDEX cases_queue ON cases (tenant_id, status, opened_at);

-- A case groups a member's related alerts: one case, one member message, one analyst
-- decision, however many transactions a burst (card testing, a takeover cash-out) produced.
CREATE TABLE case_transactions (
    tenant_id      UUID NOT NULL,
    case_id        UUID NOT NULL,
    transaction_id TEXT NOT NULL,
    role           TEXT NOT NULL CHECK (role IN ('primary', 'related')),
    added_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, transaction_id),
    FOREIGN KEY (tenant_id, case_id) REFERENCES cases (tenant_id, case_id),
    FOREIGN KEY (tenant_id, transaction_id) REFERENCES transactions (tenant_id, transaction_id)
);
CREATE INDEX case_transactions_case ON case_transactions (tenant_id, case_id);

CREATE TABLE case_events (
    tenant_id UUID NOT NULL,
    case_id   UUID NOT NULL,
    event_no  BIGINT GENERATED ALWAYS AS IDENTITY,
    ts        TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor     TEXT NOT NULL,
    action    TEXT NOT NULL,
    note      TEXT,
    PRIMARY KEY (tenant_id, case_id, event_no),
    FOREIGN KEY (tenant_id, case_id) REFERENCES cases (tenant_id, case_id)
);

CREATE TABLE holds (
    tenant_id      UUID NOT NULL,
    hold_id        UUID NOT NULL,
    transaction_id TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('held', 'released', 'declined')),
    placed_by      TEXT NOT NULL,
    placed_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_by    TEXT,
    resolved_at    TIMESTAMPTZ,
    reason         TEXT NOT NULL,
    card_blocked   BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (tenant_id, hold_id),
    UNIQUE (tenant_id, transaction_id),
    FOREIGN KEY (tenant_id, transaction_id) REFERENCES transactions (tenant_id, transaction_id)
);

CREATE TABLE member_outreach (
    tenant_id      UUID NOT NULL,
    outreach_id    UUID NOT NULL,
    transaction_id TEXT NOT NULL,
    hold_id        UUID,
    channel        TEXT NOT NULL CHECK (channel IN ('sms', 'email', 'push')),
    message        TEXT NOT NULL,
    provider       TEXT NOT NULL,
    provider_ref   TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('sent', 'confirmed_yes', 'confirmed_no', 'expired')),
    sent_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at     TIMESTAMPTZ NOT NULL,
    replied_at     TIMESTAMPTZ,
    reply_text     TEXT,
    initiated_by   TEXT NOT NULL,
    PRIMARY KEY (tenant_id, outreach_id),
    FOREIGN KEY (tenant_id, transaction_id) REFERENCES transactions (tenant_id, transaction_id),
    FOREIGN KEY (tenant_id, hold_id) REFERENCES holds (tenant_id, hold_id),
    CONSTRAINT sms_has_no_links CHECK (channel <> 'sms' OR message !~* '(https?://|www\.)')
);
CREATE INDEX member_outreach_open ON member_outreach (tenant_id, status, expires_at);

CREATE TABLE autonomous_actions (
    tenant_id      UUID NOT NULL,
    action_id      UUID NOT NULL,
    transaction_id TEXT NOT NULL,
    action_type    TEXT NOT NULL CHECK (action_type IN (
                       'hold', 'member_outreach', 'release_on_yes', 'card_block', 'escalate_no_reply',
                       'escalate_member_no', 'autonomy_downgrade')),
    autonomy_level SMALLINT NOT NULL,
    reasoning      TEXT NOT NULL,
    outcome        TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    review_verdict TEXT CHECK (review_verdict IN ('correct', 'incorrect')),
    reviewed_by    UUID,
    reviewed_at    TIMESTAMPTZ,
    review_note    TEXT,
    PRIMARY KEY (tenant_id, action_id)
);
CREATE INDEX autonomous_actions_time ON autonomous_actions (tenant_id, created_at);

CREATE TABLE notifications (
    tenant_id       UUID NOT NULL REFERENCES tenants (tenant_id),
    notification_id UUID NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    kind            TEXT NOT NULL,
    audience        TEXT NOT NULL DEFAULT 'admin',
    message         TEXT NOT NULL,
    read_at         TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, notification_id)
);

-- Settings that the data plane may change (thresholds, notifications, graduation
-- targets). Plan tier and autonomy stay on tenants, writable by the control plane only.
CREATE TABLE tenant_settings (
    tenant_id  UUID PRIMARY KEY REFERENCES tenants (tenant_id),
    settings   JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Row-level security and grants
-- ---------------------------------------------------------------------------
DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'users', 'rules', 'generation_runs', 'rule_proposals', 'rule_approvals', 'rule_versions',
        'rule_set_head', 'decisions', 'cases', 'case_transactions', 'case_events', 'holds', 'member_outreach',
        'autonomous_actions', 'notifications', 'tenant_settings'
    ] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I USING (tenant_id = app_current_tenant()) '
            'WITH CHECK (tenant_id = app_current_tenant())', t);
    END LOOP;
END
$$;

REVOKE ALL ON FUNCTION auth_lookup_user(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION auth_lookup_user(text, text) TO trustguard_app;
REVOKE ALL ON FUNCTION list_login_tenants() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION list_login_tenants() TO trustguard_app;

GRANT SELECT, INSERT ON users, rules, rule_approvals, decisions, case_transactions, case_events, notifications TO trustguard_app;
GRANT UPDATE (display_name, role, active, mfa_enabled, last_login_at, password_hash) ON users TO trustguard_app;
GRANT UPDATE (read_at) ON notifications TO trustguard_app;
GRANT UPDATE (name) ON rules TO trustguard_app;
GRANT SELECT, INSERT, UPDATE ON generation_runs, rule_proposals, cases, holds, member_outreach,
    autonomous_actions, tenant_settings TO trustguard_app;
GRANT SELECT, INSERT ON rule_versions TO trustguard_app;
-- Only these columns of a rule version may ever change; the definition never does.
GRANT UPDATE (status, approval_id, retired_at) ON rule_versions TO trustguard_app;
GRANT SELECT ON rule_set_head TO trustguard_app;
-- Deliberately absent: DELETE anywhere, UPDATE of decisions or approvals.
